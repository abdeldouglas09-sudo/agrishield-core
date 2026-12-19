"""Brand-agnostic camera sources (camera_sources.py) and their config / .env wiring."""

from __future__ import annotations

import shutil
import socket
import subprocess
import time

import pytest

from agrishield import camera_sources as cs
from agrishield.camera import CameraReader, camera_reader_args
from agrishield.config import CameraConfig, ConfigError, _expand_env, load_config

ENV_KEYS = ("CAMERA_BACKEND", "CAMERA_SOURCE", "CAMERA_USER", "CAMERA_PASSWORD", "THERMAL_BACKEND",
            "THERMAL_SOURCE", "TAPO_IP", "TAPO_USER", "TAPO_PASSWORD", "TAPO_STREAM", "SIM_OPTICAL",
            "SIM_THERMAL", "OPTICAL_CAMERA", "THERMAL_CAMERA", "SIMULATION_MODE", "SIM_DRONE", "DRONE_PORT")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV_KEYS:
        monkeypatch.delenv(k, raising=False)


# ── Backend choice ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("source,backend", [
    ("0", "usb"), ("2", "usb"), ("/dev/video2", "usb"),
    ("rtsp://10.0.0.5:554/live", "rtsp"), ("RTSP://h/x", "rtsp"),
    ("http://10.0.0.6:8080/video", "http"),
    ("v4l2src device=/dev/video0 ! videoconvert ! appsink", "gstreamer"),
    ("onvif://10.0.0.7:80", "onvif"),
    ("samples/sounder-field.mp4", "file"),
])
def test_auto_backend_guess(source, backend):
    assert cs.normalise_backend("auto", source) == backend
    assert cs.normalise_backend("", source) == backend


def test_unknown_backend_is_rejected():
    with pytest.raises(cs.CameraSourceError, match="unknown camera backend"):
        cs.normalise_backend("hikvision", "x")


def test_credentials_go_into_urls_without_their_own():
    assert cs.with_credentials("rtsp://10.0.0.5:554/s", "admin", "p@ss:w/rd") == \
        "rtsp://admin:p%40ss%3Aw%2Frd@10.0.0.5:554/s"
    assert cs.with_credentials("rtsp://u:p@10.0.0.5/s", "other", "x") == "rtsp://u:p@10.0.0.5/s"
    assert cs.with_credentials("rtsp://10.0.0.5/s", "", "") == "rtsp://10.0.0.5/s"


def test_resolve_each_backend():
    assert cs.resolve("usb", "1") == cs.OpenSpec("usb", 1, "usb", True)
    assert cs.resolve("usb", "/dev/video3").target == "/dev/video3"
    r = cs.resolve("rtsp", "rtsp://10.0.0.5/s", username="u", password="p")
    assert (r.target, r.api, r.live) == ("rtsp://u:p@10.0.0.5/s", "ffmpeg", True)
    assert cs.resolve("file", "a.mp4") == cs.OpenSpec("file", "a.mp4", "any", False)
    g = cs.resolve("gstreamer", "videotestsrc ! videoconvert ! appsink")
    assert g.api == "gstreamer"
    with pytest.raises(cs.CameraSourceError, match="appsink"):
        cs.resolve("gstreamer", "videotestsrc ! autovideosink")
    with pytest.raises(cs.CameraSourceError, match="rtsp://"):
        cs.resolve("rtsp", "10.0.0.5")
    with pytest.raises(cs.CameraSourceError, match="index"):
        cs.resolve("usb", "front")


def test_csi_pipelines_for_pi_and_jetson():
    pi = cs.resolve("csi", "", size=(1280, 720), fps=15).target
    assert pi.startswith("libcamerasrc ") and "width=1280,height=720,framerate=15/1" in pi
    assert pi.endswith("appsink drop=true max-buffers=1 sync=false")
    named = cs.csi_pipeline("/base/soc/i2c0mux/i2c@1/imx708@1a", None, 0)
    assert 'camera-name="/base/soc/i2c0mux/i2c@1/imx708@1a"' in named
    jet = cs.csi_pipeline("nvargus:1", (1920, 1080), 30)
    assert "nvarguscamerasrc sensor-id=1" in jet and "nvvidconv" in jet


