"""Simulation mode (SIMULATION_MODE) and the optical -> thermal confirmation.

The F450 bench setup: an optical camera (5.8 GHz analog receiver, a UVC
webcam to the laptop) and a USB thermal camera. In simulation both are fed
from files, and the drone is the mock ArduCopter over real MAVLink.
"""

from __future__ import annotations

import socket
import textwrap
import time
from pathlib import Path

import pytest

from agrishield.config import AppConfig, CameraConfig, ConfigError, DetectorConfig, DroneConfig, SafetyConfig, \
    StorageConfig, ThreatConfig, load_config, validate
from agrishield.detector import Detection

ROOT = Path(__file__).resolve().parent.parent
HOME = (31.46, -100.44)
VIDEO = str(ROOT / "samples" / "trail-cam.mp4")


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def free_udp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ── Config: one switch between bench and drone ───────────────────────────────

F450_YAML = """
simulation: false
cameras:
  - name: optical
    source: "${OPTICAL_CAMERA}"
    sim_source: "samples/trail-cam.mp4"
    lat: 31.46
    lon: -100.44
    heading_deg: 0
    confirm_with: thermal
  - name: thermal
    kind: thermal
    source: "${THERMAL_CAMERA}"
    sim_source: "samples/trail-cam.mp4"
    lat: 31.46
    lon: -100.44
    heading_deg: 0
    confirm_only: true
drone:
  type: mavlink
  connection: "${DRONE_PORT}"
  baud: 57600
  sim_connection: ""
"""


def write_cfg(tmp_path, env: str) -> Path:
    (tmp_path / "samples").mkdir()
    (tmp_path / "samples" / "trail-cam.mp4").write_bytes(b"")
    (tmp_path / ".env").write_text(env, encoding="utf-8")
    p = tmp_path / "config.yaml"
    p.write_text(textwrap.dedent(F450_YAML), encoding="utf-8")
    return p


def test_same_config_runs_on_the_bench_and_on_the_drone(tmp_path, monkeypatch):
    for k in ("SIMULATION_MODE", "OPTICAL_CAMERA", "THERMAL_CAMERA", "DRONE_PORT"):
        monkeypatch.delenv(k, raising=False)
    p = write_cfg(tmp_path, "OPTICAL_CAMERA=1\nTHERMAL_CAMERA=2\nDRONE_PORT=COM5\nSIMULATION_MODE=true\n")
    cfg = load_config(p)
    assert cfg.simulation is True
    assert cfg.cameras[0].resolved_source(cfg.simulation).endswith("trail-cam.mp4")
    from agrishield.app import AgriShield
    from agrishield.vehicle_sim import SimVehicle

    app = AgriShield(cfg, detector_factory=lambda: None)
    assert isinstance(app.vehicle.inner, SimVehicle)           # no COM port opened in simulation (guard-wrapped)
    assert app.status()["simulation"] is True

    monkeypatch.setenv("SIMULATION_MODE", "false")            # flip the one switch: real hardware
    cfg = load_config(p)
    assert cfg.simulation is False
    assert cfg.cameras[0].resolved_source() == "1"            # optical = UVC webcam index 1
    assert cfg.cameras[1].resolved_source() == "2"
    assert cfg.drone.connection == "COM5" and cfg.drone.baud == 57600


def test_simulation_needs_a_sim_source_for_every_camera():
    cfg = AppConfig(simulation=True, cameras=[CameraConfig("optical", source="0")])
    with pytest.raises(ConfigError, match="sim_source"):
        validate(cfg)


def test_confirm_with_must_name_a_thermal_camera():
    cams = [CameraConfig("a", source="0", confirm_with="b"), CameraConfig("b", source="1")]
    with pytest.raises(ConfigError, match="thermal"):
        validate(AppConfig(cameras=cams))
    cams[1].kind = "thermal"
    validate(AppConfig(cameras=cams))


# ── Optical -> thermal confirmation ─────────────────────────────────────────

class Scripted:
    def __init__(self, dets):
        self.dets, self.n = dets, 0

    def detect(self, image):
        self.n += 1
        return [Detection(*d) for d in self.dets]


HOG_LOW = ("wild boar", 0.3, 0.47, 0.74, 0.53, 0.8, 7)       # optical, unsure


def make_app(tmp_path, thermal_dets, *, thermal_connected=True, vehicle=None):
    from agrishield.app import AgriShield
    from agrishield.vehicle_sim import SimVehicle

    cfg = AppConfig(
        simulation=True,
        cameras=[CameraConfig("optical", sim_source=VIDEO, lat=HOME[0], lon=HOME[1], heading_deg=0,
                              confirm_with="thermal"),
                 CameraConfig("thermal", kind="thermal", sim_source=VIDEO if thermal_connected else "no-such.mp4",
                              lat=HOME[0], lon=HOME[1], heading_deg=0, confirm_only=True)],
        detector=DetectorConfig(analysis_fps=10),
        threat=ThreatConfig(confirm_frames=2, thermal_confirm_s=1.0, verify_retry_s=60),
        drone=DroneConfig(takeoff_alt_m=15, loiter_s=1, cruise_speed_ms=10),
        safety=SafetyConfig(cooldown_s=0),
        storage=StorageConfig(data_dir=str(tmp_path)),
    )
    validate(cfg)
    v = vehicle or SimVehicle(*HOME, speed_factor=25)
    app = AgriShield(cfg, vehicle=v, detector_factory=lambda: Scripted([HOG_LOW]), time_scale=25)
    app.pipeline("thermal").detector_factory = lambda: Scripted(thermal_dets)
    return app, v


