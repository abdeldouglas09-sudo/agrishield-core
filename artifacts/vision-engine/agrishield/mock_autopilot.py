"""A mock ArduCopter that speaks real MAVLink over UDP, for testing without
hardware (and when ArduPilot SITL is not installed, e.g. on Windows).

It accepts mode / arm / disarm / takeoff / goto / RTL / LAND / BRAKE, takes
mission uploads, reports heartbeat, GPS, battery (with temperature), wind and
landed state, and flies a point mass. AgriShield talks to it exactly as to
the real F450 / H743, so the MAVLink code path is the one that will fly.

Run it next to the engine:

    python -m agrishield.mock_autopilot                 # GCS listens on udpin:0.0.0.0:14550
    python -m agrishield.mock_autopilot --lat 30.267 --lon -97.743 --port 14550

and in config.yaml (simulation mode):  drone.sim_connection: "udpin:0.0.0.0:14550"

The real telemetry radio (LR900-F, 57600 baud serial) is a byte pipe: the
same MAVLink messages, so baud rate only matters on the real COM port.

Test hooks: `pilot_set_mode()` flips the "RC mode switch", `silent = True`
stops all transmissions (link loss), `signing_key` signs everything it sends.
"""

from __future__ import annotations

import math
import socket
import sys
import threading
import time

from pymavlink import mavutil

from agrishield.geo import bearing_deg, destination, haversine_m
from agrishield.vehicle_mavlink import COPTER_MODES

m = mavutil.mavlink
MODE_NAMES = {v: k for k, v in COPTER_MODES.items()}


