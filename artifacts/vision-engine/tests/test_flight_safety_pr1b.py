"""Safety review items 2-5 (PR 1b). Each test reproduces a failure found on
main (fdb7da6) with the reproduction scripts in the change plan:

  2. one safety layer: a search waypoint landed exactly on a person (0.00 m)
     with a 60 m buffer; fleet vehicles were not GuardedVehicle; no path or
     exclusion-zone check.
  3. telemetry validity: preflight accepted battery None / NaN / 150; frozen
     streams looked live while the heartbeat continued; onboard failsafe
     parameters were never checked.
  4. command confirmation: the fleet marked a drone "returning" / "pilot"
     when RTL / HOLD was refused (still GUIDED and armed); the standalone
     mission gave up supervising after one refused RTL.
  5. camera geolocation: a PTZ camera (unknown heading) returned its own
     position with distance 0, and an above-horizon point returned max range,
     and both could become autonomous targets.
"""

from __future__ import annotations

import math
import time

import pytest

from agrishield import failsafe
from agrishield.autonomy.behavior_texas import Sighting
from agrishield.autonomy.config import AutonomyConfig
from agrishield.autonomy.pursuit import Observation, Pursuit
from agrishield.autonomy.sim import farm
from agrishield.config import CameraConfig, DroneConfig, SafetyConfig
from agrishield.fleet.config import FleetConfig
from agrishield.fleet.geometry import LocalFrame, dist
from agrishield.fleet.sim import FleetSim
from agrishield.geo import destination, haversine_m, project_to_ground
from agrishield.mission import MissionRunner, MissionTarget
from agrishield.vehicle import Telemetry
from agrishield.vehicle_guard import GuardedVehicle
from agrishield.vehicle_sim import SimVehicle

HOME = (31.46, -100.44)
F = LocalFrame(*HOME)


def ll(x, y):
    return F.to_latlon(x, y)


def square(cx, cy, h):
    return [list(ll(cx - h, cy - h)), list(ll(cx + h, cy - h)), list(ll(cx + h, cy + h)), list(ll(cx - h, cy + h))]


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def make_pursuit(**kw):
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    return Pursuit(AutonomyConfig(enabled=True, protected_zones=crops, **kw), home=HOME, boundary=boundary,
                   max_alt_m=120, fence_violation=lambda a, b, c: failsafe.target_violation(a, b, c, HOME, safety),
                   now=0.0)


# ═══ Item 2: one safety layer ═══════════════════════════════════════════════

def test_search_never_flies_onto_a_person():
    """Repro: the first search point was 0.00 m from a person (60 m buffer)."""
    p = make_pursuit()
    hog, person = (-150.0, 150.0), (-150.0, 175.0)        # person exactly on the first orbit point
    for t in range(6):
        p.observe_scene([Sighting("wild boar", *ll(*hog), float(t), 0.9),
                         Sighting("person", *ll(*person), float(t), 0.9)], float(t))
    p.step(5.0, ll(-150, -150))
    for dt in range(0, 40, 2):                             # walk through the whole search orbit
        c = p.step(5.0 + p.cfg.lost_after_s + 1 + dt, ll(-150, 100))
        assert c.phase == "search"
        if c.goto is not None:
            assert dist(F.to_xy(c.goto[0], c.goto[1]), person) > p.cfg.texas.human_buffer_m


def test_search_holds_when_no_search_point_is_safe():
    p = make_pursuit()
    hog = (-150.0, 150.0)
    people = [(hog[0] + 25 * math.sin(math.radians(a)), hog[1] + 25 * math.cos(math.radians(a))) for a in (0, 90, 180, 270)]
    for t in range(6):
        p.observe_scene([Sighting("wild boar", *ll(*hog), float(t), 0.9)]
                        + [Sighting("person", *ll(*q), float(t), 0.9) for q in people], float(t))
    p.step(5.0, ll(-150, -150))
    c = p.step(5.0 + p.cfg.lost_after_s + 1, ll(-150, 100))
    assert c.phase == "search" and c.goto is None and "no safe" in c.note.lower()


