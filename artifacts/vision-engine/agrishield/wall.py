"""The virtual wall: a line drawn on the map around the farm.

There is no fence to build. Every camera turns what it sees into GPS points
(geo.project_to_ground, or the drone's own position and gimbal for a drone
camera), and this module watches those points against the farm boundary:

    outside   more than `inner_band_m` outside the line
    band      within `outer_band_m` outside the line (at the wall)
    inside    past the line into the farm

Events, at most once per tracked object and kind:

    at_wall   something is standing at / walking along the wall
    breach    it crossed from outside (or the band) to inside the farm
              (optionally also: first seen already inside)

The app turns a breach into an alert and, when the class is uncertain or
calls for it, a drone to verify (see app.py `_respond`). Position error from a
fixed camera is a few metres at 10 m and grows with distance (it is a ground
projection from one image row), so `hysteresis_m` keeps an animal grazing
along the fence line from flapping between inside and outside.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from .geo import haversine_m


@dataclass
class WallConfig:
    enabled: bool = True
    # Farm boundary [[lat, lon], ...]. Empty = use safety.boundary.
    boundary: list[list[float]] = field(default_factory=list)
    outer_band_m: float = 30.0       # "at the wall" zone outside the line
    hysteresis_m: float = 4.0        # must be this far past the line to count as inside
    forget_after_s: float = 120.0
    # Count an object first seen already inside as a breach. Off by default:
    # on a livestock farm every cow inside would "breach". Hogs and people
    # inside are still handled by the normal sighting / dispatch rules.
    breach_if_first_seen_inside: bool = False


@dataclass
class WallEvent:
    kind: str           # at_wall | breach
    key: tuple
    label: str
    lat: float
    lon: float
    edge_m: float       # signed distance to the line, + inside / - outside


@dataclass
class _Obj:
    zone: str
    label: str
    last: float
    seen_outside: bool = False
    sent: set = field(default_factory=set)


class _Frame:
    """Flat metres around the boundary centre (fine for a farm a few km across)."""

    def __init__(self, pts: list[tuple[float, float]]):
        self.lat0 = sum(p[0] for p in pts) / len(pts)
        self.lon0 = sum(p[1] for p in pts) / len(pts)
        self.ky = 111_320.0
        self.kx = 111_320.0 * math.cos(math.radians(self.lat0))

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        return (lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky


def _inside(poly, p) -> bool:
    x, y = p
    c = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi:
            c = not c
        j = i
    return c


def _seg_dist(p, a, b) -> float:
    ax, ay = a
    bx, by = b
    px, py = p
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    t = 0.0 if L == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / L))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


class VirtualWall:
    def __init__(self, cfg: WallConfig, boundary: list[list[float]] | None = None):
        self.cfg = cfg
        pts = [(float(p[0]), float(p[1])) for p in (cfg.boundary or boundary or [])]
        self.active = cfg.enabled and len(pts) >= 3
        self.boundary = pts
        self._objs: dict[tuple, _Obj] = {}
        if self.active:
            self.frame = _Frame(pts)
            self.poly = [self.frame.xy(*p) for p in pts]

    def edge_m(self, lat: float, lon: float) -> float:
        """Signed distance to the wall: positive inside the farm, negative outside."""
        p = self.frame.xy(lat, lon)
        d = min(_seg_dist(p, self.poly[i], self.poly[(i + 1) % len(self.poly)]) for i in range(len(self.poly)))
        return d if _inside(self.poly, p) else -d

    def zone(self, lat: float, lon: float) -> str:
        e = self.edge_m(lat, lon)
        if e >= self.cfg.hysteresis_m:
            return "inside"
        if e >= -self.cfg.outer_band_m:
            return "band"
        return "outside"

    def update(self, key: tuple, label: str, lat: float, lon: float, now: float) -> list[WallEvent]:
        if not self.active:
            return []
        self._forget(now)
        e = self.edge_m(lat, lon)
        z = "inside" if e >= self.cfg.hysteresis_m else ("band" if e >= -self.cfg.outer_band_m else "outside")
        o = self._objs.get(key)
        if o is None or o.label != label:
            o = _Obj(z, label, now)
            self._objs[key] = o
            first = True
        else:
            first = False
        events: list[WallEvent] = []
        if z in ("outside", "band"):
            o.seen_outside = True
        if z == "band" and "at_wall" not in o.sent:
            o.sent.add("at_wall")
            events.append(WallEvent("at_wall", key, label, lat, lon, e))
        # Breach: crossed in (optionally: first seen inside, no camera saw it come in).
        crossed = (z == "inside" and "breach" not in o.sent
                   and (o.seen_outside or (first and self.cfg.breach_if_first_seen_inside)))
        if crossed:
            o.sent.add("breach")
            events.append(WallEvent("breach", key, label, lat, lon, e))
        o.zone, o.last = z, now
        return events

    def _forget(self, now: float) -> None:
        stale = [k for k, o in self._objs.items() if now - o.last > self.cfg.forget_after_s]
        for k in stale:
            del self._objs[k]

    def perimeter_m(self) -> float:
        if not self.active:
            return 0.0
        pts = self.boundary
        return sum(haversine_m(*pts[i], *pts[(i + 1) % len(pts)]) for i in range(len(pts)))

    def status(self) -> dict:
        return {"active": self.active, "perimeter_m": round(self.perimeter_m()), "tracked": len(self._objs),
                "boundary": [list(p) for p in self.boundary]}
