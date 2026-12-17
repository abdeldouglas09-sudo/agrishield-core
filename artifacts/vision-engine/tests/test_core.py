"""Unit tests that need no AI model and no hardware.

Run:  python -m pytest tests -q
"""

from __future__ import annotations

import socket
import time
from pathlib import Path

import pytest

from agrishield.config import (
    AppConfig, CameraConfig, ConfigError, DroneConfig, SafetyConfig, TapoConfig, ThreatConfig, WatchClass,
    load_config,
)
from agrishield.detector import Detection
from agrishield.geo import destination, haversine_m, project_to_ground
from agrishield.mission import MissionRunner, MissionTarget
from agrishield.threat import ThreatAnalyzer
from agrishield.vehicle_sim import SimVehicle

HOME = (31.95, 35.93)
ROOT = Path(__file__).resolve().parent.parent


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


# ── Config ────────────────────────────────────────────────────────────────────

def test_example_config_loads(monkeypatch):
    # The example's gate camera is the Tapo bench profile (backend tapo_test),
    # configured from .env only.
    for k in ("CAMERA_BACKEND", "CAMERA_SOURCE", "TAPO_STREAM"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("TAPO_IP", "192.168.1.50")
    monkeypatch.setenv("TAPO_USER", "camuser")
    monkeypatch.setenv("TAPO_PASSWORD", "p@ss/word")
    cfg = load_config(ROOT / "config.example.yaml")
    cam = cfg.cameras[0]
    assert cam.resolved_source() == "rtsp://camuser:p%40ss%2Fword@192.168.1.50:554/stream1"
    assert cfg.watch_map()["wild boar"].dispatch is True
    assert cfg.drone.type == "sim"


def test_unknown_key_rejected(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("cameras:\n  - name: a\n    source: x.mp4\n    lattitude: 3\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="lattitude"):
        load_config(p)


def test_tapo_url():
    assert TapoConfig("10.0.0.2", "u", "p", "stream2").rtsp_url() == "rtsp://u:p@10.0.0.2:554/stream2"


# ── Geometry ──────────────────────────────────────────────────────────────────

def test_project_centre_of_view():
    # Camera 3 m high, looking east, tilted 15° down: the image centre hits
    # the ground 3 / tan(15°) ≈ 11.2 m east of the camera.
    lat, lon, d = project_to_ground(cam_lat=HOME[0], cam_lon=HOME[1], height_m=3, heading_deg=90, tilt_deg=15,
                                    hfov_deg=90, vfov_deg=50, max_range_m=100, u=0.5, v=0.5)
    assert d == pytest.approx(11.2, abs=0.1)
    assert lat == pytest.approx(HOME[0], abs=1e-5) and lon > HOME[1]
    assert haversine_m(HOME[0], HOME[1], lat, lon) == pytest.approx(d, rel=1e-3)


def test_project_horizon_is_capped():
    _, _, d = project_to_ground(cam_lat=0, cam_lon=0, height_m=3, heading_deg=0, tilt_deg=0,
                                hfov_deg=90, vfov_deg=50, max_range_m=80, u=0.5, v=0.3)
    assert d == 80


def test_project_without_heading_returns_camera():
    assert project_to_ground(cam_lat=1, cam_lon=2, height_m=3, heading_deg=None, tilt_deg=10, hfov_deg=90,
                             vfov_deg=50, max_range_m=80, u=0.9, v=0.9) == (1, 2, 0.0)


# ── Threat logic ──────────────────────────────────────────────────────────────

def _det(tid, label="person", conf=0.8, size=0.1, x=0.5, y=0.6):
    return Detection(label, conf, x - size / 2, y - size, x + size / 2, y, tid)


def test_confirmation_and_single_dispatch():
    watch = {"person": WatchClass("person", "شخص", dispatch=True), "dog": WatchClass("dog")}
    a = ThreatAnalyzer(ThreatConfig(confirm_frames=3), watch, min_dispatch_conf=0.5)
    kinds = []
    for i in range(6):
        kinds += [e.kind for e in a.update([_det(1), _det(2, "dog")], now=i * 0.25)]
    assert kinds.count("sighting") == 2      # person + dog, once each
    assert kinds.count("dispatch") == 1      # only the person, only once


def test_low_confidence_never_dispatches():
    watch = {"person": WatchClass("person", dispatch=True)}
    a = ThreatAnalyzer(ThreatConfig(confirm_frames=2), watch, min_dispatch_conf=0.6)
    kinds = [e.kind for i in range(5) for e in a.update([_det(1, conf=0.4)], now=i)]
    assert "dispatch" not in kinds and "sighting" in kinds


def test_approach_required():
    watch = {"wild boar": WatchClass("wild boar", dispatch=True)}
    a = ThreatAnalyzer(ThreatConfig(confirm_frames=2, require_approach=True, approach_growth=1.3), watch, 0.5)
    events = []
    # Standing still: no dispatch.
    for i in range(8):
        events += a.update([_det(5, "wild boar", size=0.1)], now=i * 0.25)
    assert [e.kind for e in events] == ["sighting"]
    # Growing box = coming closer.
    for i in range(8, 20):
        events += a.update([_det(5, "wild boar", size=0.1 + (i - 8) * 0.02)], now=i * 0.25)
    kinds = [e.kind for e in events]
    assert "approaching" in kinds and kinds.count("dispatch") == 1


def test_tracks_expire():
    a = ThreatAnalyzer(ThreatConfig(confirm_frames=1, track_timeout_s=2), {"person": WatchClass("person")}, 0.5)
    a.update([_det(1)], now=0)
    a.update([], now=5)
    assert a.tracks == {}


# ── Missions on the simulated drone ───────────────────────────────────────────

def _runner(vehicle, **safety):
    drone = DroneConfig(takeoff_alt_m=20, cruise_speed_ms=10, loiter_s=5, arrive_radius_m=3)
    s = SafetyConfig(**{"cooldown_s": 0, **safety})
    changes = []
    return MissionRunner(vehicle, drone, s, on_change=lambda m: changes.append(m.state), time_scale=25), changes


def test_sim_mission_full_cycle():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    runner, changes = _runner(v)
    tlat, tlon = destination(*HOME, 45, 150)
    ok, reason, mission = runner.request(MissionTarget(tlat, tlon, "test", "cam"))
    assert ok, reason
    assert wait_for(lambda: not runner.busy, 30)
    assert changes == ["launching", "transit", "on_station", "returning", "completed"]
    t = v.telemetry()
    assert not t.armed and haversine_m(t.lat, t.lon, *HOME) < 2
    v.stop()


def test_geofence_refuses_far_target():
    v = SimVehicle(*HOME)
    v.start()
    runner, _ = _runner(v, max_distance_m=300)
    ok, reason, _ = runner.request(MissionTarget(*destination(*HOME, 0, 1000), "far", "cam"))
    assert not ok and "الحد المسموح" in reason
    v.stop()


def test_low_battery_refuses_launch():
    v = SimVehicle(*HOME)
    v._t.battery_pct = 40
    v.start()
    runner, _ = _runner(v)
    ok, reason, _ = runner.request(MissionTarget(*destination(*HOME, 0, 50), "x", "cam"))
    assert not ok and "البطارية" in reason
    v.stop()


def test_recall_brings_drone_home():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    runner, changes = _runner(v)
    runner.request(MissionTarget(*destination(*HOME, 90, 400), "x", "cam"))
    assert wait_for(lambda: "transit" in changes, 10)
    assert runner.recall()
    assert wait_for(lambda: not runner.busy, 30)
    assert changes[-2:] == ["returning", "cancelled"]
    assert not v.telemetry().armed
    v.stop()


def test_pilot_takeover_stops_mission():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    runner, changes = _runner(v)
    runner.request(MissionTarget(*destination(*HOME, 90, 400), "x", "cam"))
    assert wait_for(lambda: "transit" in changes, 10)
    v.set_mode("LOITER")  # pilot flips the switch
    assert wait_for(lambda: not runner.busy, 10)
    assert changes[-1] == "cancelled"
    assert v.telemetry().mode == "LOITER"  # we did not fight the pilot
    v.stop()


def test_cooldown_blocks_second_auto_dispatch():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    runner, _ = _runner(v, cooldown_s=999)
    target = MissionTarget(*destination(*HOME, 0, 30), "x", "cam")
    assert runner.request(target)[0]
    assert wait_for(lambda: not runner.busy, 30)
    ok, reason, _ = runner.request(target)
    assert not ok and "فترة انتظار" in reason
    assert runner.request(target, manual=True)[0]  # operator can always send it
    runner.recall()
    wait_for(lambda: not runner.busy, 30)
    v.stop()


# ── Real MAVLink protocol against a fake ArduCopter ───────────────────────────

def _free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_mavlink_mission_against_fake_autopilot():
    from agrishield.vehicle_mavlink import MavlinkVehicle
    from tests.fake_autopilot import FakeAutopilot

    port = _free_udp_port()
    v = MavlinkVehicle(f"udpin:127.0.0.1:{port}")
    v.start()
    time.sleep(0.5)
    ap = FakeAutopilot(port, home=HOME, speed_factor=25)
    ap.start()
    try:
        assert wait_for(lambda: v.telemetry().connected and v.telemetry().home_lat is not None, 15)
        t = v.telemetry()
        assert t.mode == "LOITER" and t.gps_fix == 3 and t.battery_pct == 90

        runner, changes = _runner(v)
        tlat, tlon = destination(*HOME, 200, 120)
        ok, reason, _ = runner.request(MissionTarget(tlat, tlon, "boar", "cam"))
        assert ok, reason
        assert wait_for(lambda: not runner.busy, 60)
        assert changes == ["launching", "transit", "on_station", "returning", "completed"]
        from pymavlink import mavutil
        m = mavutil.mavlink
        for cmd in (m.MAV_CMD_DO_SET_MODE, m.MAV_CMD_COMPONENT_ARM_DISARM, m.MAV_CMD_NAV_TAKEOFF,
                    m.MAV_CMD_DO_SET_ROI_LOCATION):
            assert cmd in ap.commands
        assert ap.roi == pytest.approx((tlat, tlon), abs=1e-4)
        assert not ap.armed and haversine_m(ap.lat, ap.lon, *HOME) < 2
    finally:
        ap.stop()
        v.stop()


# ── Whole app with a scripted detector (no AI model needed) ───────────────────

class ScriptedDetector:
    """Three boars walking towards the camera, boxes growing every frame."""

    def __init__(self):
        self.n = 0

    def detect(self, image):
        self.n += 1
        s = min(0.4, 0.05 + self.n * 0.01)
        return [Detection("wild boar", 0.8, 0.2 + i * 0.25, 0.8 - s, 0.2 + i * 0.25 + s, 0.8, 100 + i)
                for i in range(3)]


def test_app_detects_alerts_once_and_dispatches(tmp_path):
    from agrishield.app import AgriShield
    from agrishield.config import DetectorConfig, StorageConfig

    cfg = AppConfig(
        cameras=[CameraConfig("cam", source=str(ROOT / "samples" / "trail-cam.mp4"), lat=HOME[0], lon=HOME[1],
                              heading_deg=90)],
        watch=[WatchClass("wild boar", "خنزير بري", dispatch=True)],
        detector=DetectorConfig(analysis_fps=20),
        drone=DroneConfig(takeoff_alt_m=15, loiter_s=3, cruise_speed_ms=10),
        safety=SafetyConfig(cooldown_s=0),
        storage=StorageConfig(data_dir=str(tmp_path)),
    )
    v = SimVehicle(*HOME, speed_factor=25)
    shield = AgriShield(cfg, vehicle=v, detector_factory=ScriptedDetector, time_scale=25)
    shield.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "dispatch" for e in shield.store.recent()), 20)
        assert wait_for(lambda: any(e.get("state") == "completed" for e in shield.store.recent()), 40)
        kinds = [e["kind"] for e in shield.store.recent()]
        assert kinds.count("sighting") == 1          # 3 boars -> one grouped alert
        assert kinds.count("approaching") == 1
        sighting = next(e for e in shield.store.recent() if e["kind"] == "sighting")
        assert sighting["count"] == 3 and sighting["snapshot"]
        assert shield.store.snapshot_path(sighting["snapshot"]) is not None
        st = shield.status()
        assert st["cameras"][0]["connected"] and st["drone"]["type"] == "sim"
    finally:
        shield.stop()
        v.stop()
