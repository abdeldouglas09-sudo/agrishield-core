"""Common interface for the drone, real (MAVLink) or simulated."""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field


@dataclass
class Telemetry:
    connected: bool = False
    lat: float | None = None
    lon: float | None = None
    rel_alt_m: float = 0.0
    heading_deg: float = 0.0
    groundspeed_ms: float = 0.0
    battery_pct: float | None = None
    voltage_v: float | None = None
    gps_fix: int = 0          # 0-1 none, 2 = 2D, 3 = 3D, 4+ = DGPS/RTK
    gps_sats: int = 0
    armed: bool = False
    mode: str = "UNKNOWN"
    home_lat: float | None = None
    home_lon: float | None = None
    last_message: str = ""
    # ── Link and safety state (added for the dashboard / failsafe layer) ──
    sysid: int | None = None          # MAVLink system id of this drone
    link_ok: bool = False             # transport open and heartbeats arriving
    heartbeat_age_s: float | None = None
    # Who set the current flight mode: "agrishield" (we asked for it) or
    # "external" (RC switch, another GCS, an autopilot failsafe).
    mode_source: str = "external"
    rc_override: bool = False         # pilot mode that we did not set: the pilot has the drone
    landed: bool | None = None        # from EXTENDED_SYS_STATE; None if unknown
    battery_temp_c: float | None = None
    wind_speed_ms: float | None = None
    wind_dir_deg: float | None = None  # direction the wind blows FROM, 0 = north
    # ArduPilot's own pre-arm verdict (SYS_STATUS MAV_SYS_STATUS_PREARM_CHECK);
    # None when the autopilot does not report it (simulator, old firmware).
    ready_to_arm: bool | None = None
    # Seconds since each safety-critical stream last updated (safety review
    # item 3). None = this vehicle does not report it. A frozen battery or
    # position value must never look live just because heartbeats continue.
    position_age_s: float | None = None
    battery_age_s: float | None = None
    gps_age_s: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


# ── Command confirmation (safety review item 4) ──────────────────────────────
# An accepted COMMAND_ACK / set_mode() == True only means "the autopilot heard
# it". A recovery command is done when the telemetry shows the mode it asked
# for. Before this, a refused RTL left the drone GUIDED and armed while the
# fleet showed "returning".

COMMAND_STATES = ("requested", "acknowledged", "confirmed", "rejected", "timed_out", "failed")

# Telemetry modes that confirm each recovery request.
CONFIRMS = {
    "RTL": frozenset({"RTL", "SMART_RTL", "LAND"}),
    "SMART_RTL": frozenset({"SMART_RTL", "RTL", "LAND"}),
    "LAND": frozenset({"LAND"}),
    "BRAKE": frozenset({"BRAKE"}),
    "LOITER": frozenset({"LOITER"}),
    "HOLD": frozenset({"BRAKE", "LOITER", "POSHOLD"}),
}


def send_mode(v: "Vehicle", mode: str) -> bool:
    """Send one recovery request through the vehicle's own method; never raises."""
    fn = {"RTL": getattr(v, "rtl", None), "LAND": getattr(v, "land", None), "HOLD": getattr(v, "hold", None)}.get(mode)
    try:
        return bool(fn() if fn is not None else v.set_mode(mode))
    except Exception:
        return False


@dataclass
class CommandOutcome:
    command: str
    state: str = "requested"
    detail: str = ""
    requested_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None

    @property
    def done(self) -> bool:
        return self.state in ("confirmed", "rejected", "timed_out", "failed")

    @property
    def ok(self) -> bool:
        return self.state == "confirmed"

    def finish(self, state: str, detail: str = "") -> "CommandOutcome":
        self.state, self.detail, self.finished_at = state, detail or self.detail, time.monotonic()
        return self

    @classmethod
    def request_mode(cls, v: "Vehicle", mode: str, timeout_s: float = 5.0, poll_s: float = 0.1) -> "CommandOutcome":
        """Blocking: send `mode`, then wait for the telemetry to show it."""
        mode = mode.upper()
        out = cls(mode)
        try:
            sent = send_mode(v, mode)
        except Exception as exc:   # pragma: no cover - send_mode already swallows
            return out.finish("failed", repr(exc))
        if not sent:
            return out.finish("rejected", "autopilot refused the command")
        out.state = "acknowledged"
        want = CONFIRMS.get(mode, frozenset({mode}))
        end = time.monotonic() + timeout_s
        while True:
            try:
                t = v.telemetry()
            except Exception as exc:
                return out.finish("failed", repr(exc))
            if t.mode in want:
                return out.finish("confirmed", f"mode {t.mode}")
            if time.monotonic() >= end:
                return out.finish("timed_out", f"accepted but mode still {t.mode} after {timeout_s:.0f} s")
            time.sleep(poll_s)


