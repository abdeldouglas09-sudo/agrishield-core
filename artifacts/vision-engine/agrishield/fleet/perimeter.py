"""Perimeter "wall" patrols: drones sweep the farm boundary on a schedule.

Instead of hovering over sectors all day, the fleet launches a patrol every
`interval_min` (30 minutes or less). A patrol splits the fence line into one
arc per drone; each drone flies out to its arc, sweeps it `passes` times a
little inside the fence (`inset_m`), and flies home to the charging pad. With
4 drones the four arcs join up into a complete moving wall around the farm.

Whether the schedule is achievable is a matter of arithmetic, not software:
each drone needs flight time for the sortie plus charging time before it can
fly again. `plan_perimeter()` does that sum and says plainly when the fleet
cannot keep up (and what would fix it: more drones, battery swaps, faster
charging, fewer drones per patrol, or a longer interval).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import energy
from .config import DroneSpec, PatrolConfig
from .geometry import XY, bearing, centroid, dist


@dataclass
class Arc:
    name: str
    points: list[XY]
    length_m: float

    @property
    def start(self) -> XY:
        return self.points[0]


@dataclass
class PerimeterPlan:
    perimeter_m: float
    drones_per_patrol: int
    arcs: list[Arc]
    sortie_min: float                 # one drone: launch, fly arc, return, land
    sortie_pct: float                 # battery one sortie costs (worst arc)
    recharge_min: float
    drones_needed: int                # to hold the interval indefinitely
    have: int
    feasible: bool
    warnings: list[str] = field(default_factory=list)

    def summary(self) -> dict:
        return {"perimeter_km": round(self.perimeter_m / 1000, 2), "drones_per_patrol": self.drones_per_patrol,
                "arc_km": [round(a.length_m / 1000, 2) for a in self.arcs],
                "sortie_min": round(self.sortie_min, 1), "sortie_battery_pct": round(self.sortie_pct),
                "recharge_min": round(self.recharge_min, 1), "drones_needed": self.drones_needed,
                "drones_available": self.have, "feasible": self.feasible, "warnings": self.warnings}


def _inset(boundary: list[XY], inset_m: float) -> list[XY]:
    c = centroid(boundary)
    out = []
    for p in boundary:
        d = dist(p, c)
        k = max(0.0, (d - inset_m) / d) if d > 0 else 1.0
        out.append((c[0] + (p[0] - c[0]) * k, c[1] + (p[1] - c[1]) * k))
    return out


def _ring_length(ring: list[XY]) -> float:
    return sum(dist(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring)))


def _point_at(ring: list[XY], s: float) -> tuple[XY, int]:
    """Point at distance s along the closed ring, and the index of the segment it is on."""
    total = _ring_length(ring)
    s %= total
    for i in range(len(ring)):
        a, b = ring[i], ring[(i + 1) % len(ring)]
        L = dist(a, b)
        if s <= L or i == len(ring) - 1:
            t = 0.0 if L == 0 else min(1.0, s / L)
            return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t), i
        s -= L
    return ring[0], 0


def split_arcs(boundary: list[XY], n: int, inset_m: float = 20.0, offset_m: float = 0.0) -> list[Arc]:
    """Cut the (inset) fence line into n arcs of equal length, keeping corners."""
    ring = _inset(boundary, inset_m)
    total = _ring_length(ring)
    names = {1: ["Wall"], 2: ["Wall A", "Wall B"], 3: ["Wall A", "Wall B", "Wall C"],
             4: ["Wall 1", "Wall 2", "Wall 3", "Wall 4"]}.get(n, [f"Wall {i + 1}" for i in range(n)])
    arcs = []
    for k in range(n):
        s0 = offset_m + total * k / n
        s1 = offset_m + total * (k + 1) / n
        p0, i0 = _point_at(ring, s0)
        p1, i1 = _point_at(ring, s1 - 1e-6)
        pts = [p0]
        i = i0
        steps = 0
        while i != i1 and steps < len(ring):
            i = (i + 1) % len(ring)
            pts.append(ring[i])
            steps += 1
        pts.append(p1)
        arcs.append(Arc(names[k], pts, total / n))
    return arcs


def sortie_cost(arc: Arc, home: XY, spec: DroneSpec, alt_m: float, passes: int = 1,
                wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0) -> tuple[float, float]:
    """(minutes, battery %) for one drone: home -> arc start -> sweep -> home."""
    w = (wind_speed_ms, wind_from_deg)
    pct = energy.leg_cost_pct(dist(home, arc.start), spec, bearing(home, arc.start), *w, alt_m=alt_m)
    sec = energy.leg_time_s(dist(home, arc.start), spec, bearing(home, arc.start), *w) + alt_m / spec.climb_ms
    pts = arc.points
    for p in range(passes):
        seq = pts if p % 2 == 0 else list(reversed(pts))
        for a, b in zip(seq, seq[1:]):
            pct += energy.leg_cost_pct(dist(a, b), spec, bearing(a, b), *w)
            sec += energy.leg_time_s(dist(a, b), spec, bearing(a, b), *w)
    end = pts[-1] if passes % 2 == 1 else pts[0]
    pct += energy.leg_cost_pct(dist(end, home), spec, bearing(end, home), *w, alt_m=alt_m, descending=True)
    sec += energy.leg_time_s(dist(end, home), spec, bearing(end, home), *w) + alt_m / spec.descend_ms
    return sec / 60.0, pct


def plan_perimeter(boundary: list[XY], home: XY, spec: DroneSpec, cfg: PatrolConfig, have: int,
                   wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0) -> PerimeterPlan:
    m = max(1, min(have, cfg.drones_per_patrol or have))
    alt = cfg.alt_m or spec.patrol_alt_m
    arcs = split_arcs(boundary, m, cfg.inset_m)
    costs = [sortie_cost(a, home, spec, alt, cfg.passes, wind_speed_ms, wind_from_deg) for a in arcs]
    sortie_min = max(c[0] for c in costs)
    sortie_pct = max(c[1] for c in costs)
    usable = spec.launch_min_pct - spec.reserve_pct
    recharge = sortie_pct / max(spec.charge_pct_per_min, 1e-6)
    # Each drone is busy for (sortie + recharge); a new patrol of m drones every interval.
    cycle = sortie_min + recharge
    needed = m * max(1, math.ceil(cycle / cfg.interval_min - 1e-9))
    warnings = []
    feasible = True
    if sortie_pct > usable:
        feasible = False
        warnings.append(f"one arc ({arcs[0].length_m / 1000:.1f} km) costs {sortie_pct:.0f}% battery, more than the "
                        f"{usable:.0f}% usable: use more drones per patrol or add charging pads at the fence")
    if needed > have:
        feasible = False
        warnings.append(
            f"a patrol of {m} drone(s) every {cfg.interval_min:.0f} min needs {needed} drones (each sortie "
            f"{sortie_min:.0f} min + {recharge:.0f} min charging), have {have}. Patrols will start late until a "
            f"drone is charged. Fixes: battery swaps / faster charging, more drones, fewer drones per patrol, "
            f"or a longer interval.")
    if cfg.interval_min > 30:
        warnings.append("interval is longer than 30 minutes")
    return PerimeterPlan(_ring_length(_inset(boundary, cfg.inset_m)), m, arcs, sortie_min, sortie_pct, recharge,
                         needed, have, feasible, warnings)