def _guarded(**safety):
    v = SimVehicle(*HOME)
    v._t.armed, v._t.mode, v._t.rel_alt_m = True, "GUIDED", 30.0   # airborne: the sim only takes goto in GUIDED
    return GuardedVehicle(v, SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], max_distance_m=1500, **safety)), v


def test_guard_refuses_targets_and_paths_through_exclusion_zones():
    zone = square(200, 0, 40)                               # e.g. the neighbour's house
    g, v = _guarded(exclusion_zones=[zone])
    assert not g.goto(*ll(200, 0), 30)                     # inside
    assert not g.goto(*ll(400, 0), 30)                     # the straight leg crosses it
    assert g.goto(*ll(0, 300), 30)                         # clear
    assert not g.upload_mission([(*ll(-100, 0), 30), (*ll(400, 0), 30)])   # second leg crosses the zone


def test_guard_respects_dynamic_people_buffers_from_the_brain():
    g, v = _guarded()
    g.envelope.set_buffers([(ll(100, 0), 60.0, "person")], now=0.0)
    assert not g.goto(*ll(120, 0), 30)                     # 20 m from a person
    assert not g.goto(*ll(250, 0), 30)                     # path passes over the person
    assert g.goto(*ll(0, 200), 30)


def test_guard_lets_a_drone_leave_a_buffer_it_is_already_in():
    g, v = _guarded()
    v._t.lat, v._t.lon = ll(100, 10)
    g.envelope.set_buffers([(ll(100, 0), 60.0, "person")], now=0.0)
    assert g.goto(*ll(100, 200), 30)                       # moving away is allowed
    assert not g.goto(*ll(100, -30), 30)                   # moving deeper in is not


def test_fleet_vehicles_go_through_the_same_guard():
    from agrishield.fleet.runtime import build_vehicles

    cfg = FleetConfig(boundary=square(0, 0, 300), max_drones=1)
    vs = build_vehicles(cfg, simulation=True)
    assert vs and all(isinstance(v, GuardedVehicle) for v in vs.values())
    v = next(iter(vs.values()))
    assert not v.goto(*ll(3000, 0), 30)                    # far outside the farm: refused by the guard


# ═══ Item 3: telemetry validity ═════════════════════════════════════════════

def _runner(v, **safety):
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0, **safety)
    return MissionRunner(GuardedVehicle(v, s), DroneConfig(takeoff_alt_m=20), s)


@pytest.mark.parametrize("battery", [None, float("nan"), float("inf"), -5.0, 150.0])
def test_preflight_rejects_invalid_battery(battery):
    v = SimVehicle(*HOME)
    v._t.battery_pct = battery
    ok, why = _runner(v)._preflight(MissionTarget(*ll(100, 100), "hog", "cam"))
    assert not ok and why


def test_preflight_rejects_a_stale_battery_reading():
    v = SimVehicle(*HOME)
    v.freeze_stream("battery", age_s=30.0)
    ok, why = _runner(v)._preflight(MissionTarget(*ll(100, 100), "hog", "cam"))
    assert not ok and "battery" in why.lower()


def test_preflight_rejects_stale_position_and_gps():
    for stream in ("position", "gps"):
        v = SimVehicle(*HOME)
        v.freeze_stream(stream, age_s=30.0)
        ok, why = _runner(v)._preflight(MissionTarget(*ll(100, 100), "hog", "cam"))
        assert not ok, stream


def _airborne_t(**kw) -> Telemetry:
    t = Telemetry(connected=True, lat=ll(100, 0)[0], lon=ll(100, 0)[1], rel_alt_m=30, battery_pct=80, gps_fix=3,
                  gps_sats=12, armed=True, mode="GUIDED", home_lat=HOME[0], home_lon=HOME[1],
                  heartbeat_age_s=0.2, position_age_s=0.2, battery_age_s=0.5, gps_age_s=0.3)
    for k, val in kw.items():
        setattr(t, k, val)
    return t


