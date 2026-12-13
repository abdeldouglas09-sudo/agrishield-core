"""Deterministic multi-drone simulator for the fleet coordinator.

`SteppedSimVehicle` implements the same `Vehicle` interface as the real
MAVLink drone, but time only moves when `advance(dt)` is called, so a
40-minute handover scenario runs in well under a second in tests.

It mimics the ArduCopter behaviour the coordinator relies on:
GUIDED goto, RTL (fly home, land, disarm), pilot modes hold position,
battery failsafe RTL at `batt_fs_pct`, GCS failsafe RTL when the link is down
for `gcs_fs_s`, and charging / cooling while landed.

`SimHerd` is a crude hog model (GUESS): hogs flee from any low drone within
`flee_radius_m` and otherwise mill about in place.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ..vehicle import Telemetry, Vehicle
from . import energy
from .config import DroneSpec, FleetConfig
from .coordinator import FleetCoordinator
from .geometry import XY, LocalFrame, bearing, dist, offset


@dataclass
class FleetTelemetry(Telemetry):
    battery_temp_c: float | None = None
    wind_speed_ms: float | None = None
    wind_dir_deg: float | None = None   # direction the wind blows FROM


class SteppedSimVehicle(Vehicle):
    kind = "stepped-sim"

    def __init__(self, frame: LocalFrame, home: XY, spec: DroneSpec, *, battery_pct: float = 100.0,
                 ambient_c: float = 30.0, wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0,
                 batt_fs_pct: float = 10.0, gcs_fs_s: float = 5.0, name: str = "sim"):
        self.frame, self.spec, self.name = frame, spec, name
        self.home = home
        self.pos = home
        self.alt = 0.0
        self.ambient_c = ambient_c
        self.wind = (wind_speed_ms, wind_from_deg)
        self.batt_fs_pct, self.gcs_fs_s = batt_fs_pct, gcs_fs_s
        self.battery = battery_pct
        self.temp = ambient_c
        self.armed = False
        self.mode = "LOITER"
        self.target: tuple[XY, float] | None = None
        self.speed = spec.cruise_speed_ms
        self.link_up = True
        self.link_down_for = 0.0
        self.heading = 0.0
        self.gs = 0.0
        self.refuse_arm = False
        self.odometer_m = 0.0
        self.landed_with_pct: list[float] = []

    # ── Vehicle interface ──
    def start(self) -> None: ...
    def stop(self) -> None: ...

    def telemetry(self) -> Telemetry:
        if not self.link_up:
            return FleetTelemetry(connected=False)
        lat, lon = self.frame.to_latlon(*self.pos)
        hlat, hlon = self.frame.to_latlon(*self.home)
        return FleetTelemetry(
            connected=True, lat=lat, lon=lon, rel_alt_m=self.alt, heading_deg=self.heading, groundspeed_ms=self.gs,
            battery_pct=round(self.battery, 2), gps_fix=3, gps_sats=14, armed=self.armed, mode=self.mode,
            home_lat=hlat, home_lon=hlon, battery_temp_c=round(self.temp, 1),
            wind_speed_ms=self.wind[0], wind_dir_deg=self.wind[1],
        )

    def set_mode(self, mode: str) -> bool:
        if not self.link_up:
            return False
        self._set_mode(mode.upper())
        return True

    def _set_mode(self, mode: str) -> None:
        self.mode = mode
        if mode == "RTL":
            self.target = (self.home, max(self.alt, 15.0))
        elif mode == "LAND":
            self.target = (self.pos, 0.0)
        elif mode in ("LOITER", "POSHOLD", "ALT_HOLD", "STABILIZE"):
            self.target = None

    def arm(self) -> bool:
        if not self.link_up or self.refuse_arm or self.battery < 20:
            return False
        self.armed = True
        return True

    def takeoff(self, alt_m: float) -> bool:
        if not self.link_up or not self.armed or self.mode != "GUIDED":
            return False
        self.target = (self.pos, alt_m)
        return True

    def goto(self, lat: float, lon: float, alt_m: float) -> bool:
        if not self.link_up or not self.armed or self.mode != "GUIDED":
            return False
        self.target = (self.frame.to_xy(lat, lon), alt_m)
        return True

    def set_speed(self, speed_ms: float) -> bool:
        self.speed = speed_ms
        return self.link_up

    def look_at(self, lat: float, lon: float) -> bool:
        return self.link_up

    # ── Test hooks ──
    def pilot_takeover(self, mode: str = "LOITER") -> None:
        self._set_mode(mode)

    # ── Physics ──
    def advance(self, dt: float) -> None:
        self.link_down_for = 0.0 if self.link_up else self.link_down_for + dt
        if not self.armed:
            self.gs = 0.0
            self.battery = min(100.0, self.battery + self.spec.charge_pct_per_min * dt / 60.0)
            self.temp += (self.ambient_c - self.temp) * min(1.0, dt / 300.0)
            return
        # ArduPilot failsafes
        if self.mode == "GUIDED" and self.link_down_for > self.gcs_fs_s:
            self._set_mode("RTL")
        if self.battery <= self.batt_fs_pct and self.mode not in ("RTL", "LAND"):
            self._set_mode("RTL")

        hw = max(0.0, energy.headwind_ms(self.heading, *self.wind)) if self.gs > 0.5 else 0.0
        self.battery = max(0.0, self.battery - energy.drain_pct_per_s(self.spec) * dt * (1 + self.spec.wind_drain_per_ms * hw))
        self.temp += (self.ambient_c + 15.0 - self.temp) * min(1.0, dt / 600.0)   # packs warm in flight; GUESS

        if self.target is None:
            self.gs = 0.0
            return
        (tx, ty), talt = self.target
        arrived = True
        if self.alt > 2.0:
            d = dist(self.pos, (tx, ty))
            if d > 0.01:
                brg = bearing(self.pos, (tx, ty))
                gs = max(0.25 * self.speed, self.speed - energy.headwind_ms(brg, *self.wind))
                move = min(d, gs * dt)
                self.pos = offset(self.pos, brg, move)
                self.odometer_m += move
                self.heading, self.gs = brg, move / dt
            arrived = d < 1.0
        elif self.mode == "RTL":
            arrived = dist(self.pos, (tx, ty)) < 1.0
        if self.mode in ("RTL", "LAND") and arrived:
            talt = 0.0
        dz = talt - self.alt
        rate = self.spec.climb_ms if dz > 0 else self.spec.descend_ms
        self.alt += math.copysign(min(abs(dz), rate * dt), dz)
        if self.mode in ("RTL", "LAND") and arrived and self.alt <= 0.05:
            self.alt, self.armed, self.mode, self.target = 0.0, False, "LOITER", None
            self.landed_with_pct.append(self.battery)


class SimHerd:
    def __init__(self, pos: XY, *, flee_radius_m: float = 45.0, flee_speed_ms: float = 3.0,
                 max_drone_alt_m: float = 30.0):
        self.pos = pos
        self.flee_radius_m, self.flee_speed_ms, self.max_alt = flee_radius_m, flee_speed_ms, max_drone_alt_m
        self.track: list[XY] = [pos]

    def advance(self, dt: float, drones: list[SteppedSimVehicle]) -> None:
        vx = vy = 0.0
        for d in drones:
            if not d.armed or d.alt > self.max_alt:
                continue
            r = dist(self.pos, d.pos)
            if r < self.flee_radius_m and r > 0.1:
                w = 1.0 - r / self.flee_radius_m
                vx += (self.pos[0] - d.pos[0]) / r * w
                vy += (self.pos[1] - d.pos[1]) / r * w
        n = math.hypot(vx, vy)
        if n > 1e-6:
            self.pos = (self.pos[0] + vx / n * self.flee_speed_ms * dt, self.pos[1] + vy / n * self.flee_speed_ms * dt)
            self.track.append(self.pos)


class FleetSim:
    """Coordinator + N stepped drones + optional herd, advanced in lockstep."""

    def __init__(self, cfg: FleetConfig, n_drones: int, *, battery_pct: list[float] | None = None,
                 ambient_c: float = 30.0, weather=None):
        from .sectors import plan_fleet
        plan = plan_fleet(cfg, available=n_drones)
        self.cfg = cfg
        self.vehicles = {
            f"D{i + 1}": SteppedSimVehicle(plan.frame, plan.home, cfg.spec,
                                           battery_pct=(battery_pct[i] if battery_pct else 100.0),
                                           ambient_c=ambient_c, wind_speed_ms=cfg.wind_speed_ms,
                                           wind_from_deg=cfg.wind_from_deg, name=f"D{i + 1}")
            for i in range(n_drones)
        }
        self.coord = FleetCoordinator(dict(self.vehicles), cfg, weather=weather)
        self.t = 0.0
        self.herd: SimHerd | None = None
        self.coord.start(self.t)

    @property
    def frame(self) -> LocalFrame:
        return self.coord.frame

    def run(self, seconds: float, dt: float = 0.5, until=None) -> bool:
        end = self.t + seconds
        while self.t < end:
            for v in self.vehicles.values():
                v.advance(dt)
            if self.herd is not None:
                self.herd.advance(dt, list(self.vehicles.values()))
                if self.coord.herd is not None:
                    self.coord.update_herd(*self.frame.to_latlon(*self.herd.pos), self.t)
            self.t += dt
            self.coord.step(self.t)
            if until is not None and until(self):
                return True
        return until is None

    def spawn_herd(self, xy: XY) -> tuple[bool, str]:
        self.herd = SimHerd(xy)
        return self.coord.engage_herd(*self.frame.to_latlon(*xy), self.t)

    def states(self) -> dict[str, str]:
        return {k: s.state for k, s in self.coord.slots.items()}

    def kinds(self) -> list[str]:
        return [e["kind"] for e in self.coord.events]
