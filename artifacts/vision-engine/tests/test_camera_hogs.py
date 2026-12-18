"""Camera reconnect, camera aim, and livestock exclusion.

The reconnect tests start a local ffmpeg as a stand-in camera and are skipped
when ffmpeg is not installed.
"""

from __future__ import annotations

import math
import shutil
import signal
import socket
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from agrishield.camera import CameraReader
from agrishield.config import (
    AppConfig, CameraConfig, ConfigError, StorageConfig, ThreatConfig, WatchClass, validate, _default_watch,
)
from agrishield.detector import Detection
from agrishield.geo import object_height_m

CAM = dict(height_m=3.0, tilt_deg=15.0, vfov_deg=55.0, max_range_m=80.0)


def v_for(depression_deg: float, tilt=15.0, vfov=55.0) -> float:
    """Image row (0..1) of a ray `depression_deg` below the horizon."""
    return (math.tan(math.radians(depression_deg - tilt)) / math.tan(math.radians(vfov) / 2) + 1) / 2


def box_for_animal(distance_m: float, height: float, cam_h=3.0) -> tuple[float, float]:
    """(v_top, v_bottom) of an animal `height` tall standing `distance_m` away."""
    bottom = math.degrees(math.atan(cam_h / distance_m))
    top = math.degrees(math.atan((cam_h - height) / distance_m))
    return v_for(top), v_for(bottom)


# ── Real-world height ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("distance,height", [(8, 0.8), (15, 0.7), (20, 1.5), (30, 1.4), (12, 1.0)])
def test_height_round_trip(distance, height):
    v_top, v_bottom = box_for_animal(distance, height)
    assert object_height_m(**CAM, v_top=v_top, v_bottom=v_bottom) == pytest.approx(height, abs=0.01)


def test_height_unknown_when_box_cut_off_or_far():
    assert object_height_m(**CAM, v_top=0.7, v_bottom=0.99) is None       # touches bottom edge
    assert object_height_m(**CAM, v_top=0.1, v_bottom=0.2) is None        # above the horizon
    v_top, v_bottom = box_for_animal(120, 0.8)
    assert object_height_m(**CAM, v_top=v_top, v_bottom=v_bottom) is None  # beyond max_range_m


# ── Livestock exclusion in the camera pipeline ────────────────────────────────

def _pipeline(cam: CameraConfig, watch: list[WatchClass]):
    from agrishield.app import CameraPipeline

    app = SimpleNamespace(watch={w.label.lower(): w for w in watch},
                          cfg=SimpleNamespace(threat=ThreatConfig(), safety=SimpleNamespace(min_dispatch_conf=0.5)))
    return CameraPipeline(app, cam, lambda: None)


def _animal(label: str, distance: float, height: float, tid=1, conf=0.8) -> Detection:
    v_top, v_bottom = box_for_animal(distance, height)
    return Detection(label, conf, 0.45, v_top, 0.55, v_bottom, tid)


AIMED = CameraConfig("gate", source="x.mp4", lat=30.0, lon=-97.0, heading_deg=90, **CAM)


def test_cow_mislabelled_as_boar_is_rejected_by_size():
    p = _pipeline(AIMED, _default_watch())
    hog = _animal("wild boar", 15, 0.75, tid=1)
    cow = _animal("wild boar", 18, 1.45, tid=2)
    kept, rejected = p.screen([hog, cow])
    assert kept == [hog]
    assert rejected == [cow] and "too tall" in cow.rejected
    assert p.rejected_total == {"wild boar": 1}


def test_excluded_livestock_class_never_counts():
    watch = _default_watch() + [WatchClass("cattle", exclude=True, aliases=["cow"])]
    p = _pipeline(AIMED, watch)
    cow = _animal("cattle", 15, 1.4)
    kept, rejected = p.screen([cow])
    assert kept == [] and rejected[0].rejected == "excluded class"


def test_size_check_skipped_without_aim():
    for cam in (CameraConfig("a", source="x.mp4", lat=30.0, lon=-97.0, **CAM),            # no heading
                CameraConfig("b", source="x.mp4", lat=30.0, lon=-97.0, heading_deg=90,
                             fixed_orientation=False, **CAM)):                              # auto-tracking
        p = _pipeline(cam, _default_watch())
        big = _animal("wild boar", 18, 1.45)
        kept, _ = p.screen([big])
        assert kept == [big] and big.height_m is None