def test_failsafe_returns_home_when_the_battery_stream_stops_but_heartbeat_continues():
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1])
    assert failsafe.check(_airborne_t(), HOME, s, 10.0, 0.05) is None
    d = failsafe.check(_airborne_t(battery_age_s=60.0), HOME, s, 10.0, 0.05)
    assert d is not None and d.action == "rtl" and d.kind == "telemetry_stale"
    d = failsafe.check(_airborne_t(battery_pct=None), HOME, s, 10.0, 0.05)
    assert d is not None and d.action == "rtl" and d.kind == "telemetry_invalid"
    d = failsafe.check(_airborne_t(position_age_s=60.0), HOME, s, 10.0, 0.05)
    assert d is not None and d.action == "rtl"


class _Msg:
    def __init__(self, mtype, **fields):
        self._t = mtype
        self.__dict__.update(fields)

    def get_type(self):
        return self._t

    def get_srcSystem(self):
        return 1

    def get_srcComponent(self):
        return 1

    def get_seq(self):
        return 0


def test_mavlink_tracks_stream_ages_and_clears_unknown_battery():
    from agrishield.vehicle_mavlink import MavlinkVehicle

    v = MavlinkVehicle("udpin:127.0.0.1:1", target_sysid=1)
    now = time.monotonic()
    v._handle(_Msg("SYS_STATUS", onboard_control_sensors_present=0, onboard_control_sensors_health=0,
                   battery_remaining=70, voltage_battery=15800), now - 20)
    v._handle(_Msg("GLOBAL_POSITION_INT", lat=int(HOME[0] * 1e7), lon=int(HOME[1] * 1e7), relative_alt=0,
                   hdg=65535), now)
    t = v.telemetry()
    assert t.battery_pct == 70 and t.battery_age_s is not None and t.battery_age_s >= 19
    assert t.position_age_s is not None and t.position_age_s < 2
    v._handle(_Msg("SYS_STATUS", onboard_control_sensors_present=0, onboard_control_sensors_health=0,
                   battery_remaining=-1, voltage_battery=15800), now)
    assert v.telemetry().battery_pct is None                  # "unknown" no longer keeps the old 70 %


def test_onboard_failsafe_parameters_are_verified():
    from agrishield.failsafe_params import REQUIRED, problems

    good = {"FS_GCS_ENABLE": 1, "FS_THR_ENABLE": 1, "BATT_FS_LOW_ACT": 2, "BATT_FS_CRT_ACT": 1,
            "BATT_LOW_VOLT": 21.0, "BATT_CRT_VOLT": 20.4, "FENCE_ENABLE": 1, "FENCE_ACTION": 1}
    assert set(REQUIRED) <= set(good) and problems(good) == []
    assert any("FS_GCS_ENABLE" in p for p in problems({**good, "FS_GCS_ENABLE": 0}))
    assert any("BATT_FS_LOW_ACT" in p for p in problems({**good, "BATT_FS_LOW_ACT": 0}))
    assert any("FENCE_ENABLE" in p for p in problems({**good, "FENCE_ENABLE": 0}))
    assert any("could not be read" in p for p in problems({k: v for k, v in good.items() if k != "FENCE_ACTION"}))


def test_onboard_parameters_are_read_over_mavlink_and_block_production_launch(monkeypatch, tmp_path):
    import socket

    from agrishield.mock_autopilot import FakeAutopilot
    from agrishield.vehicle_mavlink import MavlinkVehicle

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    v = MavlinkVehicle(f"udpin:127.0.0.1:{port}")
    v.start()
    time.sleep(0.3)
    ap = FakeAutopilot(port, home=HOME, speed_factor=25)
    ap.start()
    try:
        assert wait_for(lambda: v.telemetry().connected and v.telemetry().home_lat is not None)
        values = v.read_params(["FS_GCS_ENABLE", "BATT_FS_LOW_ACT"], timeout_s=5)
        assert values["FS_GCS_ENABLE"] == ap.params["FS_GCS_ENABLE"]
        monkeypatch.setenv("AGRISHIELD_ENV", "production")
        # PR 2 item 8: production also needs a measured airframe/battery profile.
        monkeypatch.setenv("AGRISHIELD_PROFILE_DIR", str(tmp_path))
        (tmp_path / "bench-measured.yaml").write_text(
            "name: bench-measured\nversion: 1\nmeasured: true\nmeasured_on: '2026-12-18'\n"
            "source_log: test.bin\nbattery: {cells: 4, capacity_mah: 3300}\n")
        s = SafetyConfig(cooldown_s=0)
        r = MissionRunner(GuardedVehicle(v, s), DroneConfig(takeoff_alt_m=20, profile="bench-measured"), s)
        tgt = MissionTarget(*destination(*HOME, 45, 100), "hog", "cam")
        ok, why = r._preflight(tgt)
        assert ok, why
        ap.params["BATT_FS_LOW_ACT"] = 0                      # battery failsafe switched off on the drone
        r._params_checked_at = None
        ok, why = r._preflight(tgt)
        assert not ok and "BATT_FS_LOW_ACT" in why
    finally:
        ap.stop()
        v.stop()


