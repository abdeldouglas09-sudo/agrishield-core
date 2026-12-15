"""The fleet inside the running system: config, camera -> fleet handoffs
(herding, verify looks), the REST API and the dashboard status.

Simulated drones run 30x faster than real time; the detector is scripted.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agrishield.config import (
    AppConfig, CameraConfig, ConfigError, DetectorConfig, DroneConfig, StorageConfig, ThreatConfig, validate,
)
from agrishield.detector import Detection
from agrishield.fleet.config import load_fleet_config
from agrishield.fleet.geometry import LocalFrame
from agrishield.vehicle_sim import SimVehicle

ROOT = Path(__file__).resolve().parent.parent
HOME = (31.46, -100.44)
FRAME = LocalFrame(*HOME)
SPEED = 30


def square(h: float) -> list[list[float]]:
    return [list(FRAME.to_latlon(x, y)) for x, y in [(-h, -h), (h, -h), (h, h), (-h, h)]]


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class Scripted:
    def __init__(self, label, conf, delay_frames=0):
        self.label, self.conf, self.n, self.delay = label, conf, 0, delay_frames

    def detect(self, image):
        self.n += 1
        if self.n <= self.delay:
            return []
        return [Detection(self.label, self.conf, 0.47, 0.74, 0.53, 0.8, 7)]   # ~0.6 m tall at ~15 m


def fleet_section(**patrol):
    return {
        "enabled": True,
        "boundary": square(200),
        "home_lat": HOME[0], "home_lon": HOME[1],
        "max_drones": 4,
        "spec": {"patrol_alt_m": 30},
        "patrol": {"mode": "perimeter", "interval_min": 30, "drones_per_patrol": 4, "verify_hold_s": 1,
                   **patrol},
        "drones": [{"id": f"D{i}"} for i in range(1, 5)],
    }


def make_app(tmp_path, label="car", conf=0.9, delay_frames=0, **patrol):
    from agrishield.app import AgriShield

    cfg = AppConfig(
        cameras=[CameraConfig("gate", source=str(ROOT / "samples" / "trail-cam.mp4"), lat=HOME[0], lon=HOME[1],
                              heading_deg=0)],
        detector=DetectorConfig(analysis_fps=10),
        threat=ThreatConfig(confirm_frames=2, verify_retry_s=1),
        drone=DroneConfig(type="sim"),
        storage=StorageConfig(data_dir=str(tmp_path)),
        fleet=fleet_section(**patrol),
    )
    validate(cfg)
    vehicles = {f"D{i}": SimVehicle(*HOME, speed_factor=SPEED) for i in range(1, 5)}
    app = AgriShield(cfg, detector_factory=lambda: Scripted(label, conf, delay_frames), fleet_vehicles=vehicles)
    return app


def fleet_events(app, kind):
    return [e for e in app.store.recent(500) if e["kind"] == "fleet" and e.get("fleet_kind") == kind]


# ── Config ───────────────────────────────────────────────────────────────────

def test_fleet_section_is_optional_and_validated():
    cam = CameraConfig("gate", source="0", lat=HOME[0], lon=HOME[1])
    cfg = AppConfig(cameras=[cam])
    validate(cfg)
    assert cfg.fleet_config() is None
    cfg = AppConfig(cameras=[cam], fleet={**fleet_section(), "enabled": False})
    validate(cfg)
    assert cfg.fleet_config() is None                     # written down but switched off
    with pytest.raises(ConfigError):
        validate(AppConfig(cameras=[cam], fleet={"enabled": True}))          # no boundary
    with pytest.raises(ConfigError):
        validate(AppConfig(cameras=[cam], fleet={**fleet_section(), "drones": [{"id": "A"}, {"id": "A"}]}))
    with pytest.raises(ConfigError):
        validate(AppConfig(cameras=[cam], fleet={**fleet_section(), "drones": [{"id": "A", "type": "mavlink"}]}))
    dcam = CameraConfig("air", source="0", mount="drone", tilt_deg=90)
    with pytest.raises(ConfigError):                       # which drone carries it?
        validate(AppConfig(cameras=[cam, dcam], fleet=fleet_section()))
    dcam.drone = "D9"
    with pytest.raises(ConfigError):
        validate(AppConfig(cameras=[cam, dcam], fleet=fleet_section()))
    dcam.drone = "D2"
    validate(AppConfig(cameras=[cam, dcam], fleet=fleet_section()))
    fc = load_fleet_config(fleet_section())
    assert [d.id for d in fc.drones] == ["D1", "D2", "D3", "D4"]


def test_env_expansion_only_touches_braced_refs(monkeypatch):
    from agrishield.config import _expand_env

    monkeypatch.setenv("TAPO_PASSWORD", "s3cret")
    monkeypatch.setenv("cd", "XX")
    assert _expand_env("${TAPO_PASSWORD}") == "s3cret"
    assert _expand_env("ab$cd%PATH%") == "ab$cd%PATH%"     # passwords with $ and % stay intact
    assert _expand_env("${NOT_SET_ANYWHERE_123}") == ""


# ── Running system ───────────────────────────────────────────────────────────

def test_patrols_run_and_the_api_controls_the_fleet(tmp_path):
    from agrishield.web import create_web_app

    app = make_app(tmp_path)
    client = TestClient(create_web_app(app))
    app.start()
    try:
        assert wait_for(lambda: len(fleet_events(app, "patrol_launch")) == 4, 10)
        assert wait_for(lambda: all(d["state"] in ("on_duty", "returning", "ground")
                                    for d in app.status()["fleet"]["drones"]), 15)
        st = client.get("/api/fleet").json()
        assert st["enabled"] and st["mode"] == "perimeter" and len(st["drones"]) == 4
        assert st["boundary"] and st["home"] and st["events"]
        assert client.get("/api/drone").json()["fleet"]["running"] is True
        # The single-drone command endpoint points at the fleet API instead.
        r = client.post("/api/drone/command", json={"command": "rtl"})
        assert r.status_code == 409 and "fleet" in r.json()["detail"]

        r = client.post("/api/fleet/command", json={"command": "recall_all"})
        assert r.status_code == 200
        assert client.get("/api/fleet").json()["running"] is False
        assert wait_for(lambda: all(d["state"] == "ground" for d in app.status()["fleet"]["drones"]), 20)
        assert client.post("/api/fleet/command", json={"command": "patrol_now"}).status_code == 409
        assert client.post("/api/fleet/command", json={"command": "resume"}).status_code == 200
        assert wait_for(lambda: len(fleet_events(app, "patrol_launch")) >= 5, 15)
        busy = next(d["id"] for d in app.status()["fleet"]["drones"] if d["state"] != "ground")
        assert client.post("/api/fleet/command", json={"command": "hold", "drone": busy}).status_code == 200
        assert app.fleet.coord.slots[busy].state == "pilot"   # operator has it now
        assert client.post("/api/fleet/command", json={"command": "rtl"}).status_code == 409   # no drone id
        assert client.post("/api/fleet/command", json={"command": "explode"}).status_code == 422
        assert any(e["kind"] == "operator" for e in app.store.recent())
    finally:
        app.stop()
    # Shutdown recalls everyone that the fleet still flies.
    assert all(s.state not in ("launching", "to_station", "on_duty", "herding", "verifying")
               for s in app.fleet.coord.slots.values())


def test_confirmed_hog_on_camera_starts_fleet_herding(tmp_path):
    # Hogs appear once the patrol is airborne (drones on duty can herd).
    app = make_app(tmp_path, "wild boar", 0.9, delay_frames=40)
    app.start()
    try:
        assert wait_for(lambda: app.fleet.herd_position() is not None, 30)
        # The herd position is set just before the event is stored: wait for it.
        assert wait_for(lambda: any(e["kind"] == "dispatch" for e in app.store.recent(500)), 5)
        ev = next(e for e in app.store.recent(500) if e["kind"] == "dispatch")
        assert ev.get("fleet") is True and ev["label"] == "wild boar"
        assert fleet_events(app, "herd_start")
        assert wait_for(lambda: any(d["state"] == "herding" for d in app.status()["fleet"]["drones"]), 10)
    finally:
        app.stop()


def test_unsure_sighting_sends_a_fleet_drone_to_verify(tmp_path):
    app = make_app(tmp_path, "wild boar", 0.3, delay_frames=40)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "verify" for e in app.store.recent(500)), 30)
        ev = next(e for e in app.store.recent(500) if e["kind"] == "verify")
        assert ev["fleet_verify"]
        assert fleet_events(app, "verify_start")
        # No drone camera: once the drone has looked, the result is "unverified".
        assert wait_for(lambda: any(e["kind"] == "verify_result" for e in app.store.recent(500)), 30)
        res = next(e for e in app.store.recent(500) if e["kind"] == "verify_result")
        assert res["result"] == "unverified"
        assert not any(e["kind"] == "dispatch" for e in app.store.recent(500))
    finally:
        app.stop()


def test_storm_keeps_the_fleet_grounded(tmp_path):
    app = make_app(tmp_path)
    app.weather.report("station", wind_ms=16, gust_ms=22)
    app.start()
    try:
        time.sleep(2)
        assert not fleet_events(app, "patrol_launch")
        assert all(d["state"] == "ground" for d in app.status()["fleet"]["drones"])
    finally:
        app.stop()