def kinds(app):
    return [e["kind"] for e in app.store.recent(500)]


def test_thermal_confirms_an_unsure_optical_hog_and_the_drone_goes(tmp_path):
    warm = [("wild boar", 0.45, 0.46, 0.7, 0.55, 0.82, 1)]
    app, v = make_app(tmp_path, warm)
    app.start()
    try:
        assert app.pipeline("thermal").standby                  # idle until asked
        assert wait_for(lambda: "thermal_confirmed" in kinds(app), 20)
        assert wait_for(lambda: "dispatch" in kinds(app), 10)
        assert "verify" not in kinds(app)                         # no drone "look": thermal settled it
        assert wait_for(lambda: v.telemetry().armed, 10)
    finally:
        app.stop()
        v.stop()


def test_no_warm_body_means_no_alert_and_no_flight(tmp_path):
    elsewhere = [("animal", 0.3, 0.02, 0.1, 0.08, 0.2, 1)]       # warm blob, far left of the image
    app, v = make_app(tmp_path, elsewhere)
    app.start()
    try:
        assert wait_for(lambda: "thermal_rejected" in kinds(app), 20)
        time.sleep(1.5)
        assert not {"dispatch", "verify", "thermal_confirmed"} & set(kinds(app))
        assert not v.telemetry().armed
    finally:
        app.stop()
        v.stop()


def test_livestock_sized_heat_is_rejected(tmp_path):
    cow = [("animal", 0.5, 0.42, 0.6, 0.6, 0.85, 1)]
    app, v = make_app(tmp_path, cow)
    app.pipeline("thermal").detector_factory = lambda: _Species(cow, "livestock")
    app.start()
    try:
        assert wait_for(lambda: "thermal_rejected" in kinds(app), 20)
        ev = next(e for e in app.store.recent(500) if e["kind"] == "thermal_rejected")
        assert "livestock" in ev["reason"]
        assert "dispatch" not in kinds(app)
    finally:
        app.stop()
        v.stop()


class _Species(Scripted):
    def __init__(self, dets, species):
        super().__init__(dets)
        self.species = species

    def detect(self, image):
        out = super().detect(image)
        for d in out:
            d.species = self.species
        return out


def test_thermal_down_falls_back_to_the_drone_verify(tmp_path):
    app, v = make_app(tmp_path, [], thermal_connected=False)
    app.start()
    try:
        assert wait_for(lambda: "thermal_unavailable" in kinds(app), 20)
        assert wait_for(lambda: "verify" in kinds(app), 10)
    finally:
        app.stop()
        v.stop()


# ── End to end over MAVLink against the mock ArduCopter ─────────────────────

def test_full_pipeline_flies_the_mock_autopilot_over_mavlink(tmp_path):
    from agrishield.mock_autopilot import FakeAutopilot
    from agrishield.vehicle_mavlink import MavlinkVehicle

    port = free_udp_port()
    v = MavlinkVehicle(f"udpin:127.0.0.1:{port}", 57600)
    ap = FakeAutopilot(port, home=HOME, speed_factor=25, battery=95)
    warm = [("wild boar", 0.45, 0.46, 0.7, 0.55, 0.82, 1)]
    app, _ = make_app(tmp_path, warm, vehicle=v)
    app.start()
    ap.start()
    try:
        assert wait_for(lambda: v.telemetry().connected, 15)
        assert wait_for(lambda: "dispatch" in kinds(app), 30)
        assert wait_for(lambda: ap.armed and ap.alt > 2, 20)       # took off on MAVLink commands
        assert wait_for(lambda: any(e["kind"] == "mission" and e.get("state") == "completed"
                                    for e in app.store.recent(500)), 60)
        assert not ap.armed                                          # RTL'd and landed
    finally:
        app.stop()
        ap.stop()


def test_f450_example_config_loads_in_both_modes(tmp_path, monkeypatch):
    import shutil

    shutil.copy(ROOT / "config.f450.example.yaml", tmp_path / "config.yaml")
    (tmp_path / "samples").mkdir()
    for name in ("sounder-field.mp4", "trail-cam.mp4"):
        (tmp_path / "samples" / name).write_bytes(b"")
    for k in ("SIMULATION_MODE", "OPTICAL_CAMERA", "THERMAL_CAMERA", "DRONE_PORT", "SIM_OPTICAL", "SIM_THERMAL",
              "SIM_DRONE", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(k, raising=False)
    shutil.copy(ROOT / ".env.example", tmp_path / ".env")
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg.simulation and cfg.fleet_config() is None
    assert cfg.cameras[0].confirm_with == cfg.cameras[1].name and cfg.cameras[1].confirm_only
    monkeypatch.setenv("SIMULATION_MODE", "false")
    cfg = load_config(tmp_path / "config.yaml")
    assert cfg.drone.connection == "COM5" and cfg.cameras[0].resolved_source() == "1"
