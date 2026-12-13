"""A tiny MAVLink autopilot (ArduCopter-like) for tests: speaks real MAVLink
over UDP, accepts mode / arm / takeoff / goto / RTL and flies a point mass."""

from __future__ import annotations

import math
import threading
import time

from pymavlink import mavutil

from agrishield.geo import bearing_deg, destination, haversine_m
from agrishield.vehicle_mavlink import COPTER_MODES

m = mavutil.mavlink
MODE_NAMES = {v: k for k, v in COPTER_MODES.items()}


class FakeAutopilot:
    def __init__(self, port: int, home=(31.95, 35.93), speed_factor: float = 20.0, battery: float = 90.0):
        # Send to the GCS, which listens with udpin on `port`.
        self.conn = mavutil.mavlink_connection(f"udpout:127.0.0.1:{port}", source_system=1, source_component=1)
        self.lat, self.lon = home
        self.home = home
        self.alt = 0.0
        self.armed = False
        self.mode = COPTER_MODES["LOITER"]
        self.target: tuple[float, float, float] | None = None
        self.speed = 5.0
        self.speed_factor = speed_factor
        self.battery = battery
        self.commands: list[int] = []
        self.roi = None
        self._stop = threading.Event()

    def start(self):
        for fn in (self._sender, self._receiver, self._physics):
            threading.Thread(target=fn, daemon=True).start()

    def stop(self):
        self._stop.set()

    # MAVLink out
    def _sender(self):
        while not self._stop.wait(0.2):
            base = m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (m.MAV_MODE_FLAG_SAFETY_ARMED if self.armed else 0)
            self.conn.mav.heartbeat_send(m.MAV_TYPE_QUADROTOR, m.MAV_AUTOPILOT_ARDUPILOTMEGA, base, self.mode,
                                         m.MAV_STATE_ACTIVE)
            self.conn.mav.global_position_int_send(0, int(self.lat * 1e7), int(self.lon * 1e7),
                                                   int(self.alt * 1000), int(self.alt * 1000), 0, 0, 0, 0)
            self.conn.mav.sys_status_send(0, 0, 0, 500, 15800, -1, int(self.battery), 0, 0, 0, 0, 0, 0)
            self.conn.mav.gps_raw_int_send(0, 3, int(self.lat * 1e7), int(self.lon * 1e7), 0, 65535, 65535, 0, 0, 12)

    def _ack(self, cmd, result=m.MAV_RESULT_ACCEPTED):
        self.conn.mav.command_ack_send(cmd, result)

    # MAVLink in
    def _receiver(self):
        while not self._stop.is_set():
            msg = self.conn.recv_match(blocking=True, timeout=0.5)
            if msg is None:
                continue
            t = msg.get_type()
            if t == "COMMAND_LONG":
                c = msg.command
                self.commands.append(c)
                if c == m.MAV_CMD_DO_SET_MODE:
                    self.mode = int(msg.param2)
                    if self.mode == COPTER_MODES["RTL"]:
                        self.target = (self.home[0], self.home[1], max(self.alt, 15))
                    self._ack(c)
                elif c == m.MAV_CMD_COMPONENT_ARM_DISARM:
                    self.armed = msg.param1 == 1
                    self._ack(c)
                elif c == m.MAV_CMD_NAV_TAKEOFF:
                    if self.armed and self.mode == COPTER_MODES["GUIDED"]:
                        self.target = (self.lat, self.lon, msg.param7)
                        self._ack(c)
                    else:
                        self._ack(c, m.MAV_RESULT_DENIED)
                elif c == m.MAV_CMD_DO_CHANGE_SPEED:
                    self.speed = msg.param2
                    self._ack(c)
                elif c == m.MAV_CMD_DO_SET_ROI_LOCATION:
                    self.roi = (msg.param5, msg.param6)
                    self._ack(c)
                elif c == m.MAV_CMD_REQUEST_MESSAGE and int(msg.param1) == 242:
                    self.conn.mav.home_position_send(int(self.home[0] * 1e7), int(self.home[1] * 1e7), 0,
                                                     0, 0, 0, [1, 0, 0, 0], 0, 0, 0)
                    self._ack(c)
                else:
                    self._ack(c)
            elif t == "SET_POSITION_TARGET_GLOBAL_INT":
                if self.armed and self.mode == COPTER_MODES["GUIDED"] and self.alt > 1:
                    self.target = (msg.lat_int / 1e7, msg.lon_int / 1e7, msg.alt)

    def _physics(self):
        dt = 0.05
        while not self._stop.wait(dt):
            step = dt * self.speed_factor
            if not self.armed or self.target is None:
                continue
            self.battery = max(0.0, self.battery - 0.01 * step)
            tlat, tlon, talt = self.target
            dist = haversine_m(self.lat, self.lon, tlat, tlon)
            if self.alt > 2 and dist > 0.3:
                mv = min(dist, self.speed * step)
                self.lat, self.lon = destination(self.lat, self.lon, bearing_deg(self.lat, self.lon, tlat, tlon), mv)
                dist -= mv
            if self.mode == COPTER_MODES["RTL"] and dist < 1:
                talt = 0
            dz = talt - self.alt
            self.alt += math.copysign(min(abs(dz), 3.0 * step), dz)
            if self.mode == COPTER_MODES["RTL"] and dist < 1 and self.alt <= 0.05:
                self.alt = 0
                self.armed = False
                self.mode = COPTER_MODES["LOITER"]
                self.target = None