def test_gstreamer_without_gstreamer_build_explains_the_fix(monkeypatch):
    monkeypatch.setattr(cs, "gstreamer_available", lambda: False)
    with pytest.raises(cs.CameraSourceError, match="GStreamer"):
        cs.open_capture(cs.resolve("csi", ""))


# ── Tapo: a test profile only ─────────────────────────────────────────────────

def test_tapo_test_comes_from_env(monkeypatch):
    monkeypatch.setenv("TAPO_IP", "192.168.1.50")
    monkeypatch.setenv("TAPO_USER", "cam user")
    monkeypatch.setenv("TAPO_PASSWORD", "p@ss/word")
    assert cs.resolve("tapo_test", "").target == "rtsp://cam%20user:p%40ss%2Fword@192.168.1.50:554/stream1"
    monkeypatch.setenv("TAPO_STREAM", "stream2")
    monkeypatch.setenv("TAPO_IP", "127.0.0.1:8554")
    assert cs.resolve("tapo_test", "1").target.endswith("@127.0.0.1:8554/stream2")


def test_tapo_test_ignores_a_leftover_webcam_index_and_says_what_is_missing():
    with pytest.raises(cs.CameraSourceError, match="TAPO_IP"):
        cs.resolve("tapo_test", "1", username="u", password="p")


def test_no_tapo_logic_outside_the_test_profile():
    """Only camera_sources.tapo_test_url (and the old `tapo:` config shortcut)
    know the brand. The reader, app and detector only see OpenCV captures."""
    import pathlib

    import agrishield
    root = pathlib.Path(agrishield.__file__).parent
    for name in ("camera.py", "app.py", "detector.py", "drone_api.py", "mission.py", "failsafe.py"):
        code = (root / name).read_text(encoding="utf-8")
        code_lines = [ln for ln in code.splitlines() if not ln.strip().startswith("#")]
        assert "tapo" not in "\n".join(code_lines).lower().replace("tapo:", ""), name


# ── ONVIF (mocked camera) ─────────────────────────────────────────────────────

CAPS = b"""<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:tt="http://www.onvif.org/ver10/schema" xmlns:tds="http://www.onvif.org/ver10/device/wsdl"><s:Body>
<tds:GetCapabilitiesResponse><tds:Capabilities><tt:Media><tt:XAddr>http://10.0.0.9:2020/onvif/service</tt:XAddr>
</tt:Media></tds:Capabilities></tds:GetCapabilitiesResponse></s:Body></s:Envelope>"""
PROFILES = b"""<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:trt="http://www.onvif.org/ver10/media/wsdl"><s:Body><trt:GetProfilesResponse>
<trt:Profiles token="main"/><trt:Profiles token="sub"/></trt:GetProfilesResponse></s:Body></s:Envelope>"""
URI = b"""<?xml version="1.0"?><s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"
 xmlns:trt="http://www.onvif.org/ver10/media/wsdl" xmlns:tt="http://www.onvif.org/ver10/schema"><s:Body>
<trt:GetStreamUriResponse><trt:MediaUri><tt:Uri>rtsp://10.0.0.9:554/stream2</tt:Uri></trt:MediaUri>
</trt:GetStreamUriResponse></s:Body></s:Envelope>"""


class _Resp:
    def __init__(self, body, code=200):
        self.content, self.status_code = body, code


def test_onvif_asks_the_camera_for_its_rtsp_url(monkeypatch):
    import requests
    sent = []

    def post(url, data, timeout, headers):
        sent.append((url, data.decode()))
        if b"GetCapabilities" in data:
            return _Resp(CAPS)
        if b"GetProfiles" in data:
            return _Resp(PROFILES)
        return _Resp(URI)

    monkeypatch.setattr(requests, "post", post)
    spec = cs.resolve("onvif", "10.0.0.9:2020", username="admin", password="pw", onvif_profile=1)
    assert spec.target == "rtsp://admin:pw@10.0.0.9:554/stream2" and spec.backend == "onvif"
    assert sent[0][0] == "http://10.0.0.9:2020/onvif/device_service"
    assert sent[1][0] == "http://10.0.0.9:2020/onvif/service"
    assert "<ProfileToken>sub</ProfileToken>" in sent[2][1]
    assert "PasswordDigest" in sent[0][1] and "pw" not in sent[0][1].split("PasswordDigest")[1][:60]


