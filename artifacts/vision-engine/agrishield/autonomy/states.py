"""The drone's behaviour states, in one place.

The single-drone loop has one explicit state at any time. Mission.state
(mission.py) holds the lower-case value; this enum names them and maps the
older verify-mission states onto the same picture, so the dashboard, the
decision log and any later diagnostic agent read one vocabulary.

    IDLE ─▶ LAUNCHING ─▶ PATROL ─▶ AUTONOMOUS_INTERCEPT ─▶ TARGET_VERIFY ─▶ DETERRENCE ─▶ RTL ─▶ IDLE
                                          ▲                                    │
                                          └────────────── SEARCH ◀─────────────┘
    any airborne state ─▶ MANUAL_OVERRIDE   (ELRS RC mode switch: pilot wins, no more commands)
    any airborne state ─▶ FAILSAFE_RTL / FAILSAFE_LAND (battery, geofence; failsafe.py)
"""

from __future__ import annotations

from enum import Enum


class DroneState(str, Enum):
    IDLE = "idle"
    LAUNCHING = "launching"
    PATROL = "patrol"
    AUTONOMOUS_INTERCEPT = "autonomous_intercept"
    TARGET_VERIFY = "target_verify"
    DETERRENCE = "deterrence"
    SEARCH = "search"
    RTL = "returning"
    MANUAL_OVERRIDE = "manual_override"
    FAILSAFE = "failsafe"


# Older "fly there and look" mission states, mapped onto the same vocabulary.
_LEGACY = {"queued": DroneState.IDLE, "transit": DroneState.AUTONOMOUS_INTERCEPT,
           "on_station": DroneState.TARGET_VERIFY, "completed": DroneState.IDLE,
           "failed": DroneState.IDLE, "cancelled": DroneState.IDLE}


def of_mission(state: str | None, *, rc_override: bool = False, failsafe_active: bool = False) -> DroneState:
    """The behaviour state for a Mission.state value plus live flags."""
    if rc_override:
        return DroneState.MANUAL_OVERRIDE
    if failsafe_active:
        return DroneState.FAILSAFE
    if not state:
        return DroneState.IDLE
    try:
        return DroneState(state)
    except ValueError:
        return _LEGACY.get(state, DroneState.IDLE)