# ═══ Item 4: command confirmation ═══════════════════════════════════════════

def _fleet_on_duty():
    cfg = FleetConfig(boundary=square(0, 0, 300), max_drones=1, target_response_s=100)
    sim = FleetSim(cfg, 1)
    assert sim.run(600, until=lambda s: s.states()["D1"] == "on_duty")
    return sim, sim.vehicles["D1"]


def _refuse_recovery(v):
    orig = v.set_mode
    v.set_mode = lambda mode: False if mode in ("RTL", "LAND", "BRAKE") else orig(mode)
    for name in ("rtl", "land", "hold"):
        if hasattr(v, name):
            setattr(v, name, lambda: False)


@pytest.mark.parametrize("cmd", ["rtl", "land", "hold"])
def test_fleet_never_reports_recovery_when_the_autopilot_refuses(cmd):
    sim, v = _fleet_on_duty()
    _refuse_recovery(v)
    ok, msg = sim.coord.command_drone("D1", cmd)
    assert not ok
    sim.run(30)
    assert v.mode == "GUIDED" and v.armed
    assert sim.states()["D1"] == "recovering"              # not "returning" / "pilot"
    kinds = [e["kind"] for e in sim.coord.events]
    assert "command_failed" in kinds


def test_fleet_battery_rtl_refused_escalates_and_keeps_supervising():
    sim, v = _fleet_on_duty()
    _refuse_recovery(v)
    sim.coord._rtl(sim.coord.slots["D1"], "test battery")
    sim.run(120)
    assert sim.states()["D1"] == "recovering"
    tried = [e.get("mode") for e in sim.coord.events if e["kind"] == "command_failed"]
    assert "RTL" in tried and "LAND" in tried                # escalation ladder ran


def test_fleet_ack_without_mode_change_times_out():
    sim, v = _fleet_on_duty()
    v.set_mode = lambda mode: True                           # accepted, but nothing happens
    v.rtl = lambda: True
    sim.coord.command_drone("D1", "rtl")
    sim.run(30)
    assert sim.states()["D1"] == "recovering"
    assert any(e["kind"] == "command_failed" and e.get("outcome") == "timed_out" for e in sim.coord.events)


def test_fleet_confirmed_rtl_is_returning():
    sim, v = _fleet_on_duty()
    ok, _ = sim.coord.command_drone("D1", "rtl")
    assert ok
    sim.run(5)
    assert sim.states()["D1"] == "returning" and v.mode == "RTL"


def test_command_outcome_states():
    from agrishield.vehicle import CommandOutcome

    v = SimVehicle(*HOME)
    out = CommandOutcome.request_mode(v, "BRAKE", timeout_s=1.0)
    assert out.state == "confirmed"
    v.set_mode = lambda mode: False
    assert CommandOutcome.request_mode(v, "RTL", timeout_s=0.2).state == "rejected"
    v.set_mode = lambda mode: True
    assert CommandOutcome.request_mode(v, "RTL", timeout_s=0.2).state == "timed_out"


def test_standalone_mission_keeps_supervising_when_rtl_is_refused():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    try:
        s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0)
        r = MissionRunner(GuardedVehicle(v, s), DroneConfig(takeoff_alt_m=20, loiter_s=2, cruise_speed_ms=10),
                          s, time_scale=25)
        ok, why, m = r.request(MissionTarget(*ll(150, 150), "hog", "cam"))
        assert ok, why
        assert wait_for(lambda: m.state in ("on_station", "loiter", "verifying") or v.telemetry().rel_alt_m > 15, 30)
        orig = v.set_mode
        v.set_mode = lambda mode: False if mode in ("RTL", "SMART_RTL") else orig(mode)
        r.recall()
        assert wait_for(lambda: v.telemetry().mode == "LAND", 30)     # escalated to LAND instead of giving up
        assert m.state != "failed" or "LAND" in (m.reason or "")
    finally:
        r.stop() if hasattr(r, "stop") else None
        v.stop()


