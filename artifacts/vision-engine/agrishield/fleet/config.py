"""Fleet settings (the `fleet:` YAML section).

Kept separate from agrishield/config.py so the single-drone system keeps
working unchanged. Numbers marked GUESS have not been measured on real
hardware yet and must be tuned during field testing.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any


class FleetConfigError(ValueError):
    pass


# Engineering ceiling of the planner (sector geometry and tick loop were
# exercised up to this many drones in simulation only). The deployment's own
# validated ceiling is fleet.max_fleet_size (default 4).
MAX_FLEET_SIZE = 16


@dataclass
class DroneSpec:
    """Performance of one airframe + battery. All GUESS values for a ~5 kg
    custom quad on 6S Li-ion; replace with logged flight data."""

    cruise_speed_ms: float = 10.0          # GUESS
    patrol_alt_m: float = 40.0             # above trees/foliage on most Texas ranches; GUESS
    endurance_min: float = 30.0            # full battery to 0 % at cruise, no wind; GUESS
    reserve_pct: float = 15.0              # never land with less than this
    climb_ms: float = 3.0
    descend_ms: float = 1.5                # ArduCopter LAND_SPEED_HIGH/WPNAV_SPEED_DN typical
    # Extra battery use per m/s of headwind, as a fraction of the no-wind rate. GUESS.
    wind_drain_per_ms: float = 0.03
    # Battery temperature limits (Li-ion / LiPo). Texas summer ground temps
    # can push packs past 50 C on the charger.
    max_launch_temp_c: float = 50.0
    max_flight_temp_c: float = 60.0
    min_launch_temp_c: float = 5.0
    hot_derate_start_c: float = 40.0       # capacity derating starts here; GUESS
    hot_derate_per_c: float = 0.01         # 1 % less usable capacity per C above; GUESS
    charge_pct_per_min: float = 2.0        # charger / swap rate on the ground; GUESS
    launch_min_pct: float = 90.0           # ready-for-duty threshold


@dataclass
class FleetDrone:
    """One drone of the fleet, as the running system connects to it."""

    id: str
    # "sim" (built-in simulated drone) or "mavlink" (ArduPilot over MAVLink).
    type: str = "sim"
    # pymavlink connection string. Give every drone its own port / radio, or put
    # mavlink-router in front and set target_sysid per drone.
    connection: str = ""
    baud: int = 57600
    target_sysid: int | None = None
    source_system: int = 255
    signing_key: str = ""
    require_signing: bool = False


@dataclass
class PatrolConfig:
    # "sectors": the original continuous sector duty with battery handover.
    # "perimeter": scheduled wall patrols that return to the pad to charge.
    mode: str = "sectors"
    interval_min: float = 30.0       # start a patrol at least this often
    drones_per_patrol: int = 0       # 0 = as many as max_drones (4 = full wall in one go)
    passes: int = 1                  # sweeps of each arc per sortie
    inset_m: float = 20.0            # fly this far inside the fence line
    alt_m: float | None = None       # default: spec.patrol_alt_m
    verify_alt_m: float = 25.0       # height for a verify look (lower = better detail)
    verify_hold_s: float = 60.0      # time over the spot before resuming / going home


@dataclass
class FleetConfig:
    # Run the fleet inside the main system (python -m agrishield). Off by
    # default: the single `drone:` section is used instead.
    enabled: bool = False
    # The drones the running system connects to (up to max_fleet_size). Empty = max_drones sim drones.
    drones: list[FleetDrone] = field(default_factory=list)
    # Farm boundary as [[lat, lon], ...] in order around the farm.
    boundary: list[list[float]] = field(default_factory=list)
    # Optional protected zones (crops, buildings) as lists of [lat, lon].
    protected_zones: list[list[list[float]]] = field(default_factory=list)
    # Launch / charging pad. Defaults to the boundary centroid.
    home_lat: float | None = None
    home_lon: float | None = None
    # Drones available on this farm (up to max_fleet_size). v1 / Phase 1 is ONE drone (Abdel,
    # 2026-12-17): default 1; `fleet_size` is accepted as the same setting.
    max_drones: int = 1
    target_response_s: float = 120.0       # worst-case time from alert to drone over target
    # 4-drone split: "quadrants" (NE/SE/SW/NW, cut along the N-S and E-W axes;
    # ~30 % faster worst-case response on square farms) or "compass"
    # (North/East/South/West wedges, each touching the farm centre).
    four_sector_layout: str = "quadrants"
    # "continuous": only as many drones on duty as the spares can keep relieving.
    # "max_response": up to max_fleet_size on duty for speed, accepting recharge gaps.
    coverage_mode: str = "continuous"
    # Seconds the relief drone and the outgoing drone must both be on station.
    handover_overlap_s: float = 30.0
    # Safety review item 8: floors under the computed thresholds (provisional,
    # until the battery is measured). Relief is called at or above
    # min_handover_pct, the drone heads home at or above min_return_reserve_pct.
    min_handover_pct: float = 30.0
    min_return_reserve_pct: float = 20.0
    # Airframe + battery profile (profiles/<name>.yaml). Production refuses to
    # launch with no profile or an unmeasured one (decision 3).
    profile: str = ""
    # Safety review item 9 / decision 4: the most drones this deployment has
    # been validated for. max_drones / the drones list may not exceed it.
    max_fleet_size: int = 4
    # Charging pads / battery swap stations at the home pad. 0 = one per drone.
    charging_pads: int = 0
    wind_speed_ms: float = 0.0             # used when telemetry has no wind estimate
    wind_from_deg: float = 0.0             # meteorological: direction wind blows FROM
    link_loss_s: float = 10.0
    tick_s: float = 0.5
    spec: DroneSpec = field(default_factory=DroneSpec)
    herding: "HerdingConfig" = field(default_factory=lambda: HerdingConfig())
    patrol: PatrolConfig = field(default_factory=PatrolConfig)

    def boundary_latlon(self) -> list[tuple[float, float]]:
        return [(float(p[0]), float(p[1])) for p in self.boundary]


@dataclass
class HerdingConfig:
    """Formation around the hogs. All GUESS: there is no published data on
    how close a drone must be to move a sounder of feral hogs; start high and
    come down during field trials."""

    standoff_m: float = 25.0           # driver distance behind the herd
    flank_angle_deg: float = 65.0      # flankers sit this far either side of the push axis
    flank_standoff_m: float = 30.0
    # Low enough to be heard and seen, high enough to clear mesquite and live
    # oak (often 8-12 m). There is no terrain/obstacle avoidance yet. GUESS.
    herd_alt_m: float = 18.0
    max_push_deviation_deg: float = 60.0  # how far off "straight away from the crops" the push may aim
    exit_margin_m: float = 60.0        # push this far beyond the boundary before stopping
    max_herd_s: float = 600.0
    lost_after_s: float = 45.0         # stop if the herd has not been seen for this long


def _build(cls, data: Any, path: str):
    if data is None:
        return cls()
    if not isinstance(data, dict):
        raise FleetConfigError(f"{path}: expected a mapping")
    names = {f.name: f for f in dataclasses.fields(cls)}
    unknown = set(data) - set(names)
    if unknown:
        raise FleetConfigError(f"{path}: unknown key(s) {sorted(unknown)}")
    kwargs = {}
    for k, v in data.items():
        if k == "spec":
            kwargs[k] = _build(DroneSpec, v, f"{path}.spec")
        elif k == "herding":
            kwargs[k] = _build(HerdingConfig, v, f"{path}.herding")
        elif k == "patrol":
            kwargs[k] = _build(PatrolConfig, v, f"{path}.patrol")
        elif k == "drones":
            if not isinstance(v, list):
                raise FleetConfigError(f"{path}.drones: expected a list")
            kwargs[k] = [_build(FleetDrone, d, f"{path}.drones[{i}]") for i, d in enumerate(v)]
        else:
            kwargs[k] = v
    return cls(**kwargs)


def load_fleet_config(data: dict | None) -> FleetConfig:
    data = dict(data or {})
    if "fleet_size" in data:
        size = data.pop("fleet_size")
        if "max_drones" in data and data["max_drones"] != size:
            raise FleetConfigError("fleet.fleet_size and fleet.max_drones disagree: set one of them")
        data["max_drones"] = size
    cfg = _build(FleetConfig, data, "fleet")
    if cfg.boundary and len(cfg.boundary) < 3:
        raise FleetConfigError("fleet.boundary needs at least 3 points")
    if cfg.four_sector_layout not in ("quadrants", "compass"):
        raise FleetConfigError("fleet.four_sector_layout must be 'quadrants' or 'compass'")
    if cfg.coverage_mode not in ("continuous", "max_response"):
        raise FleetConfigError("fleet.coverage_mode must be 'continuous' or 'max_response'")
    if not 1 <= cfg.max_fleet_size <= MAX_FLEET_SIZE:
        raise FleetConfigError(f"fleet.max_fleet_size must be 1-{MAX_FLEET_SIZE}")
    if not 1 <= cfg.max_drones <= cfg.max_fleet_size:
        raise FleetConfigError(f"fleet.max_drones must be 1-{cfg.max_fleet_size} (fleet.max_fleet_size, the "
                               "validated ceiling for this deployment)")
    if cfg.charging_pads < 0:
        raise FleetConfigError("fleet.charging_pads must be 0 (one per drone) or more")
    if not 0 < cfg.min_return_reserve_pct < cfg.min_handover_pct < cfg.spec.launch_min_pct:
        raise FleetConfigError("fleet: need 0 < min_return_reserve_pct < min_handover_pct < spec.launch_min_pct")
    if cfg.patrol.mode not in ("sectors", "perimeter"):
        raise FleetConfigError("fleet.patrol.mode must be 'sectors' or 'perimeter'")
    if not 1.0 <= cfg.patrol.interval_min <= 240.0:
        raise FleetConfigError("fleet.patrol.interval_min must be 1-240")
    if cfg.boundary and any(len(p) != 2 for p in cfg.boundary):
        raise FleetConfigError("fleet.boundary: each point must be [lat, lon]")
    ids = [d.id for d in cfg.drones]
    if len(ids) != len(set(ids)):
        raise FleetConfigError("fleet.drones: ids must be unique")
    if len(cfg.drones) > cfg.max_fleet_size:
        raise FleetConfigError(f"fleet.drones: at most {cfg.max_fleet_size} drones (fleet.max_fleet_size)")
    for d in cfg.drones:
        if d.type not in ("sim", "mavlink"):
            raise FleetConfigError(f"fleet.drones '{d.id}': type must be 'sim' or 'mavlink'")
        if d.type == "mavlink" and not d.connection:
            raise FleetConfigError(f"fleet.drones '{d.id}': set connection for a mavlink drone")
    if cfg.enabled and not cfg.boundary:
        raise FleetConfigError("fleet.enabled needs fleet.boundary (the farm outline)")
    return cfg


def fleet_home(cfg: FleetConfig) -> tuple[float, float]:
    """Charging pad: home_lat/lon, else the boundary centroid (same as the planner)."""
    if cfg.home_lat is not None and cfg.home_lon is not None:
        return cfg.home_lat, cfg.home_lon
    from .sectors import plan_fleet
    plan = plan_fleet(cfg, available=max(1, len(cfg.drones) or cfg.max_drones))
    return plan.frame.to_latlon(*plan.home)
