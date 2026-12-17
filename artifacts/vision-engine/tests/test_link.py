"""MAVLink link tests against the fake autopilot (real MAVLink 2 over UDP).

Run:  python -m pytest tests/test_link.py -q
"""

from __future__ import annotations

import socket
import time

import pytest

from agrishield.geo import destination, haversine_m
from agrishield.vehicle_mavlink import MavlinkVehicle, signing_key
from tests.fake_autopilot import FakeAutopilot

HOME = (31.95, 35.93)


def wait_for(pred, timeout=15.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def link():
    """A connected (vehicle, autopilot) pair; both are stopped afterwards."""
    made = []

    def make(**kw):
        port = _free_udp_port()
        v = MavlinkVehicle(f"udpin:127.0.0.1:{port}", **kw.pop("vehicle", {}))
        v.start()
        time.sleep(0.3)
        ap = FakeAutopilot(port, home=HOME, speed_factor=25, **kw)
        ap.start()
        made.append((v, ap))
        assert wait_for(lambda: v.telemetry().connected and v.telemetry().home_lat is not None), "no link"
        return v, ap

    yield make
    for v, ap in made:
        ap.stop()
        v.stop()


def _airborne(v, ap, alt=20):
    assert v.set_mode("GUIDED")
    assert v.arm()
    assert v.takeoff(alt)
    assert wait_for(lambda: v.telemetry().rel_alt_m > alt * 0.9, 20)


def test_extra_telemetry_and_health(link):
    v, ap = link()
    assert wait_for(lambda: v.telemetry().wind_speed_ms is not None and v.telemetry().landed is not None)
    t = v.telemetry()
    assert t.sysid == 1 and t.link_ok
    assert t.battery_temp_c == pytest.approx(41.5)
    assert t.wind_speed_ms == pytest.approx(4.0) and t.wind_dir_deg == pytest.approx(200.0)
    assert t.landed is True
    h = v.link_health()
    assert h["target_sysid"] == 1 and h["link_ok"] and h["packets_received"] > 0
    assert h["signing"] == "off"


def test_gcs_heartbeat_reaches_autopilot(link):
    v, ap = link()
    got = []
    orig = ap.conn.recv_match

    # The fake ignores heartbeats, so look at what arrives on its socket directly.
    def spy(*a, **k):
        msg = orig(*a, **k)
        if msg is not None and msg.get_type() == "HEARTBEAT":
            got.append(msg)
        return msg

    ap.conn.recv_match = spy
    assert wait_for(lambda: len(got) >= 2, 5)
    assert got[0].type == 6 and got[0].get_srcSystem() == 255  # MAV_TYPE_GCS


def test_rtl_land_hold_disarm(link):
    v, ap = link()
    _airborne(v, ap)
    assert v.hold() and v.telemetry().mode == "BRAKE"
    assert v.telemetry().mode_source == "agrishield" and not v.telemetry().rc_override
    assert not v.disarm(), "normal disarm must be refused in the air"
    assert v.land()
    assert wait_for(lambda: not ap.armed, 30)
    assert wait_for(lambda: not v.telemetry().armed, 5)

    _airborne(v, ap)
    tlat, tlon = destination(*HOME, 90, 80)
    assert v.goto(tlat, tlon, 20)
    assert wait_for(lambda: haversine_m(ap.lat, ap.lon, tlat, tlon) < 3, 30)
    assert v.rtl()
    assert wait_for(lambda: not ap.armed, 40)
    assert haversine_m(ap.lat, ap.lon, *HOME) < 2


def test_abort_holds_then_returns_home(link):
    v, ap = link()
    _airborne(v, ap)
    assert v.abort("test")
    assert v.telemetry().mode == "RTL"
    assert wait_for(lambda: not ap.armed, 40)


def test_force_disarm(link):
    v, ap = link()
    _airborne(v, ap)
    assert v.disarm(force=True)
    assert not ap.armed


def test_pilot_takeover_is_detected(link):
    v, ap = link()
    _airborne(v, ap)
    assert v.telemetry().mode == "GUIDED" and v.telemetry().mode_source == "agrishield"
    ap.pilot_set_mode("LOITER")
    assert wait_for(lambda: v.telemetry().mode == "LOITER", 5)
    t = v.telemetry()
    assert t.mode_source == "external" and t.rc_override
    # Our own LOITER request is not an override.
    assert v.set_mode("GUIDED") and v.set_mode("LOITER")
    assert not v.telemetry().rc_override


def test_mission_upload_and_start(link):
    v, ap = link()
    pts = [(*destination(*HOME, 0, 60), 25.0), (*destination(*HOME, 90, 60), 30.0)]
    assert v.upload_mission(pts, takeoff_alt_m=20)
    from pymavlink import mavutil
    m = mavutil.mavlink
    cmds = [it.command for it in ap.mission]
    assert cmds == [m.MAV_CMD_NAV_WAYPOINT, m.MAV_CMD_NAV_TAKEOFF, m.MAV_CMD_NAV_WAYPOINT,
                    m.MAV_CMD_NAV_WAYPOINT, m.MAV_CMD_NAV_RETURN_TO_LAUNCH]
    assert ap.mission[1].z == pytest.approx(20)
    assert ap.mission[2].x == int(pts[0][0] * 1e7) and ap.mission[3].z == pytest.approx(30)
    assert v.arm()
    assert v.start_mission()
    assert v.telemetry().mode == "AUTO"
    assert m.MAV_CMD_MISSION_START in ap.commands


def test_link_loss_and_recovery(link):
    v, ap = link()
    ap.silent = True
    assert wait_for(lambda: not v.telemetry().connected, 6)
    assert not v.telemetry().link_ok
    ap.silent = False
    assert wait_for(lambda: v.telemetry().connected, 6)


def test_locks_onto_one_vehicle(link):
    v, ap1 = link()
    # A second drone (system 2) talking on the same port must not be merged in.
    ap2 = FakeAutopilot(int(v.connection.rsplit(":", 1)[1]),
                        home=(HOME[0] + 0.01, HOME[1]), sysid=2)
    ap2.start()
    try:
        assert wait_for(lambda: 2 in v.link_health()["other_systems"], 5)
        time.sleep(0.6)
        t = v.telemetry()
        assert t.sysid == 1
        assert t.lat == pytest.approx(HOME[0], abs=1e-4)
    finally:
        ap2.stop()


def test_target_sysid_selects_vehicle(link):
    v, ap = link(sysid=7, vehicle={"target_sysid": 7})
    assert v.telemetry().sysid == 7


def test_signing_required_accepts_signed_drone(link):
    key = "farm signing passphrase"
    v, ap = link(signing_key=signing_key(key), vehicle={"signing_secret": key, "require_signing": True})
    assert v.link_health()["signing"] == "required"
    assert v.set_mode("GUIDED")  # signed commands are accepted and acked


def test_signing_required_rejects_unsigned_drone():
    port = _free_udp_port()
    v = MavlinkVehicle(f"udpin:127.0.0.1:{port}", signing_secret="x" * 10, require_signing=True)
    v.start()
    time.sleep(0.3)
    ap = FakeAutopilot(port, home=HOME)
    ap.start()
    try:
        time.sleep(2.0)
        assert not v.telemetry().connected
    finally:
        ap.stop()
        v.stop()


def test_signing_key_formats():
    hex_key = "00" * 31 + "ff"
    assert signing_key(hex_key) == bytes(31) + b"\xff"
    assert len(signing_key("passphrase")) == 32


def test_arm_retries_while_autopilot_is_still_getting_ready(link, monkeypatch):
    # First ArduPilot SITL run: arming right after the first GPS fix was refused
    # with "PreArm: Need Position Estimate" (EKF not converged) and the mission failed.
    import agrishield.vehicle_mavlink as vm

    monkeypatch.setattr(vm, "ARM_RETRY_EVERY_S", 0.2)
    v, ap = link()
    ap.arm_refusals = 2
    assert v.arm(retry_s=5.0)
    assert v.telemetry().armed and ap.arm_refusals == 0


def test_arm_gives_up_on_a_persistent_prearm_failure(link, monkeypatch):
    import agrishield.vehicle_mavlink as vm

    monkeypatch.setattr(vm, "ARM_RETRY_EVERY_S", 0.2)
    v, ap = link()
    ap.arm_refusals = 1000
    t0 = time.monotonic()
    assert not v.arm(retry_s=1.0)
    assert time.monotonic() - t0 < 5.0 and not v.telemetry().armed
    assert wait_for(lambda: "Need Position Estimate" in v.telemetry().last_message)


def test_packet_loss_counts_real_gaps_not_merged_streams():
    # SITL through MAVProxy: pymavlink's mav_loss reported 99 % loss on a clean link.
    v = MavlinkVehicle("udpin:127.0.0.1:1")
    for seq in range(0, 50):            # clean
        v._count_seq(1, 1, seq)
    for seq in (50, 51, 55, 56):        # 3 packets really lost (52-54)
        v._count_seq(1, 1, seq)
    for seq in (200, 57, 180, 58):      # merged / reordered stream: big jumps are not losses
        v._count_seq(1, 1, seq)
    h = v.link_health()
    assert h["packets_received"] == 58 and h["packets_lost"] == 3 and h["loss_pct"] < 6