# Flight modes in which a human pilot is flying (ArduCopter names). Seeing one
# of these that AgriShield did not request means the pilot has taken over.
PILOT_MODES = frozenset({"STABILIZE", "ACRO", "ALT_HOLD", "LOITER", "POSHOLD", "SPORT", "DRIFT", "MANUAL", "FLOWHOLD"})


class Vehicle(ABC):
    """What the mission runner needs from a drone. All methods are blocking
    and return True on success; they must never raise on a link problem.

    The same interface is implemented by SimVehicle (vehicle_sim.py) and
    MavlinkVehicle (vehicle_mavlink.py), so mission and failsafe logic runs
    unchanged in simulation, against ArduPilot SITL, and on the real drone.
    """

    kind: str = "vehicle"

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def telemetry(self) -> Telemetry: ...

    @abstractmethod
    def set_mode(self, mode: str) -> bool: ...

    @abstractmethod
    def arm(self) -> bool: ...

    @abstractmethod
    def takeoff(self, alt_m: float) -> bool: ...

    @abstractmethod
    def goto(self, lat: float, lon: float, alt_m: float) -> bool: ...

    @abstractmethod
    def set_speed(self, speed_ms: float) -> bool: ...

    @abstractmethod
    def look_at(self, lat: float, lon: float) -> bool:
        """Point the nose / gimbal at a ground location (region of interest)."""

    # ── Safety commands. Defaults go through set_mode so every vehicle has them.

    def rtl(self) -> bool:
        """Return to launch (ArduPilot RTL)."""
        return self.set_mode("RTL")

    def land(self) -> bool:
        """Land where the drone is now."""
        return self.set_mode("LAND")

    def hold(self) -> bool:
        """Stop and hold position (BRAKE, falling back to LOITER)."""
        return self.set_mode("BRAKE") or self.set_mode("LOITER")

    def abort(self, reason: str = "") -> bool:
        """Immediate mission abort: stop where we are, then fly home."""
        held = self.hold()
        return self.rtl() or held

    def disarm(self, force: bool = False) -> bool:
        """Disarm the motors. force=True also works in the air (motors stop: the drone falls)."""
        return False

    # ── Deterrence payload (strobe / sound board on autopilot outputs)

    def set_relay(self, relay: int, on: bool) -> bool:
        """MAV_CMD_DO_SET_RELAY. False on vehicles without payload outputs."""
        return False

    def set_servo(self, channel: int, pwm: int) -> bool:
        """MAV_CMD_DO_SET_SERVO. False on vehicles without payload outputs."""
        return False

    # ── Autonomous missions (ArduPilot AUTO mode) ──────────────────────────────

    def upload_mission(self, points: list[tuple[float, float, float]], *, takeoff_alt_m: float | None = None,
                       rtl_at_end: bool = True) -> bool:
        """Replace the onboard mission with: takeoff, waypoints (lat, lon, alt_m above home), RTL."""
        return False

    def start_mission(self) -> bool:
        """Switch to AUTO and start the uploaded mission from the first item."""
        return False

    def link_health(self) -> dict:
        """Link diagnostics for the dashboard (transport, heartbeat age, packet loss, ...)."""
        t = self.telemetry()
        return {"transport": self.kind, "link_ok": t.connected, "heartbeat_age_s": t.heartbeat_age_s}