# ═══ Item 5: camera geolocation ═════════════════════════════════════════════

def _fixed_cam(**kw):
    return dict(cam_lat=HOME[0], cam_lon=HOME[1], height_m=4, tilt_deg=10, hfov_deg=90, vfov_deg=50,
                max_range_m=300, **kw)


def test_unknown_heading_is_not_a_location():
    from agrishield.geo import LocationEstimate

    est = project_to_ground(**_fixed_cam(heading_deg=None), u=0.9, v=0.9)
    assert isinstance(est, LocationEstimate)
    assert not est.valid and "orientation" in est.reason
    assert est.distance_m != 0.0 or not est.valid


def test_point_at_or_above_the_horizon_is_not_a_location():
    # tilt 10 deg, vfov 50 deg: the horizon is at v ~= 0.31; v = 0.25 is above it.
    est = project_to_ground(**_fixed_cam(heading_deg=0), u=0.5, v=0.25)
    assert not est.valid and "horizon" in est.reason


def test_good_projection_carries_uncertainty():
    est = project_to_ground(**_fixed_cam(heading_deg=0), u=0.5, v=0.95)
    assert est.valid and 0 < est.distance_m < 300 and est.uncertainty_m > 0
    lat, lon, d = est                                       # still unpacks like the old tuple
    assert haversine_m(HOME[0], HOME[1], lat, lon) == pytest.approx(d, rel=0.01)


def _pipeline(tmp_path, cam: CameraConfig, monkeypatch=None):
    from agrishield.app import AgriShield
    from agrishield.config import AppConfig

    cfg = AppConfig(cameras=[cam], drone=DroneConfig(type="sim", takeoff_alt_m=15),
                    safety=SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0))
    cfg.storage.data_dir = str(tmp_path)
    from agrishield.app import CameraPipeline

    shield = AgriShield(cfg, vehicle=SimVehicle(*HOME), time_scale=20)
    # Disabled cameras get no running pipeline; build one directly (never started).
    return shield, CameraPipeline(shield, cam, lambda: None)


class _Det:
    def __init__(self, u=0.5, v=0.95):
        self.center = (u, v - 0.05)
        self.bottom_center = (u, v)


def test_ptz_camera_gives_detection_only(tmp_path):
    # A pan/tilt camera that moves on its own (Tapo bench): orientation not known.
    cam = CameraConfig(name="ptz", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1], mount="fixed",
                       heading_deg=90, fixed_orientation=False)
    shield, p = _pipeline(tmp_path, cam)
    assert p.locate(_Det()) is None
    est = p.locate_estimate(_Det())
    assert est is not None and not est.valid


def test_uncalibrated_fixed_camera_is_detection_only_in_production(tmp_path, monkeypatch):
    cam = CameraConfig(name="fixed", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1], mount="fixed",
                       heading_deg=90, height_m=5, tilt_deg=10)
    shield, p = _pipeline(tmp_path, cam)
    assert p.locate(_Det()) is not None                     # development: allowed
    monkeypatch.setenv("AGRISHIELD_ENV", "production")
    assert p.locate(_Det()) is None
    assert "calibrat" in p.locate_estimate(_Det()).reason
    cam.calibrated_at = "2026-12-17"
    assert p.locate(_Det()) is not None


def test_drone_camera_with_stale_position_gives_no_location(tmp_path):
    cam = CameraConfig(name="air", source="none.mp4", enabled=False, mount="drone", tilt_deg=45)
    shield, p = _pipeline(tmp_path, cam)
    v = shield.vehicle.inner
    v._t.armed, v._t.rel_alt_m = True, 40.0
    assert p.locate(_Det(0.5, 0.5)) is not None
    v.freeze_stream("position", age_s=30.0)
    assert p.locate(_Det(0.5, 0.5)) is None
