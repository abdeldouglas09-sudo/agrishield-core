"""One safety envelope for every flight command (safety review item 2).

Before this module the geofence was the only shared check: a search waypoint
could land exactly on a person (0.00 m with a 60 m buffer), fleet drones were
not guarded at all, and nothing looked at the straight leg between the drone
and its target. GuardedVehicle now asks this envelope about every goto,
takeoff and mission upload, for the standalone drone and fleet drones alike.

  * static exclusion zones  : safety.exclusion_zones (a neighbour's house, a
                              road, a pen); no target inside, no leg across.
  * dynamic buffers         : circles around people / dogs / livestock fed by
                              the tactical brain every tick, with a TTL so a
                              buffer that stops being refreshed expires.
  * legs                    : the straight path from the drone (or the
                              previous mission point) is sampled every few
                              metres, not only the end point.
  * start inside a zone     : a drone already inside a buffer or zone may only
                              move out of it (never deeper in).

The geofence (failsafe.target_violation) stays in GuardedVehicle on top of
this; ArduPilot's onboard fence and failsafes stay in force underneath.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass

from .config import SafetyConfig
from .fleet.geometry import LocalFrame, contains, dist

SAMPLE_M = 5.0
DEFAULT_BUFFER_TTL_S = 30.0

LatLon = tuple[float, float]


@dataclass
class _Buffer:
    xy: tuple[float, float]
    radius_m: float
    what: str
    expires: float


class SafetyEnvelope:
    def __init__(self, safety: SafetyConfig, origin: LatLon | None = None, *, buffer_ttl_s: float = DEFAULT_BUFFER_TTL_S):
        self.safety = safety
        self.buffer_ttl_s = buffer_ttl_s
        self._origin = origin
        self._frame: LocalFrame | None = None
        self._zones_xy: list[list[tuple[float, float]]] = []
        self._buffers: list[_Buffer] = []
        if origin is not None:
            self._set_frame(origin)

    # ── Frame ─────────────────────────────────────────────────────────────────

    def _set_frame(self, origin: LatLon) -> None:
        self._frame = LocalFrame(*origin)
        self._zones_xy = [[self._frame.to_xy(p[0], p[1]) for p in z] for z in self.safety.exclusion_zones]

    def _xy(self, ll: LatLon) -> tuple[float, float]:
        if self._frame is None:
            self._set_frame(ll)
        return self._frame.to_xy(ll[0], ll[1])

    # ── Dynamic buffers ───────────────────────────────────────────────────────

    def set_buffers(self, buffers, now: float | None = None) -> None:
        """Replace the dynamic buffers: [(latlon, radius_m, what), ...]. `now`
        is the caller's observation time and is only informative: expiry uses
        this process's monotonic clock, so a caller that stops refreshing the
        buffers loses them after buffer_ttl_s instead of keeping them forever."""
        exp = time.monotonic() + self.buffer_ttl_s
        self._buffers = [_Buffer(self._xy((float(ll[0]), float(ll[1]))), float(r), str(what), exp)
                         for ll, r, what in buffers]

    def buffers(self) -> list[_Buffer]:
        t = time.monotonic()
        self._buffers = [b for b in self._buffers if b.expires > t]
        return list(self._buffers)

    # ── Checks ────────────────────────────────────────────────────────────────

    def _zone_hits(self, p) -> list[str]:
        out = [f"exclusion zone {i + 1}" for i, z in enumerate(self._zones_xy) if contains(z, p)]
        out += [f"{b.what} buffer ({b.radius_m:.0f} m)" for b in self._buffers_live if dist(p, b.xy) <= b.radius_m]
        return out

    def point_problem(self, ll: LatLon) -> str | None:
        if not _finite_ll(ll):
            return "target position is not a valid number"
        self._buffers_live = self.buffers()
        hits = self._zone_hits(self._xy(ll))
        return f"target inside {hits[0]}" if hits else None

    def leg_problem(self, start: LatLon | None, end: LatLon) -> str | None:
        """Why the straight leg start -> end is unsafe, or None."""
        why = self.point_problem(end)
        if why or start is None or not _finite_ll(start):
            return why
        a, b = self._xy(start), self._xy(end)
        # Zones / buffers the drone is already inside: it may leave, not go deeper.
        inside_zones = {i for i, z in enumerate(self._zones_xy) if contains(z, a)}
        inside_bufs = {id(x): dist(a, x.xy) for x in self._buffers_live if dist(a, x.xy) <= x.radius_m}
        n = max(1, int(math.ceil(dist(a, b) / SAMPLE_M)))
        for k in range(1, n + 1):
            f = k / n
            p = (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f)
            for i, z in enumerate(self._zones_xy):
                if contains(z, p) and i not in inside_zones:
                    return f"path crosses exclusion zone {i + 1}"
            for x in self._buffers_live:
                d = dist(p, x.xy)
                if d <= x.radius_m:
                    if id(x) in inside_bufs and d >= inside_bufs[id(x)] - 0.5:
                        continue          # moving out of a buffer we started in
                    return f"path passes through {x.what} buffer ({x.radius_m:.0f} m)"
            for i in list(inside_zones):
                if not contains(self._zones_xy[i], p):
                    inside_zones.discard(i)     # left it: re-entering is a crossing
        return None

    def takeoff_problem(self, here: LatLon | None) -> str | None:
        if here is None or not _finite_ll(here):
            return None    # position validity is checked by preflight (telemetry_validity)
        self._buffers_live = self.buffers()
        hits = self._zone_hits(self._xy(here))
        return f"drone is inside {hits[0]}: no takeoff here" if hits else None

    def status(self) -> dict:
        live = self.buffers()
        return {"exclusion_zones": len(self._zones_xy), "buffers": len(live)}

    _buffers_live: list[_Buffer] = []


def _finite_ll(ll) -> bool:
    try:
        return all(math.isfinite(float(v)) for v in ll[:2])
    except (TypeError, ValueError):
        return False
