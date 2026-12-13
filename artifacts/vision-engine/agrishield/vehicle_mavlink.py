"""Real drone over MAVLink (ArduPilot / ArduCopter, also ArduPilot SITL).

Works with any link pymavlink understands: a USB telemetry radio, UDP from
MAVProxy / Mission Planner / QGroundControl forwarding, or TCP to SITL.
"""

from __future__ import annotations

import logging
import threading
import time

from pymavlink import mavutil

from .vehicle import Telemetry, Vehicle

log = logging.getLogger(__name__)

mavlink = mavutil.mavlink

# ArduCopter flight modes (used when pymavlink cannot work out the mapping).
COPTER_MODES = {
    "STABILIZE": 0, "ACRO": 1, "ALT_HOLD": 2, "AUTO": 3, "GUIDED": 4, "LOITER": 5,
    "RTL": 6, "CIRCLE": 7, "LAND": 9, "DRIFT": 11, "SPORT": 13, "POSHOLD": 16, "BRAKE": 17,
    "SMART_RTL": 21,
}

HEARTBEAT_TIMEOUT_S = 3.0


class MavlinkVehicle(Vehicle):
    kind = "mavlink"

    def __init__(self, connection: str, baud: int = 57600):
        self.connection = connection
        self.baud = baud
        self.master: mavutil.mavfile | None = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._ack_cond = threading.Condition()
        self._acks: dict[int, tuple[int, float]] = {}  # command -> (result, time)
        self._t = Telemetry()
        self._last_hb = 0.0
        self._target_system = 1
        self._target_component = 1
        self._streams_requested = False
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._threads = [
            threading.Thread(target=self._reader, name="mav-reader", daemon=True),
            threading.Thread(target=self._gcs_heartbeat, name="mav-heartbeat", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def stop(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=3)
        if self.master is not None:
            try:
                self.master.close()
            except Exception:
                pass

    # ── Telemetry ─────────────────────────────────────────────────────────────

    def telemetry(self) -> Telemetry:
        with self._state_lock:
            t = Telemetry(**self._t.to_dict())
        t.connected = (time.monotonic() - self._last_hb) < HEARTBEAT_TIMEOUT_S
        return t

    # ── Commands ──────────────────────────────────────────────────────────────

    def set_mode(self, mode: str) -> bool:
        mode = mode.upper()
        if self.telemetry().mode == mode:
            return True
        mapping: dict = {}
        if self.master is not None:
            try:
                mapping = self.master.mode_mapping() or {}
            except Exception:
                mapping = {}
        number = mapping.get(mode, COPTER_MODES.get(mode))
        if number is None:
            log.error("unknown flight mode %s", mode)
            return False
        self._command(mavlink.MAV_CMD_DO_SET_MODE, mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED, number)
        return self._wait(lambda t: t.mode == mode, 5.0)

    def arm(self) -> bool:
        if self.telemetry().armed:
            return True
        result = self._command(mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
        if result not in (None, mavlink.MAV_RESULT_ACCEPTED, mavlink.MAV_RESULT_IN_PROGRESS):
            log.error("arming rejected by autopilot (result %s): check pre-arm messages", result)
            return False
        return self._wait(lambda t: t.armed, 10.0)

    def takeoff(self, alt_m: float) -> bool:
        result = self._command(mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, 0, 0, alt_m)
        return result in (mavlink.MAV_RESULT_ACCEPTED, mavlink.MAV_RESULT_IN_PROGRESS)

    def goto(self, lat: float, lon: float, alt_m: float) -> bool:
        if self.master is None:
            return False
        type_mask = 0b0000_1111_1111_1000  # use position only
        with self._send_lock:
            self.master.mav.set_position_target_global_int_send(
                0,
                self._target_system,
                self._target_component,
                mavlink.MAV_FRAME_GLOBAL_RELATIVE_ALT_INT,
                type_mask,
                int(lat * 1e7),
                int(lon * 1e7),
                float(alt_m),
                0, 0, 0, 0, 0, 0, 0, 0,
            )
        return True

    def set_speed(self, speed_ms: float) -> bool:
        result = self._command(mavlink.MAV_CMD_DO_CHANGE_SPEED, 1, speed_ms, -1, 0)
        return result == mavlink.MAV_RESULT_ACCEPTED

    def look_at(self, lat: float, lon: float) -> bool:
        result = self._command(mavlink.MAV_CMD_DO_SET_ROI_LOCATION, 0, 0, 0, 0, lat, lon, 0)
        if result != mavlink.MAV_RESULT_ACCEPTED:  # older firmware
            result = self._command(mavlink.MAV_CMD_DO_SET_ROI, 0, 0, 0, 0, lat, lon, 0)
        return result == mavlink.MAV_RESULT_ACCEPTED

    # ── Internals ─────────────────────────────────────────────────────────────

    def _wait(self, pred, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not self._stop.is_set():
            if pred(self.telemetry()):
                return True
            time.sleep(0.1)
        return False

    def _command(self, command: int, *params: float, timeout: float = 3.0, retries: int = 2) -> int | None:
        """Send COMMAND_LONG and wait for its COMMAND_ACK. Returns the result or None."""
        if self.master is None:
            return None
        p = list(params) + [0.0] * (7 - len(params))
        for attempt in range(retries + 1):
            sent_at = time.monotonic()
            with self._send_lock:
                self.master.mav.command_long_send(
                    self._target_system, self._target_component, command, attempt, *p[:7]
                )
            with self._ack_cond:
                deadline = sent_at + timeout
                while True:
                    ack = self._acks.get(command)
                    if ack and ack[1] >= sent_at:
                        return ack[0]
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._ack_cond.wait(remaining)
        log.warning("no COMMAND_ACK for command %s", command)
        return None

    def _connect(self) -> bool:
        try:
            log.info("connecting to drone: %s", self.connection)
            self.master = mavutil.mavlink_connection(
                self.connection, baud=self.baud, source_system=255, source_component=190, autoreconnect=True
            )
            return True
        except Exception as exc:
            log.error("cannot open MAVLink connection %s: %s", self.connection, exc)
            self.master = None
            return False

    def _gcs_heartbeat(self) -> None:
        # ArduPilot's GCS failsafe expects a ground station heartbeat.
        while not self._stop.wait(1.0):
            if self.master is None:
                continue
            try:
                with self._send_lock:
                    self.master.mav.heartbeat_send(mavlink.MAV_TYPE_GCS, mavlink.MAV_AUTOPILOT_INVALID, 0, 0, 0)
            except Exception as exc:
                log.debug("heartbeat send failed: %s", exc)

    def _request_streams(self) -> None:
        with self._send_lock:
            self.master.mav.request_data_stream_send(
                self._target_system, self._target_component, mavlink.MAV_DATA_STREAM_ALL, 4, 1
            )
        for msg_id, hz in ((33, 4), (1, 1), (24, 1), (74, 4)):
            with self._send_lock:
                self.master.mav.command_long_send(
                    self._target_system, self._target_component,
                    mavlink.MAV_CMD_SET_MESSAGE_INTERVAL, 0, msg_id, 1e6 / hz, 0, 0, 0, 0, 0,
                )

    def _request_home(self) -> None:
        with self._send_lock:
            self.master.mav.command_long_send(
                self._target_system, self._target_component,
                mavlink.MAV_CMD_REQUEST_MESSAGE, 0, 242, 0, 0, 0, 0, 0, 0,
            )

    def _reader(self) -> None:
        while not self._stop.is_set():
            if self.master is None and not self._connect():
                self._stop.wait(3.0)
                continue
            try:
                msg = self.master.recv_match(blocking=True, timeout=1.0)
            except Exception as exc:
                log.warning("MAVLink read error: %s", exc)
                time.sleep(1.0)
                continue
            now = time.monotonic()
            if msg is None:
                if self._streams_requested and now - self._last_hb > 10:
                    self._streams_requested = False  # ask again after the link comes back
                continue
            self._handle(msg, now)

    def _handle(self, msg, now: float) -> None:
        mtype = msg.get_type()
        if mtype == "BAD_DATA":
            return
        if mtype == "HEARTBEAT":
            if msg.type == mavlink.MAV_TYPE_GCS or msg.autopilot == mavlink.MAV_AUTOPILOT_INVALID:
                return
            self._target_system = msg.get_srcSystem()
            self._target_component = msg.get_srcComponent()
            was_connected = (now - self._last_hb) < HEARTBEAT_TIMEOUT_S
            self._last_hb = now
            with self._state_lock:
                self._t.armed = bool(msg.base_mode & mavlink.MAV_MODE_FLAG_SAFETY_ARMED)
                self._t.mode = mavutil.mode_string_v10(msg).upper()
            if not was_connected:
                log.info("drone heartbeat received (system %s), mode %s", self._target_system, self._t.mode)
            if not self._streams_requested:
                self._streams_requested = True
                self._request_streams()
            if self._t.home_lat is None and int(now) % 5 == 0:
                self._request_home()
            return
        with self._state_lock:
            t = self._t
            if mtype == "GLOBAL_POSITION_INT":
                t.lat = msg.lat / 1e7
                t.lon = msg.lon / 1e7
                t.rel_alt_m = msg.relative_alt / 1000.0
                if msg.hdg != 65535:
                    t.heading_deg = msg.hdg / 100.0
            elif mtype == "VFR_HUD":
                t.groundspeed_ms = float(msg.groundspeed)
            elif mtype == "SYS_STATUS":
                if msg.battery_remaining >= 0:
                    t.battery_pct = float(msg.battery_remaining)
                if msg.voltage_battery not in (0, 65535):
                    t.voltage_v = msg.voltage_battery / 1000.0
            elif mtype == "GPS_RAW_INT":
                t.gps_fix = int(msg.fix_type)
                t.gps_sats = int(msg.satellites_visible) if msg.satellites_visible != 255 else 0
            elif mtype == "HOME_POSITION":
                t.home_lat = msg.latitude / 1e7
                t.home_lon = msg.longitude / 1e7
            elif mtype == "STATUSTEXT":
                text = msg.text if isinstance(msg.text, str) else msg.text.decode(errors="ignore")
                t.last_message = text.strip("\x00 ")
                log.info("autopilot: %s", t.last_message)
        if mtype == "COMMAND_ACK":
            with self._ack_cond:
                self._acks[msg.command] = (msg.result, time.monotonic())
                self._ack_cond.notify_all()