class FakeAutopilot:
    def __init__(self, port: int, home=(31.95, 35.93), speed_factor: float = 20.0, battery: float = 90.0,
                 sysid: int = 1, signing_key: bytes | None = None, drain_pct_s: float = 0.01,
                 charge_pct_s: float = 0.0, host: str = "127.0.0.1"):
        # Send to the GCS, which listens with udpin on `port`.
        self.conn = mavutil.mavlink_connection(f"udpout:{host}:{port}", source_system=sysid, source_component=1)
        if sys.platform == "win32":
            # On Windows pymavlink binds a udpout socket to 0.0.0.0:<destination port>,
            # i.e. the same port the GCS listens on, so on loopback the GCS's replies
            # go back to itself. Give the fake autopilot its own ephemeral port.
            self.conn.port.close()
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sock.setblocking(False)
            self.conn.port = sock
            self.conn.fd = sock.fileno()
        if signing_key is not None:
            self.conn.setup_signing(signing_key, sign_outgoing=True)
        self.sysid = sysid
        self.silent = False
        # Like ArduPilot right after boot (seen in SITL): refuse this many arm
        # requests with "PreArm: Need Position Estimate" before accepting.
        self.arm_refusals = 0
        self.mission: list = []          # MISSION_ITEM_INT messages received, by seq
        self._mission_expected = 0
        self.battery_temp_c = 41.5
        self.wind = (4.0, 200.0)         # speed m/s, from-direction deg
        self.lat, self.lon = home
        self.home = home
        self.alt = 0.0
        self.armed = False
        self.mode = COPTER_MODES["LOITER"]
        self.target: tuple[float, float, float] | None = None
        self.speed = 5.0
        self.speed_factor = speed_factor
        self.battery = battery
        self.drain_pct_s = drain_pct_s       # in flight, per simulated second
        self.charge_pct_s = charge_pct_s     # on the ground ("battery swap"), 0 = never
        self.commands: list[int] = []
        self.roi = None
        # Onboard failsafe parameters, answered to PARAM_REQUEST_READ
        # (failsafe_params.py). Defaults = a correctly configured 6S copter.
        self.params: dict[str, float] = {"FS_GCS_ENABLE": 1, "FS_THR_ENABLE": 1, "BATT_FS_LOW_ACT": 2,
                                         "BATT_FS_CRT_ACT": 1, "BATT_LOW_VOLT": 21.0, "BATT_CRT_VOLT": 20.4,
                                         "FENCE_ENABLE": 1, "FENCE_ACTION": 1}
        self._stop = threading.Event()

    def start(self):
        for fn in (self._sender, self._receiver, self._physics):
            threading.Thread(target=fn, daemon=True).start()

    def stop(self):
        self._stop.set()
        try:
            self.conn.close()
        except Exception:
            pass

    # MAVLink out
    def pilot_set_mode(self, name: str):
        """Simulate the pilot moving the RC flight-mode switch."""
        self.mode = COPTER_MODES[name]
        if name in ("LOITER", "BRAKE", "ALT_HOLD", "STABILIZE", "POSHOLD"):
            self.target = None

    def _sender(self):
        while not self._stop.wait(0.2):
            if self.silent:
                continue
            try:
                self._send_state()
            except OSError:
                if self._stop.is_set():
                    return

    def _send_state(self):
        base = m.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED | (m.MAV_MODE_FLAG_SAFETY_ARMED if self.armed else 0)
        self.conn.mav.heartbeat_send(m.MAV_TYPE_QUADROTOR, m.MAV_AUTOPILOT_ARDUPILOTMEGA, base, self.mode,
                                     m.MAV_STATE_ACTIVE)
        self.conn.mav.global_position_int_send(0, int(self.lat * 1e7), int(self.lon * 1e7),
                                               int(self.alt * 1000), int(self.alt * 1000), 0, 0, 0, 0)
        self.conn.mav.sys_status_send(0, 0, 0, 500, 15800, -1, int(self.battery), 0, 0, 0, 0, 0, 0)
        self.conn.mav.gps_raw_int_send(0, 3, int(self.lat * 1e7), int(self.lon * 1e7), 0, 65535, 65535, 0, 0, 12)
        self.conn.mav.battery_status_send(0, 1, 3, int(self.battery_temp_c * 100), [15800] + [65535] * 9, -1,
                                          -1, -1, int(self.battery))
        self.conn.mav.wind_send(self.wind[1], self.wind[0], 0)
        landed = m.MAV_LANDED_STATE_IN_AIR if self.alt > 0.5 else m.MAV_LANDED_STATE_ON_GROUND
        self.conn.mav.extended_sys_state_send(0, landed)

    def _ack(self, cmd, result=m.MAV_RESULT_ACCEPTED):
        self.conn.mav.command_ack_send(cmd, result)

    # MAVLink in
    def _receiver(self):
        while not self._stop.is_set():
            try:
                msg = self.conn.recv_match(blocking=True, timeout=0.5)
            except OSError:
                if self._stop.is_set():
                    return      # socket closed by stop()
                time.sleep(0.1)
                continue
            if msg is None or self.silent:
                continue
            if msg.get_srcSystem() == self.sysid:
                continue
            if getattr(msg, "target_system", self.sysid) not in (0, self.sysid):
                continue  # addressed to another drone
            t = msg.get_type()
            if t == "COMMAND_LONG":
                c = msg.command
                self.commands.append(c)
                if c == m.MAV_CMD_DO_SET_MODE:
                    self.mode = int(msg.param2)
                    if self.mode == COPTER_MODES["RTL"]:
                        self.target = (self.home[0], self.home[1], max(self.alt, 15))
                    elif self.mode == COPTER_MODES["LAND"]:
                        self.target = (self.lat, self.lon, 0.0)
                    elif self.mode in (COPTER_MODES["BRAKE"], COPTER_MODES["LOITER"]):
                        self.target = None
                    self._ack(c)
                elif c == m.MAV_CMD_COMPONENT_ARM_DISARM:
                    if msg.param1 == 1 and self.arm_refusals > 0:
                        self.arm_refusals -= 1
                        self.conn.mav.statustext_send(m.MAV_SEVERITY_CRITICAL, b"PreArm: Need Position Estimate")
                        self._ack(c, m.MAV_RESULT_FAILED)
                    elif msg.param1 == 1:
                        self.armed = True
                        self._ack(c)
                    elif self.alt > 0.5 and int(msg.param2) != 21196:
                        self._ack(c, m.MAV_RESULT_DENIED)  # ArduCopter refuses to disarm in the air
                    else:
                        self.armed = False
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
            elif t == "PARAM_REQUEST_READ":
                name = msg.param_id if isinstance(msg.param_id, str) else msg.param_id.decode(errors="ignore")
                name = name.strip("\x00 ")
                if name in self.params:
                    names = list(self.params)
                    self.conn.mav.param_value_send(name.encode("ascii"), float(self.params[name]),
                                                   m.MAV_PARAM_TYPE_REAL32, len(names), names.index(name))
            elif t == "MISSION_COUNT":
                self._mission_expected = msg.count
                self.mission = []
                self.conn.mav.mission_request_int_send(msg.get_srcSystem(), msg.get_srcComponent(), 0)
            elif t == "MISSION_ITEM_INT":
                if msg.seq == len(self.mission):
                    self.mission.append(msg)
                if len(self.mission) < self._mission_expected:
                    self.conn.mav.mission_request_int_send(msg.get_srcSystem(), msg.get_srcComponent(),
                                                           len(self.mission))
                else:
                    self.conn.mav.mission_ack_send(msg.get_srcSystem(), msg.get_srcComponent(),
                                                   m.MAV_MISSION_ACCEPTED)
            elif t == "SET_POSITION_TARGET_GLOBAL_INT":
                if self.armed and self.mode == COPTER_MODES["GUIDED"] and self.alt > 1:
                    self.target = (msg.lat_int / 1e7, msg.lon_int / 1e7, msg.alt)

    def _physics(self):
        dt = 0.05
        while not self._stop.wait(dt):
            step = dt * self.speed_factor
            if not self.armed and self.charge_pct_s > 0:
                self.battery = min(100.0, self.battery + self.charge_pct_s * step)
            if not self.armed or self.target is None:
                continue
            self.battery = max(0.0, self.battery - self.drain_pct_s * step)
            tlat, tlon, talt = self.target
            dist = haversine_m(self.lat, self.lon, tlat, tlon)
            if self.alt > 2 and dist > 0.3:
                mv = min(dist, self.speed * step)
                self.lat, self.lon = destination(self.lat, self.lon, bearing_deg(self.lat, self.lon, tlat, tlon), mv)
                dist -= mv
            if self.mode in (COPTER_MODES["RTL"], COPTER_MODES["LAND"]) and dist < 1:
                talt = 0
            dz = talt - self.alt
            self.alt += math.copysign(min(abs(dz), 3.0 * step), dz)
            if self.mode in (COPTER_MODES["RTL"], COPTER_MODES["LAND"]) and dist < 1 and self.alt <= 0.05:
                # ArduCopter disarms after an RTL / LAND touchdown and stays in that mode.
                self.alt = 0
                self.armed = False
                self.target = None


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=14550, help="UDP port the AgriShield engine listens on (udpin)")
    ap.add_argument("--host", default="127.0.0.1", help="host running the AgriShield engine")
    ap.add_argument("--lat", type=float, default=30.267)
    ap.add_argument("--lon", type=float, default=-97.743)
    ap.add_argument("--sysid", type=int, default=1)
    ap.add_argument("--speed", type=float, default=1.0, help="simulation speed factor (1 = real time)")
    # F450, 4S 3300 mAh: roughly 12-15 min of flight. GUESS until the first logged flights.
    ap.add_argument("--drain", type=float, default=0.12, help="battery %% per second in flight")
    ap.add_argument("--charge", type=float, default=0.5, help="battery %% per second on the ground (swap)")
    a = ap.parse_args()
    fa = FakeAutopilot(a.port, home=(a.lat, a.lon), speed_factor=a.speed, battery=100.0, sysid=a.sysid,
                       drain_pct_s=a.drain, charge_pct_s=a.charge, host=a.host)
    fa.start()
    print(f"mock ArduCopter sysid {a.sysid} at {a.lat:.6f},{a.lon:.6f} -> udp {a.host}:{a.port}  (Ctrl+C stops)")
    try:
        while True:
            time.sleep(5)
            print(f"  mode {MODE_NAMES.get(fa.mode, fa.mode):<8} armed {fa.armed!s:<5} alt {fa.alt:5.1f} m  "
                  f"battery {fa.battery:5.1f}%", flush=True)
    except KeyboardInterrupt:
        fa.stop()


if __name__ == "__main__":
    main()
