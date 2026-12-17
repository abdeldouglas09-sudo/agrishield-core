"""Edge-case resilience on top of the failsafe rules (failsafe.py).

One `Resilience` object is fed every second by the failsafe monitor and is
read by the same rule set the missions use, so a mission and the monitor
always agree:

  * link quality   : brief MAVLink dropouts are tolerated; a link that keeps
                     dropping (flapping) or loses many packets is "unstable":
                     no new autonomous launch, and an airborne drone is sent
                     home while the link still works. Works for any transport
                     (915 MHz LR900-F telemetry today; a 4G/LTE modem or a
                     LoRa bridge carry MAVLink the same way).
  * wind and gusts : mean and gust (max over 30 s) from WIND / telemetry.
                     The return-home battery margin grows with the headwind
                     (ground speed home = airspeed - wind). Launch is refused
                     above `wind_launch_max_ms`; airborne, gusts above
                     `gust_abort_ms` or mean above `wind_abort_ms` send it home.
  * battery heat   : LiPo packs in a Texas summer. At `battery_hot_c` the
                     drone returns; when cold the reserve grows (less capacity).
  * fence lookahead: the position `fence_lookahead_s` ahead along the current
                     course is checked against the geofence, so a fast drone
                     turns for home before it crosses, not after.
  * sensors        : camera / thermal frame age and fps; a stale thermal feed
                     at night means an unconfirmed optical hog does NOT launch
                     the drone (handled in app.py, reported here).

Every threshold is a GUESS for the F450 on 4S; tune after test flights.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass

from .config import SafetyConfig
from .geo import destination, haversine_m
from .vehicle import Telemetry


@dataclass
class Condition:
    kind: str          # link_unstable | wind_abort | gust_abort | battery_hot | geofence_predicted | ...
    action: str        # "rtl" | "none" (advisory)
    reason: str


class Resilience:
    WIND_WINDOW_S = 30.0

    def __init__(self, safety: SafetyConfig, time_scale: float = 1.0):
        self.s = safety
        self.time_scale = time_scale
        self._lock = threading.Lock()
        self._drops: deque[float] = deque(maxlen=50)
        self._was_connected: bool | None = None
        self._loss_hist: deque[tuple[float, float, float]] = deque(maxlen=120)   # (t, received, lost)
        self._wind: deque[tuple[float, float]] = deque(maxlen=400)
        self.wind_from_deg: float | None = None
        self.link_state = "unknown"
        self.loss_pct_recent: float | None = None
        self.battery_temp_c: float | None = None
        self.sensors: dict[str, dict] = {}

    def _now(self, now: float | None) -> float:
        return (time.monotonic() if now is None else now) * self.time_scale

    # ── Inputs ────────────────────────────────────────────────────────────────

    def update(self, t: Telemetry, link: dict | None = None, now: float | None = None) -> None:
        n = self._now(now)
        with self._lock:
            if self._was_connected and not t.connected:
                self._drops.append(n)
            self._was_connected = t.connected
            if link:
                rec, lost = float(link.get("packets_received") or 0), float(link.get("packets_lost") or 0)
                self._loss_hist.append((n, rec, lost))
                old = next((h for h in self._loss_hist if n - h[0] <= 20.0), None)
                if old is not None and self._loss_hist[-1] is not old:
                    dr, dl = rec - old[1], lost - old[2]
                    self.loss_pct_recent = round(100.0 * dl / (dr + dl), 1) if dr + dl > 0 else 0.0
            if t.wind_speed_ms is not None:
                self._wind.append((n, float(t.wind_speed_ms)))
                self.wind_from_deg = t.wind_dir_deg
            while self._wind and n - self._wind[0][0] > self.WIND_WINDOW_S:
                self._wind.popleft()
            self.battery_temp_c = t.battery_temp_c
            recent = [d for d in self._drops if n - d <= self.s.link_flap_window_s]
            if not t.connected:
                self.link_state = "lost"
            elif len(recent) >= self.s.link_flap_count:
                self.link_state = "flapping"
            elif self.loss_pct_recent is not None and self.loss_pct_recent >= self.s.link_degraded_loss_pct:
                self.link_state = "degraded"
            else:
                self.link_state = "ok"

    def update_sensors(self, cams: dict[str, dict]) -> None:
        """name -> {kind, connected, frame_age_s, fps} from the camera pipelines."""
        out = {}
        for name, c in cams.items():
            age = c.get("frame_age_s")
            stale = (not c.get("connected")) or (age is not None and age > self.s.camera_stale_s)
            out[name] = {"kind": c.get("kind", "optical"), "connected": bool(c.get("connected")),
                         "frame_age_s": age, "fps": c.get("fps"), "stale": stale}
        with self._lock:
            self.sensors = out

    # ── Derived ───────────────────────────────────────────────────────────────

    def wind(self) -> tuple[float | None, float | None]:
        with self._lock:
            if not self._wind:
                return None, None
            vals = [w for _, w in self._wind]
        return sum(vals) / len(vals), max(vals)

    def wind_margin(self, speed_ms: float, track_deg: float | None = None) -> float:
        """Energy margin for the way home: at least safety.wind_margin, more
        when the headwind eats into ground speed: v / (v - w) - 1.

        With the direction home (track_deg) and the wind direction known, only
        the headwind component counts; otherwise the whole wind is assumed to
        be on the nose (worst case)."""
        mean, gust = self.wind()
        base = self.s.wind_margin
        if mean is None:
            return base
        w = max(mean, (gust or mean) * 0.7)
        if track_deg is not None and self.wind_from_deg is not None:
            w *= max(0.0, math.cos(math.radians(track_deg - self.wind_from_deg)))
        w = min(w, 0.8 * max(speed_ms, 1.0))
        return max(base, speed_ms / (speed_ms - w) - 1.0)

    def extra_reserve_pct(self) -> float:
        t = self.battery_temp_c
        if t is not None and t < self.s.battery_cold_c:
            return self.s.cold_reserve_pct
        return 0.0

    def thermal_ok(self) -> bool | None:
        th = [s for s in self.sensors.values() if s["kind"] == "thermal"]
        if not th:
            return None
        return any(not s["stale"] for s in th)

    def launch_blockers(self) -> list[str]:
        out = []
        if self.link_state in ("flapping", "degraded"):
            out.append(f"الاتصال غير مستقر ({self.link_state})")
        mean, gust = self.wind()
        if mean is not None and max(mean, (gust or 0) * 0.8) > self.s.wind_launch_max_ms:
            out.append(f"الرياح قوية ({mean:.0f} م/ث، هبات {gust:.0f} م/ث)")
        if self.battery_temp_c is not None and self.battery_temp_c >= self.s.battery_hot_c - 5:
            out.append(f"حرارة البطارية عالية ({self.battery_temp_c:.0f}°C)")
        return out

    def conditions(self, t: Telemetry, home: tuple[float, float] | None) -> list[Condition]:
        """Airborne conditions, most urgent first. Only meaningful while armed."""
        out: list[Condition] = []
        if self.battery_temp_c is not None and self.battery_temp_c >= self.s.battery_hot_c:
            out.append(Condition("battery_hot", "rtl", f"حرارة البطارية {self.battery_temp_c:.0f}°C، عودة إلى نقطة الإقلاع"))
        mean, gust = self.wind()
        if gust is not None and gust >= self.s.gust_abort_ms:
            out.append(Condition("gust_abort", "rtl", f"هبات رياح {gust:.0f} م/ث، عودة إلى نقطة الإقلاع"))
        elif mean is not None and mean >= self.s.wind_abort_ms:
            out.append(Condition("wind_abort", "rtl", f"رياح {mean:.0f} م/ث، عودة إلى نقطة الإقلاع"))
        if t.connected and self.link_state == "flapping":
            out.append(Condition("link_unstable", "rtl", "الاتصال ينقطع ويعود باستمرار، عودة إلى نقطة الإقلاع ما دام يعمل"))
        breach = self.fence_lookahead(t, home)
        if breach:
            out.append(Condition("geofence_predicted", "rtl", breach))
        return out

    def fence_lookahead(self, t: Telemetry, home: tuple[float, float] | None) -> str:
        """Breach of the distance / boundary fence predicted along the current course."""
        la = self.s.fence_lookahead_s
        if la <= 0 or t.lat is None or t.groundspeed_ms < 2.0:
            return ""
        ahead = t.groundspeed_ms * la
        plat, plon = destination(t.lat, t.lon, t.heading_deg, ahead)
        if home is not None:
            now_d = haversine_m(home[0], home[1], t.lat, t.lon)
            pred_d = haversine_m(home[0], home[1], plat, plon)
            limit = self.s.max_distance_m + self.s.fence_margin_m
            if pred_d > limit >= now_d and pred_d > now_d:
                return f"سيتجاوز السياج الجغرافي خلال {la:.0f} ث (مسافة {pred_d:.0f} م من الحد {limit:.0f} م)"
        if self.s.boundary and len(self.s.boundary) >= 3:
            from .failsafe import distance_outside_m
            now_out = distance_outside_m(t.lat, t.lon, self.s.boundary)
            pred_out = distance_outside_m(plat, plon, self.s.boundary)
            if pred_out > self.s.boundary_margin_m >= now_out:
                return f"سيخرج من حدود المزرعة خلال {la:.0f} ث"
        return ""

    def status(self) -> dict:
        mean, gust = self.wind()
        return {
            "link_state": self.link_state,
            "link_drops_recent": len([d for d in self._drops if self._now(None) - d <= self.s.link_flap_window_s]),
            "loss_pct_recent": self.loss_pct_recent,
            "wind_mean_ms": None if mean is None else round(mean, 1),
            "wind_gust_ms": None if gust is None else round(gust, 1),
            "wind_margin": round(self.wind_margin(10.0), 2),
            "battery_temp_c": self.battery_temp_c,
            "extra_reserve_pct": self.extra_reserve_pct(),
            "thermal_ok": self.thermal_ok(),
            "sensors": self.sensors,
            "launch_blockers": self.launch_blockers(),
            "limits": {"wind_launch_max_ms": self.s.wind_launch_max_ms, "wind_abort_ms": self.s.wind_abort_ms,
                       "gust_abort_ms": self.s.gust_abort_ms, "battery_hot_c": self.s.battery_hot_c,
                       "fence_lookahead_s": self.s.fence_lookahead_s},
        }


def headwind_factor(speed_ms: float, wind_ms: float) -> float:
    """Exposed for tests / docs: time multiplier flying straight into wind."""
    w = min(wind_ms, 0.8 * speed_ms)
    return speed_ms / (speed_ms - w) if speed_ms > w else math.inf
