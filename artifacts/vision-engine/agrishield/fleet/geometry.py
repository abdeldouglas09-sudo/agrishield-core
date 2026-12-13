"""Planar geometry on a local east/north metre frame.

Farm boundaries are a few km across at most, so an equirectangular projection
around the farm centre is accurate to well under 1 m, which is plenty for
sector planning and herding.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

EARTH_RADIUS_M = 6_371_000.0
M2_PER_ACRE = 4046.8564224

XY = tuple[float, float]       # (east_m, north_m)
LatLon = tuple[float, float]   # (lat, lon)


@dataclass(frozen=True)
class LocalFrame:
    """Converts between lat/lon and metres east/north of an origin."""

    lat0: float
    lon0: float

    @property
    def _kx(self) -> float:
        return math.radians(1.0) * EARTH_RADIUS_M * math.cos(math.radians(self.lat0))

    @property
    def _ky(self) -> float:
        return math.radians(1.0) * EARTH_RADIUS_M

    def to_xy(self, lat: float, lon: float) -> XY:
        return ((lon - self.lon0) * self._kx, (lat - self.lat0) * self._ky)

    def to_latlon(self, x: float, y: float) -> LatLon:
        return (self.lat0 + y / self._ky, self.lon0 + x / self._kx)

    @classmethod
    def around(cls, points: list[LatLon]) -> "LocalFrame":
        lat = sum(p[0] for p in points) / len(points)
        lon = sum(p[1] for p in points) / len(points)
        return cls(lat, lon)


def dist(a: XY, b: XY) -> float:
    return math.hypot(a[0] - b[0], a[1] - b[1])


def bearing(a: XY, b: XY) -> float:
    """Compass bearing (0 = north, 90 = east) from a to b."""
    return (math.degrees(math.atan2(b[0] - a[0], b[1] - a[1])) + 360.0) % 360.0


def unit(bearing_deg: float) -> XY:
    r = math.radians(bearing_deg)
    return (math.sin(r), math.cos(r))


def offset(p: XY, bearing_deg: float, d: float) -> XY:
    u = unit(bearing_deg)
    return (p[0] + u[0] * d, p[1] + u[1] * d)


def signed_area(poly: list[XY]) -> float:
    s = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        s += x1 * y2 - x2 * y1
    return s / 2.0


def area(poly: list[XY]) -> float:
    return abs(signed_area(poly)) if len(poly) >= 3 else 0.0


def centroid(poly: list[XY]) -> XY:
    a = signed_area(poly)
    if abs(a) < 1e-9:
        n = max(1, len(poly))
        return (sum(p[0] for p in poly) / n, sum(p[1] for p in poly) / n)
    cx = cy = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        c = x1 * y2 - x2 * y1
        cx += (x1 + x2) * c
        cy += (y1 + y2) * c
    return (cx / (6 * a), cy / (6 * a))


def contains(poly: list[XY], p: XY) -> bool:
    """Ray casting point-in-polygon (boundary counts as outside or inside arbitrarily)."""
    x, y = p
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        xi, yi = poly[i]
        xj, yj = poly[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def closest_on_segment(p: XY, a: XY, b: XY) -> XY:
    dx, dy = b[0] - a[0], b[1] - a[1]
    L2 = dx * dx + dy * dy
    if L2 == 0:
        return a
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / L2))
    return (a[0] + t * dx, a[1] + t * dy)


def closest_on_boundary(poly: list[XY], p: XY) -> XY:
    best, best_d = poly[0], float("inf")
    for i in range(len(poly)):
        q = closest_on_segment(p, poly[i], poly[(i + 1) % len(poly)])
        d = dist(p, q)
        if d < best_d:
            best, best_d = q, d
    return best


def clip_half_plane(poly: list[XY], normal: XY, c: float = 0.0) -> list[XY]:
    """Keep the part of `poly` where dot(normal, p) >= c (Sutherland-Hodgman)."""
    def side(p: XY) -> float:
        return normal[0] * p[0] + normal[1] * p[1] - c

    out: list[XY] = []
    n = len(poly)
    for i in range(n):
        cur, nxt = poly[i], poly[(i + 1) % n]
        sc, sn = side(cur), side(nxt)
        if sc >= 0:
            out.append(cur)
        if (sc >= 0) != (sn >= 0):
            t = sc / (sc - sn)
            out.append((cur[0] + t * (nxt[0] - cur[0]), cur[1] + t * (nxt[1] - cur[1])))
    return out


def clip_wedge(poly: list[XY], apex: XY, from_deg: float, to_deg: float) -> list[XY]:
    """Part of `poly` inside the wedge from apex, clockwise from `from_deg` to
    `to_deg` (compass degrees). Wedge width must be <= 180 degrees."""
    width = (to_deg - from_deg) % 360.0 or 360.0
    if width > 180.0 + 1e-9:
        raise ValueError("wedge wider than 180 degrees")
    shifted = [(p[0] - apex[0], p[1] - apex[1]) for p in poly]
    # Left edge (from_deg): keep points clockwise of it. Right edge (to_deg): keep counter-clockwise.
    ux, uy = unit(from_deg)
    part = clip_half_plane(shifted, (uy, -ux))     # right-hand normal of from-ray
    vx, vy = unit(to_deg)
    part = clip_half_plane(part, (-vy, vx))        # left-hand normal of to-ray
    return [(p[0] + apex[0], p[1] + apex[1]) for p in part]


def ray_exit(poly: list[XY], origin: XY, bearing_deg: float) -> XY | None:
    """Farthest point where a ray from `origin` crosses the polygon boundary."""
    u = unit(bearing_deg)
    best_t = None
    for i in range(len(poly)):
        a, b = poly[i], poly[(i + 1) % len(poly)]
        ex, ey = b[0] - a[0], b[1] - a[1]
        den = u[0] * ey - u[1] * ex
        if abs(den) < 1e-12:
            continue
        wx, wy = a[0] - origin[0], a[1] - origin[1]
        t = (wx * ey - wy * ex) / den
        s = (wx * u[1] - wy * u[0]) / den
        if t >= 0 and 0 <= s <= 1 and (best_t is None or t > best_t):
            best_t = t
    if best_t is None:
        return None
    return (origin[0] + u[0] * best_t, origin[1] + u[1] * best_t)


def bounding_box(poly: list[XY]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return min(xs), min(ys), max(xs), max(ys)
