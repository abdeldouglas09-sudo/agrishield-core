"""Battery handover thresholds.

For a drone on duty two battery levels matter:

    must_leave   start home now or the reserve is gone (return leg + wind + heat)
    call_relief  launch the relief now, so it is on station `overlap_s` before
                 the active drone reaches must_leave

    call_relief = must_leave + drain * (relief launch + climb + transit + overlap)

Both are recomputed every tick from the drone's actual position, so a drone
patrolling the far corner of a big ranch calls its relief earlier than one
near the pad.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import energy
from .config import DroneSpec
from .geometry import XY, bearing, dist

LAUNCH_OVERHEAD_S = 20.0   # mode change + arm + spin-up; GUESS


@dataclass
class Thresholds:
    must_leave_pct: float
    call_relief_pct: float
    relief_eta_s: float


def thresholds(pos: XY, station: XY, home: XY, spec: DroneSpec, *, overlap_s: float,
               wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0,
               battery_temp_c: float | None = None) -> Thresholds:
    leave = energy.must_leave_pct(dist(pos, home), bearing(pos, home), spec,
                                  wind_speed_ms=wind_speed_ms, wind_from_deg=wind_from_deg,
                                  alt_m=spec.patrol_alt_m, battery_temp_c=battery_temp_c)
    eta = (LAUNCH_OVERHEAD_S + spec.patrol_alt_m / max(spec.climb_ms, 0.1)
           + energy.leg_time_s(dist(home, station), spec, bearing(home, station), wind_speed_ms, wind_from_deg))
    # While waiting the active drone also drifts around its patrol loop; the
    # leave threshold is recomputed every tick, so only the time matters here.
    call = leave + energy.drain_pct_per_s(spec) * (eta + overlap_s) / energy.usable_fraction(spec, battery_temp_c)
    return Thresholds(leave, min(100.0, call), eta)
