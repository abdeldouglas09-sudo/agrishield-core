"""A simple simulated multicopter, so the whole chain can be tested without hardware."""

from __future__ import annotations

import math
import threading
import time

from .geo import bearing_deg, destination, haversine_m
from .vehicle import Telemetry, Vehicle


class SimVehicle(Vehicle):
    kind = "sim"

    CLIMB_MS = 3.0
    DESCEND_MS = 1.5
    DRAIN_PCT_PER_MIN = 2.5

    def __init__(self, home_lat: float, home_lon: float, *, speed_factor: float = 1.0):
        self.speed_factor = speed_factor
        self._lock = threading.Lock()
        self._t = Telemetry(
            connected=True, lat=home_lat, lon=home_lon, battery_pct=100.0, voltage_v=16.8,
            gps_fix=3, gps_sats=14, mode="LOITER", home_lat=home_lat, home_lon=home_lon,
        )
        self._target: tuple[float, float, float] | None = None
        self._speed = 8.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._physics, name="sim-drone", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def telemetry(self) -> Telemetry:
        with self._lock:
            return Telemetry(**self._t.to_dict())

    def set_mode(self, mode: str) -> bool:
        with self._lock:
            self._t.mode = mode.upper()
            if self._t.mode == "RTL":
                self._target = (self._t.home_lat, self._t.home_lon, max(self._t.rel_alt_m, 15.0))
        return True

    def arm(self) -> bool:
        with self._lock:
            if self._t.battery_pct is not None and self._t.battery_pct < 10:
                return False
            self._t.armed = True
        return True

    def takeoff(self, alt_m: float) -> bool:
        with self._lock:
            if not self._t.armed:
                return False
            self._target = (self._t.lat, self._t.lon, alt_m)
        return True

    def goto(self, lat: float, lon: float, alt_m: float) -> bool:
        with self._lock:
            if not self._t.armed or self._t.mode != "GUIDED":
                return False
            self._target = (lat, lon, alt_m)
        return True

    def set_speed(self, speed_ms: float) -> bool:
        self._speed = speed_ms
        return True

    def look_at(self, lat: float, lon: float) -> bool:
        with self._lock:
            if self._t.lat is not None:
                self._t.heading_deg = bearing_deg(self._t.lat, self._t.lon, lat, lon)
        return True

    def _physics(self) -> None:
        dt = 0.1
        while not self._stop.wait(dt):
            step = dt * self.speed_factor
            with self._lock:
                t = self._t
                if not t.armed:
                    t.groundspeed_ms = 0.0
                    if t.battery_pct is not None and t.battery_pct < 100:
                        t.battery_pct = min(100.0, t.battery_pct + step * 0.5)  # "battery swap" while landed
                    continue
                t.battery_pct = max(0.0, (t.battery_pct or 0) - self.DRAIN_PCT_PER_MIN * step / 60)
                if self._target is None:
                    t.groundspeed_ms = 0.0
                    continue
                tlat, tlon, talt = self._target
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
                    arrived = haversine_m(t.lat, t.lon, tlat, tlon) < 1.0 or t.mode != "RTL"
                # Vertical
                if t.mode == "RTL" and arrived:
                    talt = 0.0
                dz = talt - t.rel_alt_m
                rate = self.CLIMB_MS if dz > 0 else self.DESCEND_MS
                t.rel_alt_m += math.copysign(min(abs(dz), rate * step), dz)
                if t.mode == "RTL" and arrived and t.rel_alt_m <= 0.05:
                    t.rel_alt_m = 0.0
                    t.armed = False
                    t.mode = "LOITER"
                    self._target = None
