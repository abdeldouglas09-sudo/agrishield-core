"""Weather no-fly gate: drones stay on the charger when it is not safe to fly.

No camera or drone software can promise to see hogs in a hurricane, and a
small multirotor must not try: above roughly 10-12 m/s sustained wind (or
gusts well above that) it can no longer hold position or make it home on the
battery it planned for, and rain, hail and lightning can bring it down. So
the honest answer to "storm" is: cameras keep watching and alerting, drones
stay grounded, and the operator is told why.

The gate combines up to three sources and uses the worst of them:

1. Drone telemetry: ArduPilot's own wind estimate (MAVLink WIND message,
   `Telemetry.wind_speed_ms`) from any connected drone, airborne or not.
2. A local weather station or manual input: `WeatherGate.report(...)`
   (dashboard / API / a script reading an anemometer).
3. Optional forecast / current conditions from Open-Meteo
   (https://open-meteo.com, free, no API key) when `weather.online` is on.
   Thunderstorm weather codes (95-99) ground the fleet even if the wind is calm.

States:
    ok          launches allowed
    caution     launches allowed, but the closer airborne limit applies
    no_launch   no new launches; drones already up finish and come home normally
    recall      conditions are beyond the hard limit: every airborne drone RTLs now

Hysteresis: once grounded, conditions must stay below `clear_fraction` of the
limits for `clear_after_s` before launches resume, so a lull in a gusty storm
does not launch a drone into the next gust.

All limits are GUESS for a ~5 kg custom quad; set them from the airframe's
tested wind tolerance. ArduCopter itself has no "too windy" failsafe: it will
try to fly in anything, so this gate is the place that says no. Also set the
autopilot's own guards (battery failsafe, FS_GCS_ENABLE, fence) as usual.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Callable

log = logging.getLogger(__name__)

# WMO weather codes used by Open-Meteo.
THUNDER_CODES = {95, 96, 99}
HEAVY_PRECIP_CODES = {65, 67, 75, 82, 86}   # heavy rain / freezing rain / snow / violent showers
FOG_CODES = {45, 48}


@dataclass
class WeatherLimits:
    max_wind_ms: float = 10.0          # sustained, no new launches above this (~22 mph). GUESS
    max_gust_ms: float = 14.0          # gusts, no new launches above this (~31 mph). GUESS
    recall_wind_ms: float = 13.0       # airborne drones RTL above this sustained wind. GUESS
    recall_gust_ms: float = 17.0       # ...or above this gust. GUESS
    max_rain_mm_h: float = 2.5         # most custom quads are not waterproof
    min_temp_c: float = -5.0
    max_temp_c: float = 45.0           # Texas summer: packs and ESCs overheat
    min_visibility_m: float = 1000.0   # below this the drone camera sees nothing useful anyway
    ground_on_thunder: bool = True
    clear_fraction: float = 0.8        # conditions must drop to 80 % of the limit...
    clear_after_s: float = 600.0       # ...for 10 minutes before launches resume
    stale_after_s: float = 1800.0      # ignore a source that has not reported for this long


@dataclass
class WeatherConfig:
    enabled: bool = True
    limits: WeatherLimits = field(default_factory=WeatherLimits)
    # Online current conditions from Open-Meteo (needs internet on the farm PC).
    online: bool = False
    lat: float | None = None
    lon: float | None = None
    poll_s: float = 600.0


@dataclass
class Observation:
    source: str
    at: float
    wind_ms: float | None = None
    gust_ms: float | None = None
    wind_from_deg: float | None = None
    rain_mm_h: float | None = None
    temp_c: float | None = None
    visibility_m: float | None = None
    weather_code: int | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


@dataclass
class Verdict:
    state: str                     # ok | caution | no_launch | recall
    reasons: list[str]
    wind_ms: float | None = None
    gust_ms: float | None = None
    wind_from_deg: float | None = None

    @property
    def can_launch(self) -> bool:
        return self.state in ("ok", "caution")

    @property
    def must_recall(self) -> bool:
        return self.state == "recall"

    def to_dict(self) -> dict:
        return {"state": self.state, "can_launch": self.can_launch, "reasons": self.reasons,
                "wind_ms": self.wind_ms, "gust_ms": self.gust_ms, "wind_from_deg": self.wind_from_deg}


def _max(values) -> float | None:
    vals = [v for v in values if v is not None]
    return max(vals) if vals else None


class WeatherGate:
    def __init__(self, cfg: WeatherConfig | None = None, clock: Callable[[], float] = time.time):
        self.cfg = cfg or WeatherConfig()
        self.clock = clock
        self._obs: dict[str, Observation] = {}
        self._lock = threading.Lock()
        self._grounded_since: float | None = None
        self._calm_since: float | None = None
        self._last: Verdict = Verdict("ok", [])
        self._stop = threading.Event()

    # ── Inputs ────────────────────────────────────────────────────────────────

    def report(self, source: str, **values) -> None:
        """Record an observation (wind_ms, gust_ms, wind_from_deg, rain_mm_h,
        temp_c, visibility_m, weather_code). Missing values are unknown."""
        obs = Observation(source, values.pop("at", None) or self.clock(), **values)
        with self._lock:
            self._obs[source] = obs

    def report_telemetry(self, drone_id: str, telemetry) -> None:
        ws = getattr(telemetry, "wind_speed_ms", None)
        if ws is None or not getattr(telemetry, "connected", False):
            return
        self.report(f"drone:{drone_id}", wind_ms=float(ws), wind_from_deg=getattr(telemetry, "wind_dir_deg", None))

    # ── Decision ──────────────────────────────────────────────────────────────

    def evaluate(self, now: float | None = None) -> Verdict:
        now = self.clock() if now is None else now
        lim = self.cfg.limits
        if not self.cfg.enabled:
            v = Verdict("ok", ["weather gate disabled"])
            self._last = v
            return v
        with self._lock:
            fresh = [o for o in self._obs.values() if now - o.at <= lim.stale_after_s]
        wind = _max(o.wind_ms for o in fresh)
        gust = _max([o.gust_ms for o in fresh] + [wind])
        rain = _max(o.rain_mm_h for o in fresh)
        temps = [o.temp_c for o in fresh if o.temp_c is not None]
        vis = min((o.visibility_m for o in fresh if o.visibility_m is not None), default=None)
        codes = {o.weather_code for o in fresh if o.weather_code is not None}
        wind_dir = next((o.wind_from_deg for o in sorted(fresh, key=lambda o: -(o.wind_ms or 0))
                         if o.wind_from_deg is not None), None)

        recall: list[str] = []
        block: list[str] = []
        if wind is not None and wind > lim.recall_wind_ms:
            recall.append(f"wind {wind:.1f} m/s > {lim.recall_wind_ms:g} m/s")
        if gust is not None and gust > lim.recall_gust_ms:
            recall.append(f"gusts {gust:.1f} m/s > {lim.recall_gust_ms:g} m/s")
        if lim.ground_on_thunder and codes & THUNDER_CODES:
            recall.append("thunderstorm / lightning")
        if wind is not None and wind > lim.max_wind_ms:
            block.append(f"wind {wind:.1f} m/s > {lim.max_wind_ms:g} m/s")
        if gust is not None and gust > lim.max_gust_ms:
            block.append(f"gusts {gust:.1f} m/s > {lim.max_gust_ms:g} m/s")
        if rain is not None and rain > lim.max_rain_mm_h:
            block.append(f"rain {rain:.1f} mm/h > {lim.max_rain_mm_h:g} mm/h")
        if codes & HEAVY_PRECIP_CODES:
            block.append("heavy rain / hail")
        if temps and min(temps) < lim.min_temp_c:
            block.append(f"temperature {min(temps):.0f} C below {lim.min_temp_c:g} C")
        if temps and max(temps) > lim.max_temp_c:
            block.append(f"temperature {max(temps):.0f} C above {lim.max_temp_c:g} C")
        if vis is not None and vis < lim.min_visibility_m:
            block.append(f"visibility {vis:.0f} m < {lim.min_visibility_m:g} m")

        if recall or block:
            self._grounded_since = self._grounded_since or now
            self._calm_since = None
            v = Verdict("recall" if recall else "no_launch", recall + block, wind, gust, wind_dir)
        elif self._grounded_since is not None:
            calm = self._well_below(wind, gust, rain, lim)
            if calm:
                self._calm_since = self._calm_since or now
            else:
                self._calm_since = None
            if calm and now - self._calm_since >= lim.clear_after_s:
                self._grounded_since = self._calm_since = None
                v = Verdict("ok", ["conditions cleared"], wind, gust, wind_dir)
            else:
                wait = lim.clear_after_s - (now - self._calm_since) if self._calm_since else lim.clear_after_s
                v = Verdict("no_launch", [f"waiting for steady calm ({wait:.0f} s more)"], wind, gust, wind_dir)
        elif not fresh:
            # No data at all: allowed, but say so. Fly with the airframe's own limits.
            v = Verdict("caution", ["no weather data (no drone wind estimate, no station, offline)"])
        elif (wind is not None and wind > lim.max_wind_ms * lim.clear_fraction) or codes & FOG_CODES:
            v = Verdict("caution", ["near wind limit" if not codes & FOG_CODES else "fog reported"],
                        wind, gust, wind_dir)
        else:
            v = Verdict("ok", [], wind, gust, wind_dir)
        if v.state != self._last.state:
            log.warning("weather gate: %s (%s)", v.state, "; ".join(v.reasons))
        self._last = v
        return v

    @staticmethod
    def _well_below(wind, gust, rain, lim: WeatherLimits) -> bool:
        f = lim.clear_fraction
        return ((wind is None or wind <= lim.max_wind_ms * f)
                and (gust is None or gust <= lim.max_gust_ms * f)
                and (rain is None or rain <= lim.max_rain_mm_h * f))

    @property
    def last(self) -> Verdict:
        return self._last

    def status(self) -> dict:
        with self._lock:
            obs = [o.to_dict() for o in self._obs.values()]
        return {"verdict": self._last.to_dict(), "observations": obs}

    # ── Online source ─────────────────────────────────────────────────────────

    def fetch_open_meteo(self, timeout_s: float = 10.0) -> bool:
        """One call to Open-Meteo current conditions. Returns False on any failure
        (the gate then relies on drone / station data only)."""
        if self.cfg.lat is None or self.cfg.lon is None:
            return False
        url = ("https://api.open-meteo.com/v1/forecast?"
               f"latitude={self.cfg.lat:.4f}&longitude={self.cfg.lon:.4f}"
               "&current=wind_speed_10m,wind_gusts_10m,wind_direction_10m,precipitation,temperature_2m,"
               "weather_code,visibility&wind_speed_unit=ms")
        try:
            with urllib.request.urlopen(url, timeout=timeout_s) as resp:  # noqa: S310 (fixed https host)
                data = json.load(resp)
            cur = data["current"]
        except Exception as exc:
            log.warning("weather: Open-Meteo unavailable: %s", exc)
            return False
        self.report("open-meteo", wind_ms=cur.get("wind_speed_10m"), gust_ms=cur.get("wind_gusts_10m"),
                    wind_from_deg=cur.get("wind_direction_10m"), rain_mm_h=cur.get("precipitation"),
                    temp_c=cur.get("temperature_2m"), visibility_m=cur.get("visibility"),
                    weather_code=cur.get("weather_code"))
        return True

    def start(self) -> None:
        if not (self.cfg.enabled and self.cfg.online):
            return

        def loop():
            while not self._stop.is_set():
                self.fetch_open_meteo()
                self._stop.wait(self.cfg.poll_s)

        threading.Thread(target=loop, name="weather", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
