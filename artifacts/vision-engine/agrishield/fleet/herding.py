"""Directional herding: push hogs out of the farm, away from crops.

    push bearing  the bearing, within +-max_push_deviation of "straight away
                  from the nearest protected zone", with the shortest run to
                  the farm boundary
    driver        behind the herd (on the crop side) at `standoff_m`
    flankers      either side, slightly behind, so the herd cannot curl back
                  around the driver; with 2 drones the single flanker takes the
                  side nearer the crops

The formation is recomputed from every new herd position estimate.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import HerdingConfig
from .geometry import XY, bearing, centroid, closest_on_boundary, contains, dist, offset, ray_exit


@dataclass
class Formation:
    push_deg: float
    exit_point: XY | None
    driver: XY
    flankers: list[XY]


def threat_origin(herd: XY, protected: list[list[XY]], boundary: list[XY]) -> XY:
    """The point the herd must be pushed away from: nearest protected zone,
    or the farm centre when no zones are configured."""
    best, best_d = None, float("inf")
    for zone in protected:
        if contains(zone, herd):
            return centroid(zone)
        q = closest_on_boundary(zone, herd)
        if dist(q, herd) < best_d:
            best, best_d = q, dist(q, herd)
    return best if best is not None else centroid(boundary)


def push_bearing(herd: XY, boundary: list[XY], protected: list[list[XY]], cfg: HerdingConfig) -> tuple[float, XY | None]:
    origin = threat_origin(herd, protected, boundary)
    away = bearing(origin, herd) if dist(origin, herd) > 1.0 else 0.0
    if not contains(boundary, herd):
        return away, None
    best = (away, ray_exit(boundary, herd, away))
    best_len = dist(herd, best[1]) if best[1] else float("inf")
    step = 10
    dev = int(cfg.max_push_deviation_deg)
    for d in range(-dev, dev + 1, step):
        b = (away + d) % 360.0
        exit_pt = ray_exit(boundary, herd, b)
        if exit_pt is None:
            continue
        # Never aim the push across a protected zone.
        if any(_segment_hits(zone, herd, exit_pt) for zone in protected):
            continue
        # Slight preference for straight away from the crops (5 % per 10 deg).
        L = dist(herd, exit_pt) * (1.0 + 0.005 * abs(d))
        if L < best_len:
            best, best_len = (b, exit_pt), L
    return best


def _segment_hits(zone: list[XY], a: XY, b: XY, samples: int = 20) -> bool:
    return any(contains(zone, (a[0] + (b[0] - a[0]) * i / samples, a[1] + (b[1] - a[1]) * i / samples))
               for i in range(samples + 1))


def formation(herd: XY, n_drones: int, boundary: list[XY], protected: list[list[XY]],
              cfg: HerdingConfig) -> Formation:
    push, exit_pt = push_bearing(herd, boundary, protected, cfg)
    driver = offset(herd, push + 180.0, cfg.standoff_m)
    back = 180.0 - cfg.flank_angle_deg
    left = offset(herd, push - back, cfg.flank_standoff_m)
    right = offset(herd, push + back, cfg.flank_standoff_m)
    flankers: list[XY] = []
    if n_drones >= 3:
        flankers = [left, right]
    elif n_drones == 2:
        origin = threat_origin(herd, protected, boundary)
        flankers = [left if dist(left, origin) < dist(right, origin) else right]
    return Formation(push, exit_pt, driver, flankers)


def herd_is_out(herd: XY, boundary: list[XY], cfg: HerdingConfig) -> bool:
    return not contains(boundary, herd) and dist(herd, closest_on_boundary(boundary, herd)) >= cfg.exit_margin_m