def test_moving_camera_is_detection_only():
    # Safety review item 5 (PR 1b): this used to return the camera's own
    # position at distance 0, which then became a drone / brain target. A
    # camera that can move on its own now gives no actionable location.
    cam = CameraConfig("b", source="x.mp4", lat=30.0, lon=-97.0, heading_deg=90, fixed_orientation=False, **CAM)
    p = _pipeline(cam, _default_watch())
    assert p.locate(_animal("wild boar", 15, 0.7)) is None
    est = p.locate_estimate(_animal("wild boar", 15, 0.7))
    assert not est.valid and (est.lat, est.lon) == (30.0, -97.0)
    lat2, lon2, d2 = _pipeline(AIMED, _default_watch()).locate(_animal("wild boar", 15, 0.7))
    assert d2 == pytest.approx(15, abs=0.1) and lon2 > -97.0


# ── Config validation ─────────────────────────────────────────────────────────

def _cfg(**cam_kw) -> AppConfig:
    return AppConfig(cameras=[CameraConfig("c", source="x.mp4", **cam_kw)], storage=StorageConfig())


@pytest.mark.parametrize("kw,msg", [
    (dict(heading_deg=400), "heading_deg"),
    (dict(tilt_deg=120), "tilt_deg"),
    (dict(hfov_deg=0), "hfov_deg"),
    (dict(height_m=0), "height_m"),
])
def test_bad_camera_aim_rejected(kw, msg):
    with pytest.raises(ConfigError, match=msg):
        validate(_cfg(**kw))


def test_watch_validation():
    cfg = _cfg()
    cfg.watch = [WatchClass("cattle", exclude=True, dispatch=True)]
    with pytest.raises(ConfigError, match="exclude and dispatch"):
        validate(cfg)
    cfg.watch = [WatchClass("cattle", exclude=True)]
    with pytest.raises(ConfigError, match="nothing would ever alert"):
        validate(cfg)
    cfg.watch = [WatchClass("wild boar", min_height_m=1.0, max_height_m=0.5)]
    with pytest.raises(ConfigError, match="min_height_m"):
        validate(cfg)


# ── Reconnect against a real (local) stream ───────────────────────────────────

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve(port: int) -> subprocess.Popen:
    """ffmpeg as a stand-in camera: a live MPEG-TS test pattern over HTTP."""
    return subprocess.Popen(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25",
         "-c:v", "mpeg1video", "-f", "mpegts", "-listen", "1", f"http://127.0.0.1:{port}/cam"],
        stdin=subprocess.DEVNULL,
    )


def _wait(pred, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.05)
    return False


@needs_ffmpeg
def test_reconnects_after_camera_drops_and_returns():
    port = _free_port()
    srv = _serve(port)
    r = CameraReader("cam", f"http://127.0.0.1:{port}/cam", read_timeout_s=2, stall_timeout_s=2, max_backoff_s=1)
    try:
        r.start()
        assert _wait(lambda: r.connected and r.latest() is not None, 15)
        srv.kill(); srv.wait()                       # camera loses power
        assert _wait(lambda: not r.connected, 10)
        assert r.latest(max_age_s=1.5) is None       # frozen frame is not served as live
        srv = _serve(port)                           # camera comes back
        assert _wait(lambda: r.connected and r.latest(max_age_s=1) is not None, 20)
        assert r.reconnects >= 1
        assert r.status()["reconnects"] == r.reconnects
    finally:
        r.stop()
        srv.kill()


@needs_ffmpeg
def test_frozen_stream_is_detected():
    """Camera keeps the TCP connection open but stops sending (Wi-Fi stall)."""
    port = _free_port()
    srv = _serve(port)
    r = CameraReader("cam", f"http://127.0.0.1:{port}/cam", read_timeout_s=2, stall_timeout_s=2, max_backoff_s=1)
    try:
        r.start()
        assert _wait(lambda: r.connected and r.latest() is not None, 15)
        srv.send_signal(signal.SIGSTOP)
        assert _wait(lambda: not r.connected, 15), "reader hung on a frozen stream"
        assert "no frames" in (r.last_error or "") or "cannot open" in (r.last_error or "")
    finally:
        srv.send_signal(signal.SIGCONT)
        r.stop()
        srv.kill()


def test_unreachable_rtsp_times_out_and_backs_off():
    """A host that accepts TCP but never answers RTSP must not block the reader."""
    lsock = socket.socket()
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(8)
    port = lsock.getsockname()[1]
    conns = []
    stop = threading.Event()

    def accept():
        lsock.settimeout(0.2)
        while not stop.is_set():
            try:
                conns.append(lsock.accept()[0])
            except OSError:
                pass

    threading.Thread(target=accept, daemon=True).start()
    r = CameraReader("cam", f"rtsp://u:p@127.0.0.1:{port}/stream1", open_timeout_s=2, max_backoff_s=4)
    try:
        t0 = time.monotonic()
        r.start()
        assert _wait(lambda: r.last_error is not None, 12), "open did not time out"
        assert time.monotonic() - t0 < 12
        assert not r.connected
        assert "p@" not in r.status()["source"]
    finally:
        stop.set()
        r.stop()
        for c in conns:
            c.close()
        lsock.close()
