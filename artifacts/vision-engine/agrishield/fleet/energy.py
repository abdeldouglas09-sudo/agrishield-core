"""Battery model: how much charge a flight leg costs and when a drone must leave.

Percentages are of a full pack. The model is linear in flight time, which is
close enough for planning margins; the reserve covers the error.
"""

from __future__ import annotations

import math

from .config import DroneSpec


def drain_pct_per_s(spec: DroneSpec) -> float:
    return 100.0 / (spec.endurance_min * 60.0)


def headwind_ms(track_deg: float, wind_speed_ms: float, wind_from_deg: float) -> float:
    """Headwind component (positive = against us) when flying along `track_deg`."""
    return wind_speed_ms * math.cos(math.radians(track_deg - wind_from_deg))


def leg_time_s(distance_m: float, spec: DroneSpec, track_deg: float = 0.0,
               wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0) -> float:
    gs = spec.cruise_speed_ms - headwind_ms(track_deg, wind_speed_ms, wind_from_deg)
    gs = max(gs, 0.25 * spec.cruise_speed_ms)   # strong headwind: assume we still crawl
    return distance_m / gs


def leg_cost_pct(distance_m: float, spec: DroneSpec, track_deg: float = 0.0,
                 wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0, alt_m: float = 0.0,
                 descending: bool = False) -> float:
    t = leg_time_s(distance_m, spec, track_deg, wind_speed_ms, wind_from_deg)
    # Climb or descent time at roughly hover power.
    t += alt_m / max(spec.descend_ms if descending else spec.climb_ms, 0.1)
    hw = max(0.0, headwind_ms(track_deg, wind_speed_ms, wind_from_deg))
    return t * drain_pct_per_s(spec) * (1.0 + spec.wind_drain_per_ms * hw)


def usable_fraction(spec: DroneSpec, battery_temp_c: float | None) -> float:
    """Hot packs sag under load and deliver less energy before the low-voltage
    cut-off. Derate linearly above `hot_derate_start_c` (GUESS)."""
    if battery_temp_c is None or battery_temp_c <= spec.hot_derate_start_c:
        return 1.0
    return max(0.5, 1.0 - spec.hot_derate_per_c * (battery_temp_c - spec.hot_derate_start_c))


def must_leave_pct(distance_home_m: float, track_home_deg: float, spec: DroneSpec, *,
                   wind_speed_ms: float = 0.0, wind_from_deg: float = 0.0,
                   alt_m: float = 0.0, battery_temp_c: float | None = None) -> float:
    """Battery % at which the drone must start home to land with `reserve_pct`."""
    cost = leg_cost_pct(distance_home_m, spec, track_home_deg, wind_speed_ms, wind_from_deg, alt_m, descending=True)
    need = spec.reserve_pct + cost
    # A derated pack's reported % overstates real energy: scale the requirement.
    return min(100.0, need / usable_fraction(spec, battery_temp_c))


def launch_blockers(spec: DroneSpec, battery_pct: float | None, battery_temp_c: float | None) -> list[str]:
    reasons = []
    if battery_pct is None or battery_pct < spec.launch_min_pct:
        reasons.append(f"battery {battery_pct if battery_pct is not None else '?'}% < {spec.launch_min_pct:.0f}%")
    if battery_temp_c is not None:
        if battery_temp_c > spec.max_launch_temp_c:
            reasons.append(f"battery {battery_temp_c:.0f}C too hot to launch")
        if battery_temp_c < spec.min_launch_temp_c:
            reasons.append(f"battery {battery_temp_c:.0f}C too cold to launch")
    return reasons