def test_onvif_wrong_password_is_reported(monkeypatch):
    import requests
    monkeypatch.setattr(requests, "post", lambda *a, **k: _Resp(b"", 401))
    with pytest.raises(cs.CameraSourceError, match="password"):
        cs.onvif_stream_uri("10.0.0.9", "admin", "bad")


# ── .env + config wiring ──────────────────────────────────────────────────────

def test_env_defaults_and_nesting(monkeypatch):
    monkeypatch.setenv("OPTICAL_CAMERA", "1")
    assert _expand_env("${CAMERA_SOURCE:-${OPTICAL_CAMERA}}") == "1"
    monkeypatch.setenv("CAMERA_SOURCE", "rtsp://h/s")
    assert _expand_env("${CAMERA_SOURCE:-${OPTICAL_CAMERA}}") == "rtsp://h/s"
    assert _expand_env("${NOPE:--100.44}") == "-100.44"
    monkeypatch.setenv("CAMERA_PASSWORD", "a${b}}c")
    assert _expand_env("${CAMERA_PASSWORD}") == "a${b}}c"       # values are never re-expanded
    assert _expand_env("cost $5 and ${") == "cost $5 and ${"


def _f450(tmp_path, monkeypatch, env: dict):
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    (tmp_path / "samples").mkdir(exist_ok=True)
    for name in ("sounder-field.mp4", "trail-cam.mp4"):
        (tmp_path / "samples" / name).write_bytes((root / "samples" / name).read_bytes()[:10])
    cfg = tmp_path / "config.yaml"
    cfg.write_text((root / "config.f450.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    base = {"SIM_OPTICAL": "samples/sounder-field.mp4", "SIM_THERMAL": "samples/trail-cam.mp4",
            "OPTICAL_CAMERA": "1", "THERMAL_CAMERA": "2", "DRONE_PORT": "COM5"}
    for k, v in {**base, **env}.items():
        monkeypatch.setenv(k, v)
    return load_config(cfg)


def test_f450_defaults_stay_usb_receivers(tmp_path, monkeypatch):
    cfg = _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "false"})
    opt, th = cfg.cameras
    assert camera_reader_args(opt, False)["backend"] == "usb" and camera_reader_args(opt, False)["source"] == "1"
    assert camera_reader_args(th, False)["source"] == "2"


@pytest.mark.parametrize("env,backend,target", [
    ({"CAMERA_BACKEND": "rtsp", "CAMERA_SOURCE": "rtsp://10.1.1.4:554/h264", "CAMERA_USER": "admin",
      "CAMERA_PASSWORD": "x"}, "rtsp", "rtsp://admin:x@10.1.1.4:554/h264"),
    ({"CAMERA_BACKEND": "tapo_test", "TAPO_IP": "10.1.1.5", "TAPO_USER": "u", "TAPO_PASSWORD": "p"},
     "tapo_test", "rtsp://u:p@10.1.1.5:554/stream1"),
    ({"CAMERA_BACKEND": "csi"}, "csi", None),
    ({"CAMERA_BACKEND": "usb", "CAMERA_SOURCE": "/dev/video4"}, "usb", "/dev/video4"),
])
def test_camera_is_chosen_purely_from_env(tmp_path, monkeypatch, env, backend, target):
    cfg = _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "false", **env})
    args = camera_reader_args(cfg.cameras[0], False)
    assert args["backend"] == backend
    if target is not None:
        spec = cs.resolve(args["backend"], args["source"], username=args.get("username", ""),
                          password=args.get("password", ""), stream=args.get("stream", ""))
        assert spec.target == target


