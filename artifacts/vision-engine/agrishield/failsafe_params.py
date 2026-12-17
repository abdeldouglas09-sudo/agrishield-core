"""ArduPilot's own failsafes, checked as a separate safety layer (safety review item 3).

The ground station's rules (failsafe.py) only work while the radio link works.
If the link is gone, only the autopilot can bring the drone home, so these
parameters must be set on the flight controller. In production, launch is
refused when they cannot be read or are wrong.

Values follow ArduCopter 4.x: 0 always means "disabled".
"""

from __future__ import annotations

# name -> (rule, explanation)
REQUIRED: dict[str, tuple[str, str]] = {
    "FS_GCS_ENABLE": ("nonzero", "ground-station (radio link) failsafe"),
    "FS_THR_ENABLE": ("nonzero", "RC / throttle failsafe"),
    "BATT_FS_LOW_ACT": ("nonzero", "low-battery failsafe action"),
    "BATT_FS_CRT_ACT": ("nonzero", "critical-battery failsafe action"),
    "BATT_LOW_VOLT": ("positive", "low-battery voltage threshold"),
    "BATT_CRT_VOLT": ("positive", "critical-battery voltage threshold"),
    "FENCE_ENABLE": ("nonzero", "onboard geofence"),
    "FENCE_ACTION": ("nonzero", "onboard geofence action"),
}


def problems(values: dict[str, float]) -> list[str]:
    out = []
    for name, (rule, what) in REQUIRED.items():
        if name not in values or values[name] is None:
            out.append(f"{name} ({what}) could not be read from the flight controller")
            continue
        v = float(values[name])
        if rule == "nonzero" and v == 0:
            out.append(f"{name} = 0: the {what} is disabled on the flight controller")
        elif rule == "positive" and v <= 0:
            out.append(f"{name} = {v:g}: the {what} is not set")
    if not out and values.get("BATT_CRT_VOLT", 0) >= values.get("BATT_LOW_VOLT", 0):
        out.append("BATT_CRT_VOLT must be below BATT_LOW_VOLT")
    return out
