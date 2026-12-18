"""Is the telemetry good enough to fly on? (safety review item 3)

Missing, non-finite, out-of-range and stale safety-critical values are
problems. Before this module, `None` meant "the simulator has no such sensor"
and was treated as permission, and NaN slipped through every `<` comparison.
"""

from __future__ import annotations

import math

from .config import SafetyConfig
from .vehicle import Telemetry


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def problems(t: Telemetry, safety: SafetyConfig, *, need_position: bool = True) -> list[tuple[str, str]]:
    """(kind, reason) pairs; kind is "invalid" or "stale". Empty = usable."""
    out: list[tuple[str, str]] = []
    b = t.battery_pct
    if b is None:
        out.append(("invalid", "battery level unknown (no battery telemetry)"))
    elif not _finite(b) or not 0.0 <= b <= 100.0:
        out.append(("invalid", f"battery level {b!r} is not a valid percentage"))
    if t.voltage_v is not None and (not _finite(t.voltage_v) or t.voltage_v <= 0):
        out.append(("invalid", f"battery voltage {t.voltage_v!r} is not valid"))
    if need_position:
        if t.lat is None or t.lon is None:
            out.append(("invalid", "position unknown"))
        elif not (_finite(t.lat) and _finite(t.lon) and -90 <= t.lat <= 90 and -180 <= t.lon <= 180):
            out.append(("invalid", f"position {t.lat!r}, {t.lon!r} is not valid"))
        if not _finite(t.rel_alt_m):
            out.append(("invalid", "altitude is not a number"))
    for stream, limit in (("position", safety.max_position_age_s), ("battery", safety.max_battery_age_s),
                          ("gps", safety.max_gps_age_s)):
        age = getattr(t, f"{stream}_age_s", None)
        if age is not None and (not _finite(age) or age > limit):
            out.append(("stale", f"{stream} telemetry is {age:.0f} s old (limit {limit:.0f} s)"
                        if _finite(age) else f"{stream} telemetry age unknown"))
    return out


def summary(found: list[tuple[str, str]]) -> str:
    return "; ".join(r for _, r in found)