def test_bad_camera_env_fails_at_load_not_in_the_field(tmp_path, monkeypatch):
    with pytest.raises(ConfigError, match="rtsp://"):
        _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "false", "CAMERA_BACKEND": "rtsp",
                                      "CAMERA_SOURCE": "192.168.1.9"})
    with pytest.raises(ConfigError, match="TAPO_IP"):
        _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "false", "CAMERA_BACKEND": "tapo_test"})
    with pytest.raises(ConfigError, match="unknown camera backend"):
        _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "false", "CAMERA_BACKEND": "firewire"})


def test_sim_live_uses_the_real_camera_with_the_simulated_drone(tmp_path, monkeypatch):
    cfg = _f450(tmp_path, monkeypatch, {"SIMULATION_MODE": "true", "SIM_OPTICAL": "live",
                                        "CAMERA_BACKEND": "tapo_test", "TAPO_IP": "127.0.0.1:8554",
                                        "TAPO_USER": "u", "TAPO_PASSWORD": "p"})
    assert cfg.simulation
    opt, th = cfg.cameras
    assert camera_reader_args(opt, True)["backend"] == "tapo_test"
    assert camera_reader_args(th, True)["source"].endswith("trail-cam.mp4")   # thermal still faked


def test_bench_example_config_loads(monkeypatch):
    import pathlib
    root = pathlib.Path(__file__).resolve().parents[1]
    monkeypatch.setenv("TAPO_IP", "10.0.0.2")
    monkeypatch.setenv("TAPO_USER", "u")
    monkeypatch.setenv("TAPO_PASSWORD", "p")
    cfg = load_config(root / "config.camera-bench.example.yaml")
    cam = cfg.cameras[0]
    assert cam.lat == pytest.approx(31.46) and cam.lon == pytest.approx(-100.44)
    assert camera_reader_args(cam, cfg.simulation)["backend"] == "tapo_test"
    assert cfg.drone.type == "sim" and not cfg.fleet.get("enabled")


def test_old_tapo_block_still_works():
    cam = CameraConfig(name="gate", tapo=__import__("agrishield.config", fromlist=["TapoConfig"]).TapoConfig(
        "10.0.0.2", "u", "p", "stream2"))
    args = camera_reader_args(cam, False)
    assert args["backend"] == "tapo_test"
    assert cs.resolve(**{k: args[k] for k in ("backend", "source", "username", "password", "stream")}).target == \
        "rtsp://u:p@10.0.0.2:554/stream2"


# ── A real stuck encoder over the network ─────────────────────────────────────

def _has_x264() -> bool:
    if shutil.which("ffmpeg") is None:
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    return "libx264" in out


@pytest.mark.skipif(not _has_x264(), reason="ffmpeg with libx264 not installed")
def test_stream_that_keeps_sending_the_same_picture_is_caught(tmp_path):
    """The link stays up and frames keep arriving, but the picture never
    changes (lossless still image = a stuck camera encoder)."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i",
         "testsrc=size=320x240:rate=25,trim=end_frame=1,loop=loop=-1:size=1:start=0",
         "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-g", "25", "-f", "mpegts", "-listen", "1",
         f"http://127.0.0.1:{port}/cam"], stdin=subprocess.DEVNULL)
    r = CameraReader("cam", f"http://127.0.0.1:{port}/cam", freeze_timeout_s=2.0, max_backoff_s=1)
    try:
        r.start()
        end = time.monotonic() + 20
        while time.monotonic() < end and r.freezes == 0:
            time.sleep(0.1)
        assert r.freezes >= 1, r.status()
    finally:
        r.stop()
        srv.kill()


def test_redact_hides_passwords_that_contain_at_signs_and_colons():
    """Safety review item 10: the old regex left 'ss:w0rd' visible for a password with '@'."""
    from agrishield.camera import redact

    out = redact("rtsp://admin:p@ss:w0rd@10.0.0.5:554/stream1")
    assert "p@ss" not in out and "w0rd" not in out and "ss:" not in out
    assert out.endswith("@10.0.0.5:554/stream1") and out.startswith("rtsp://admin:")
    assert redact("rtsp://10.0.0.5/stream1") == "rtsp://10.0.0.5/stream1"
    assert redact("0") == "0" and redact("/dev/video2") == "/dev/video2"
