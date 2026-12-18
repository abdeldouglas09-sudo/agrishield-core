"""A simple simulated multicopter, so the whole chain can be tested without hardware.

Behaves like a small ArduCopter where it matters for safety logic:
  * GUIDED flies to the commanded point, AUTO flies an uploaded mission then RTLs,
    RTL climbs/flies home and lands, LAND descends in place, BRAKE stops.
  * Pilot modes (LOITER, ALT_HOLD, ...) hold position: the "pilot" is flying,
    so commands from AgriShield are not followed.
  * Onboard battery failsafe like BATT_FS_LOW_ACT=RTL / BATT_FS_CRT_ACT=LAND,
    which fires in every flight mode.
  * simulate_link_loss() drops telemetry for a while to exercise link-loss handling.
"""

from __future__ import annotations

import math
import threading
import time

from .geo import bearing_deg, destination, haversine_m
from .vehicle import Telemetry, Vehicle

# Modes in which the simulated autopilot follows its own target.
_NAV_MODES = {"GUIDED", "AUTO", "RTL", "SMART_RTL", "LAND"}


class SimVehicle(Vehicle):
    kind = "sim"

    CLIMB_MS = 3.0
    DESCEND_MS = 1.5
    DRAIN_PCT_PER_MIN = 2.5
    # Onboard battery failsafe (GUESS, mirrors typical BATT_LOW_* / BATT_CRT_* setups).
    BATT_LOW_PCT = 20.0
    BATT_CRT_PCT = 10.0

    def __init__(self, home_lat: float, home_lon: float, *, speed_factor: float = 1.0):
        self.speed_factor = speed_factor
        self._lock = threading.Lock()
        self._t = Telemetry(
            connected=True, lat=home_lat, lon=home_lon, battery_pct=100.0, voltage_v=16.8,
            gps_fix=3, gps_sats=14, mode="LOITER", home_lat=home_lat, home_lon=home_lon,
        )
        self._set_extra(mode_source="agrishield", rc_override=False, landed=True)
        self._target: tuple[float, float, float] | None = None
        self._speed = 8.0
        self._mission: list[tuple[float, float, float]] = []
        self._mission_idx = 0
        self._batt_fs = 0  # 0 none, 1 low (RTL), 2 critical (LAND)
        self._link_down_until = 0.0
        self._frozen: dict[str, float] = {}   # stream -> reported age (freeze_stream)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # Fields the newer Telemetry dataclass may have (sysid, mode_source, rc_override, landed...).
    def _set_extra(self, **kw) -> None:
        for k, v in kw.items():
            if hasattr(self._t, k):
                setattr(self._t, k, v)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._physics, name="sim-drone", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def telemetry(self) -> Telemetry:
        with self._lock:
            t = Telemetry(**self._t.to_dict())
        if time.monotonic() < self._link_down_until:
            t.connected = False
        for stream in ("position", "battery", "gps"):
            setattr(t, f"{stream}_age_s", self._frozen.get(stream, 0.0))
        return t

    def freeze_stream(self, stream: str, age_s: float = 30.0) -> None:
        """Test helper: report `stream` (position | battery | gps) as `age_s`
        seconds old while the heartbeat continues, like a radio that drops
        one message type."""
        self._frozen[stream] = float(age_s)

    # ── Test helpers ──────────────────────────────────────────────────────────

    def simulate_link_loss(self, seconds: float) -> None:
        """Telemetry reports disconnected and commands fail for `seconds` (wall clock)."""
        self._link_down_until = time.monotonic() + seconds

    def pilot_set_mode(self, mode: str) -> None:
        """The pilot flips the RC mode switch."""
        self._apply_mode(mode, source="external")

    def _link_ok(self) -> bool:
        return time.monotonic() >= self._link_down_until

    # ── Commands ──────────────────────────────────────────────────────────────

    def _apply_mode(self, mode: str, source: str) -> None:
        from .failsafe import PILOT_MODES

        with self._lock:
            t = self._t
            t.mode = mode.upper()
            if t.mode in ("RTL", "SMART_RTL"):
                self._target = (t.home_lat, t.home_lon, max(t.rel_alt_m, 15.0))
            elif t.mode == "LAND":
                self._target = (t.lat, t.lon, 0.0)
            elif t.mode == "AUTO":
                self._mission_idx = 0
                self._target = self._mission[0] if self._mission else None
            elif t.mode != "GUIDED":
                self._target = None  # BRAKE / pilot modes: hold here
            self._set_extra(mode_source=source, rc_override=source == "external" and t.mode in PILOT_MODES)

    def set_mode(self, mode: str) -> bool:
        if not self._link_ok():
            return False
        self._apply_mode(mode, source="agrishield")
        return True

    def arm(self) -> bool:
        if not self._link_ok():
            return False
        with self._lock:
            if self._t.battery_pct is not None and self._t.battery_pct <= self.BATT_CRT_PCT:
                return False
            self._t.armed = True
            self._batt_fs = 0
        return True

    def disarm(self, force: bool = False) -> bool:
        if not self._link_ok():
            return False
        with self._lock:
            if self._t.rel_alt_m > 0.5 and not force:
                return False
            self._t.armed = False
            self._target = None
        return True

    def takeoff(self, alt_m: float) -> bool:
        if not self._link_ok():
            return False
        with self._lock:
            if not self._t.armed:
                return False
            self._target = (self._t.lat, self._t.lon, alt_m)
        return True

    def goto(self, lat: float, lon: float, alt_m: float) -> bool:
        if not self._link_ok():
            return False
        with self._lock:
            if not self._t.armed or self._t.mode != "GUIDED":
                return False
            self._target = (lat, lon, alt_m)
        return True

    def land(self) -> bool:
        return self.set_mode("LAND")

    def rtl(self) -> bool:
        return self.set_mode("RTL")

    def hold(self) -> bool:
        return self.set_mode("BRAKE")

    def upload_mission(self, points: list[tuple[float, float, float]], *, takeoff_alt_m: float | None = None,
                       rtl_at_end: bool = True) -> bool:
        # Same signature as Vehicle.upload_mission. The simulated AUTO mode
        # always ends in RTL; takeoff happens on the first waypoint's climb.
        if not self._link_ok():
            return False
        with self._lock:
            self._mission = [tuple(p) for p in points]  # type: ignore[misc]
        return True

    def start_mission(self) -> bool:
        return bool(self._mission) and self.set_mode("AUTO")

    def link_health(self) -> dict:
        return {"transport": "sim", "link_ok": self._link_ok()}

    def set_relay(self, relay: int, on: bool) -> bool:
        self.payload_log = getattr(self, "payload_log", []) + [("relay", relay, on)]
        return self._link_ok()

    def set_servo(self, channel: int, pwm: int) -> bool:
        self.payload_log = getattr(self, "payload_log", []) + [("servo", channel, pwm)]
        return self._link_ok()

    def set_speed(self, speed_ms: float) -> bool:
        self._speed = speed_ms
        return True

    def look_at(self, lat: float, lon: float) -> bool:
        with self._lock:
            if self._t.lat is not None:
                self._t.heading_deg = bearing_deg(self._t.lat, self._t.lon, lat, lon)
        return True

    # ── Physics ───────────────────────────────────────────────────────────────

    def _battery_failsafe(self, t: Telemetry) -> None:
        pct = t.battery_pct or 0.0
        if pct <= self.BATT_CRT_PCT and self._batt_fs < 2:
            self._batt_fs = 2
            t.mode = "LAND"
            self._target = (t.lat, t.lon, 0.0)
            self._set_extra(mode_source="external", rc_override=False)
        elif pct <= self.BATT_LOW_PCT and self._batt_fs < 1:
            self._batt_fs = 1
            if t.mode != "LAND":
                t.mode = "RTL"
                self._target = (t.home_lat, t.home_lon, max(t.rel_alt_m, 15.0))
                self._set_extra(mode_source="external", rc_override=False)

    def _physics(self) -> None:
        dt = 0.1
        while not self._stop.wait(dt):
            step = dt * self.speed_factor
            with self._lock:
                t = self._t
                self._set_extra(landed=not t.armed or t.rel_alt_m <= 0.05)
                if not t.armed:
                    t.groundspeed_ms = 0.0
                    if t.battery_pct is not None and t.battery_pct < 100:
                        t.battery_pct = min(100.0, t.battery_pct + step * 0.5)  # "battery swap" while landed
                    continue
                t.battery_pct = max(0.0, (t.battery_pct or 0) - self.DRAIN_PCT_PER_MIN * step / 60)
                if t.rel_alt_m > 0.5:
                    self._battery_failsafe(t)
                if self._target is None or t.mode not in _NAV_MODES:
                    t.groundspeed_ms = 0.0
                    continue
                tlat, tlon, talt = self._target
                landing = t.mode in ("RTL", "SMART_RTL", "LAND")
                # Horizontal moves only once airborne.
                if t.rel_alt_m > 2.0:
                    dist = haversine_m(t.lat, t.lon, tlat, tlon)
                    move = min(dist, self._speed * step)
                    if move > 0.01:
                        brg = bearing_deg(t.lat, t.lon, tlat, tlon)
                        t.lat, t.lon = destination(t.lat, t.lon, brg, move)
                        t.heading_deg = brg
                    t.groundspeed_ms = move / step if step else 0.0
                    arrived = dist < 1.0
                else:
                    arrived = haversine_m(t.lat, t.lon, tlat, tlon) < 1.0 or not landing
                if landing and arrived:
                    talt = 0.0
                if t.mode == "AUTO" and arrived and abs(t.rel_alt_m - talt) < 0.5:
                    self._mission_idx += 1
                    if self._mission_idx < len(self._mission):
                        self._target = self._mission[self._mission_idx]
                    else:
                        t.mode = "RTL"
                        self._target = (t.home_lat, t.home_lon, max(t.rel_alt_m, 15.0))
                    continue
                # Vertical
                dz = talt - t.rel_alt_m
                rate = self.CLIMB_MS if dz > 0 else self.DESCEND_MS
                t.rel_alt_m += math.copysign(min(abs(dz), rate * step), dz)
                if landing and arrived and t.rel_alt_m <= 0.05:
                    t.rel_alt_m = 0.0
                    t.armed = False
                    t.mode = "LOITER"
                    self._target = None
                    self._set_extra(mode_source="agrishield", rc_override=False, landed=True)
