"""Fleet sizing and sector split from the farm boundary.

    1 drone   whole farm
    2 drones  two halves across the farm's long axis (North/South or West/East)
    3 drones  three 120-degree wedges (North, Southeast, Southwest)
    4 drones  quadrants NE / SE / SW / NW (default), or North / East / South /
              West wedges around the farm centre (four_sector_layout: compass)
    5+ drones n equal wedges, up to fleet.max_fleet_size (validated
              deployment ceiling, default 4; planner limit MAX_FLEET_SIZE)

The smallest fleet whose worst-case response time and battery round trip fit
is chosen; drones beyond that are relief spares for battery handover.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import energy
from .config import MAX_FLEET_SIZE, DroneSpec, FleetConfig
from .geometry import (
    M2_PER_ACRE, XY, LocalFrame, area, bearing, bounding_box, centroid, clip_wedge, closest_on_boundary,
    contains, dist,
)

SECTOR_LAYOUTS: dict[int, list[tuple[str, float]]] = {
    # name, centre bearing of the wedge
    1: [("Whole farm", 0.0)],
    3: [("North", 0.0), ("Southeast", 120.0), ("Southwest", 240.0)],
    4: [("North", 0.0), ("East", 90.0), ("South", 180.0), ("West", 270.0)],
}
QUADRANTS = [("Northeast", 45.0), ("Southeast", 135.0), ("Southwest", 225.0), ("Northwest", 315.0)]
COMPASS16 = ["North", "North-northeast", "Northeast", "East-northeast", "East", "East-southeast", "Southeast",
             "South-southeast", "South", "South-southwest", "Southwest", "West-southwest", "West",
             "West-northwest", "Northwest", "North-northwest"]
MIN_ON_STATION_MIN = 5.0   # a sector the drone can only watch for less than this is not feasible


@dataclass
class Sector:
    name: str
    polygon: list[XY]
    station: XY                      # loiter / standby point, inside the sector
    patrol: list[XY]                 # loop flown while on duty
    area_m2: float
    worst_response_s: float          # station -> farthest corner of the sector
    on_station_min: float            # watch time on a full battery after transit and return
    feasible: bool
    frame: LocalFrame = field(repr=False, default=None)  # type: ignore[assignment]

    @property
    def acres(self) -> float:
        return self.area_m2 / M2_PER_ACRE

    def station_latlon(self) -> tuple[float, float]:
        return self.frame.to_latlon(*self.station)

    def patrol_latlon(self) -> list[tuple[float, float]]:
        return [self.frame.to_latlon(*p) for p in self.patrol]

    def summary(self) -> dict:
        lat, lon = self.station_latlon()
        return {
            "name": self.name, "acres": round(self.acres, 1), "station": [round(lat, 6), round(lon, 6)],
            "worst_response_s": round(self.worst_response_s), "on_station_min": round(self.on_station_min, 1),
            "feasible": self.feasible,
        }


@dataclass
class FleetPlan:
    active: int
    spares: int
    sectors: list[Sector]
    farm_acres: float
    home: XY
    frame: LocalFrame
    boundary: list[XY]
    meets_response: bool
    warnings: list[str]
    drones_for_continuous: int = 0          # total drones to keep `active` on duty without gaps
    drones_for_response_target: int = 0     # total drones to meet the response target without gaps

    def summary(self) -> dict:
        return {
            "active_drones": self.active, "relief_spares": self.spares, "farm_acres": round(self.farm_acres),
            "drones_for_continuous": self.drones_for_continuous,
            "drones_for_response_target": self.drones_for_response_target,
            "meets_response_target": self.meets_response, "warnings": self.warnings,
            "sectors": [s.summary() for s in self.sectors],
        }


def _layout(n: int, boundary: list[XY], four: str = "quadrants") -> list[tuple[str, float]]:
    if n == 4 and four == "quadrants":
        return QUADRANTS
    if n == 2:
        x0, y0, x1, y1 = bounding_box(boundary)
        if (x1 - x0) > (y1 - y0) * 1.001:
            return [("West", 270.0), ("East", 90.0)]
        return [("North", 0.0), ("South", 180.0)]
    if n in SECTOR_LAYOUTS:
        return SECTOR_LAYOUTS[n]
    # Safety review item 9: more than 4 drones (fleet.max_fleet_size): n equal
    # wedges around the farm centre, named by the nearest 16-point compass
    # direction (unique up to 16 sectors), "Sector k" otherwise.
    centres = [i * 360.0 / n for i in range(n)]
    names = [COMPASS16[round(c / 22.5) % 16] for c in centres]
    if len(set(names)) != n:
        names = [f"Sector {i + 1}" for i in range(n)]
    return list(zip(names, centres))


def _station_for(poly: list[XY]) -> XY:
    c = centroid(poly)
    if contains(poly, c):
        return c
    # Odd-shaped sector (L-shaped farm): nearest boundary point, pulled 10 % toward the centroid.
    b = closest_on_boundary(poly, c)
    return (b[0] + (c[0] - b[0]) * 0.1, b[1] + (c[1] - b[1]) * 0.1)


def _patrol_for(poly: list[XY], station: XY, inset: float = 0.15) -> list[XY]:
    return [(p[0] + (station[0] - p[0]) * inset, p[1] + (station[1] - p[1]) * inset) for p in poly]


def split_sectors(boundary: list[XY], n: int, frame: LocalFrame, home: XY, spec: DroneSpec,
                  wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0,
                  four_layout: str = "quadrants") -> list[Sector]:
    if not 1 <= n <= MAX_FLEET_SIZE:
        raise ValueError(f"1-{MAX_FLEET_SIZE} sectors supported")
    apex = centroid(boundary)
    layout = _layout(n, boundary, four_layout)
    half = 180.0 / n if n > 1 else 180.0
    sectors = []
    for name, centre in layout:
        poly = list(boundary) if n == 1 else clip_wedge(boundary, apex, (centre - half) % 360, (centre + half) % 360)
        if len(poly) < 3 or area(poly) < 1.0:
            continue
        station = _station_for(poly)
        far = max(poly, key=lambda p: dist(station, p) + dist(p, home))
        worst = max(dist(station, p) for p in poly) / spec.cruise_speed_ms
        w = (wind_speed_ms, wind_from_deg)
        out_cost = energy.leg_cost_pct(dist(home, station), spec, bearing(home, station), *w, alt_m=spec.patrol_alt_m)
        # Worst excursion: station -> far corner -> home.
        exc = (energy.leg_cost_pct(dist(station, far), spec, bearing(station, far), *w)
               + energy.leg_cost_pct(dist(far, home), spec, bearing(far, home), *w, alt_m=spec.patrol_alt_m,
                                  descending=True))
        left = 100.0 - spec.reserve_pct - out_cost - exc
        on_station = max(0.0, left / energy.drain_pct_per_s(spec) / 60.0)
        sectors.append(Sector(name, poly, station, _patrol_for(poly, station), area(poly), worst,
                              on_station, on_station >= MIN_ON_STATION_MIN, frame))
    return sectors


def drones_per_sector(sec: Sector, cfg: FleetConfig) -> float:
    """Drones one sector needs for unbroken coverage: a full cycle (fly out,
    watch, fly home, recharge) divided by the useful watch time per cycle."""
    spec = cfg.spec
    drain_min = energy.drain_pct_per_s(spec) * 60.0
    watch = sec.on_station_min - (100.0 - spec.launch_min_pct) / drain_min - cfg.handover_overlap_s / 60.0
    if watch <= 0.5:
        return float("inf")
    airborne = (spec.launch_min_pct - spec.reserve_pct) / drain_min
    recharge = (spec.launch_min_pct - spec.reserve_pct) / max(spec.charge_pct_per_min, 1e-6)
    return (airborne + recharge) / watch


def fleet_needed(secs: list[Sector], cfg: FleetConfig) -> int:
    return math.ceil(sum(drones_per_sector(s, cfg) for s in secs) - 1e-9)


def plan_fleet(cfg: FleetConfig, available: int | None = None) -> FleetPlan:
    """Choose how many drones are on duty at once.

    coverage_mode "continuous" (default): never put more drones on duty than
    the fleet can keep relieving, even if that misses the response target.
    "max_response": put up to fleet.max_fleet_size on duty for the fastest
    response and accept gaps while they recharge.
    """
    pts = cfg.boundary_latlon()
    if len(pts) < 3:
        raise ValueError("farm boundary needs at least 3 points")
    frame = LocalFrame.around(pts)
    boundary = [frame.to_xy(*p) for p in pts]
    home = frame.to_xy(cfg.home_lat, cfg.home_lon) if cfg.home_lat is not None else centroid(boundary)
    have = max(1, available if available is not None else cfg.max_drones)
    warnings: list[str] = []

    options = {n: split_sectors(boundary, n, frame, home, cfg.spec, cfg.wind_speed_ms, cfg.wind_from_deg,
                                cfg.four_sector_layout) for n in range(1, min(cfg.max_fleet_size, have) + 1)}

    def meets(secs: list[Sector]) -> bool:
        return all(s.feasible and s.worst_response_s <= cfg.target_response_s for s in secs)

    n_resp = next((n for n, secs in options.items() if meets(secs)), max(options))
    if cfg.coverage_mode == "continuous":
        sustainable = [n for n, secs in options.items() if fleet_needed(secs, cfg) <= have]
        n = min(n_resp, max(sustainable)) if sustainable else 1
    else:
        n = n_resp
    secs = options[n]
    ok = meets(secs)
    need_resp = fleet_needed(options[n_resp], cfg)

    if not ok:
        worst = max(s.worst_response_s for s in secs)
        if n < n_resp:
            warnings.append(
                f"response target {cfg.target_response_s:.0f}s needs {n_resp} drone(s) on duty, and keeping "
                f"{n_resp} on duty around the clock needs {need_resp} drones; with {have} the fleet keeps {n} on "
                f"duty (worst response {worst:.0f}s). Faster charging/battery swaps or more drones fix this.")
        else:
            warnings.append(f"response target {cfg.target_response_s:.0f}s not met even with {n} drone(s) on duty "
                            f"(worst {worst:.0f}s)")
        short = [s.name for s in secs if not s.feasible]
        if short:
            warnings.append(f"battery too short for a useful watch in {short}; add charging pads nearer those sectors")
    needed = fleet_needed(secs, cfg)
    if needed > have:
        warnings.append(f"continuous coverage of {n} sector(s) needs {needed} drones, have {have}: expect gaps "
                        "while batteries recharge")
    if have == 1:
        warnings.append("single drone: coverage pauses while it recharges")
    plan = FleetPlan(n, have - n, secs, area(boundary) / M2_PER_ACRE, home, frame, boundary, ok, warnings)
    plan.drones_for_continuous = needed
    plan.drones_for_response_target = need_resp
    return plan


def resplit(plan: FleetPlan, n: int, cfg: FleetConfig) -> list[Sector]:
    """Sectors for a different number of on-duty drones (e.g. one went home)."""
    return split_sectors(plan.boundary, max(1, min(cfg.max_fleet_size, n)), plan.frame, plan.home, cfg.spec,
                         cfg.wind_speed_ms, cfg.wind_from_deg, cfg.four_sector_layout)


def capacity_report(cfg: FleetConfig, plan: FleetPlan) -> dict:
    """Safety review item 9: an honest capacity statement for this fleet size:
    drones vs sectors on duty vs relief spares vs charging pads. Nothing here
    is hidden in a plan that "looks" covered."""
    drones = plan.active + plan.spares
    pads = cfg.charging_pads or drones
    warnings = list(plan.warnings)
    if pads < drones:
        warnings.append(f"charging: {pads} pad(s) for {drones} drones; drones landing together queue for a pad, "
                        "which the plan does not model (expect longer recharge gaps)")
    if plan.drones_for_continuous > drones:
        warnings.append(f"uncovered time: continuous coverage needs {plan.drones_for_continuous} drones, have {drones}")
    if plan.spares == 0 and drones > 1:
        warnings.append("no relief spare: every battery swap leaves a sector uncovered")
    return {"drones": drones, "max_fleet_size": cfg.max_fleet_size, "on_duty": plan.active, "spares": plan.spares,
            "charging_pads": pads, "drones_for_continuous": plan.drones_for_continuous,
            "drones_for_response_target": plan.drones_for_response_target,
            "meets_response_target": plan.meets_response, "warnings": warnings}
