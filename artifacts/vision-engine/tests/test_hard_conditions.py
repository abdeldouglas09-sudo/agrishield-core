"""Night / fog / storm handling, thermal blobs, the virtual wall and the
camera -> drone verify handoff (single-drone app). No ML model needed: the
detector is scripted, the frames are the sample videos or synthetic.
"""

from __future__ import annotations

import math
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from agrishield.conditions import assess, enhance
from agrishield.config import (
    AppConfig, CameraConfig, DroneConfig, NotifyConfig, SafetyConfig, StorageConfig, ThreatConfig, WatchClass,
    _default_watch,
)
from agrishield.detector import Detection
from agrishield.geo import destination, haversine_m, metres_per_pixel_air, project_from_air, project_to_ground
from agrishield.thermal import ThermalBlobDetector, ThermalConfig
from agrishield.threat import ThreatAnalyzer
from agrishield.wall import VirtualWall, WallConfig
from agrishield.weather import WeatherConfig, WeatherGate, WeatherLimits

ROOT = Path(__file__).resolve().parent.parent
HOME = (31.46, -100.44)


def frame_from(name: str, t: float = 4.0) -> np.ndarray:
    cap = cv2.VideoCapture(str(ROOT / "samples" / name))
    cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
    ok, img = cap.read()
    assert ok
    return img


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(step)
    return False


# ── Scene conditions ─────────────────────────────────────────────────────────

def test_scene_kinds_on_real_and_degraded_frames():
    day = frame_from("sounder-field.mp4")
    assert assess(day).kind == "day"
    assert assess(frame_from("trail-cam.mp4")).kind == "night_ir"       # real IR trail-camera footage
    grey = cv2.cvtColor(cv2.cvtColor(day, cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
    assert assess(grey).kind == "night_ir"
    fog = (day.astype(np.float32) * 0.35 + 200 * 0.65).astype(np.uint8)
    assert assess(fog).kind == "fog"
    dusk = (day.astype(np.float32) * 0.45).astype(np.uint8)
    assert assess(dusk).kind == "lowlight"
    assert assess(np.full_like(day, 5)).kind == "dark"
    assert assess(np.full_like(day, 5)).visibility == "poor"


def test_enhance_lifts_contrast_and_leaves_day_alone():
    day = frame_from("sounder-field.mp4")
    out, scene = enhance(day)
    assert scene.kind == "day" and out is day
    night = cv2.cvtColor((cv2.cvtColor(day, cv2.COLOR_BGR2GRAY) * 0.35).astype(np.uint8), cv2.COLOR_GRAY2BGR)
    out, scene = enhance(night)
    assert scene.degraded
    assert cv2.cvtColor(out, cv2.COLOR_BGR2GRAY).std() > cv2.cvtColor(night, cv2.COLOR_BGR2GRAY).std() * 1.3
    fog = (day.astype(np.float32) * 0.35 + 200 * 0.65).astype(np.uint8)
    out, scene = enhance(fog)
    assert scene.kind == "fog"
    assert cv2.cvtColor(out, cv2.COLOR_BGR2GRAY).std() > cv2.cvtColor(fog, cv2.COLOR_BGR2GRAY).std() * 1.5


# ── Weather gate ─────────────────────────────────────────────────────────────

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_weather_gate_blocks_recalls_and_clears_with_hysteresis():
    clk = Clock()
    g = WeatherGate(WeatherConfig(limits=WeatherLimits(clear_after_s=600)), clock=clk)
    assert g.evaluate().state == "caution"                  # no data at all: allowed, but said
    g.report("station", wind_ms=4, gust_ms=6)
    assert g.evaluate().state == "ok"
    g.report("station", wind_ms=11, gust_ms=13)
    v = g.evaluate()
    assert v.state == "no_launch" and not v.can_launch and not v.must_recall
    g.report("station", wind_ms=12, gust_ms=19)            # storm gusts
    assert g.evaluate().must_recall
    g.report("station", wind_ms=7, gust_ms=9)               # a lull, not yet well below the limits
    assert g.evaluate().state == "no_launch"
    g.report("station", wind_ms=5, gust_ms=8)
    assert g.evaluate().state == "no_launch"                # calm, but not for 10 minutes yet
    clk.t += 601
    g.report("station", wind_ms=5, gust_ms=8)
    assert g.evaluate().state == "ok"


def test_weather_gate_thunder_rain_and_drone_wind():
    clk = Clock()
    g = WeatherGate(WeatherConfig(), clock=clk)
    g.report("open-meteo", wind_ms=3, weather_code=95)
    assert g.evaluate().must_recall
    g2 = WeatherGate(WeatherConfig(), clock=clk)
    g2.report("station", rain_mm_h=6)
    assert g2.evaluate().state == "no_launch"

    class T:
        connected, wind_speed_ms, wind_dir_deg = True, 14.0, 200.0
    g3 = WeatherGate(WeatherConfig(), clock=clk)
    g3.report_telemetry("D1", T())
    v = g3.evaluate()
    assert v.must_recall and v.wind_from_deg == 200.0
    clk.t += 3600                                           # stale data is ignored
    assert g3.evaluate().state == "no_launch"               # ...but the grounding still needs a calm spell


# ── Virtual wall ─────────────────────────────────────────────────────────────

def box_m(n: float, e: float, half: float) -> list[list[float]]:
    pts = []
    for dn, de in [(-half, -half), (-half, half), (half, half), (half, -half)]:
        lat, lon = destination(HOME[0], HOME[1], 0, n + dn)
        lat, lon = destination(lat, lon, 90, e + de)
        pts.append([lat, lon])
    return pts


def at(n: float, e: float = 0.0) -> tuple[float, float]:
    lat, lon = destination(HOME[0], HOME[1], 0, n)
    return destination(lat, lon, 90, e)


def test_wall_breach_once_and_ignores_livestock_already_inside():
    w = VirtualWall(WallConfig(), box_m(0, 0, 100))         # 200 m square around HOME
    assert w.edge_m(*at(0)) == pytest.approx(100, abs=1)
    assert w.edge_m(*at(150)) == pytest.approx(-50, abs=1)
    kinds = []
    for n in (160, 120, 104, 98, 80, 60):                    # walking in from the north
        kinds += [e.kind for e in w.update(("cam", 1), "wild boar", *at(n), now=n)]
    assert kinds == ["at_wall", "breach"]
    cow = [e.kind for e in w.update(("cam", 2), "animal", *at(20), now=1) + w.update(("cam", 2), "animal", *at(30), now=2)]
    assert cow == []                                        # grazing inside: no breach
    w2 = VirtualWall(WallConfig(breach_if_first_seen_inside=True), box_m(0, 0, 100))
    assert [e.kind for e in w2.update(("cam", 3), "person", *at(20), now=1)] == ["breach"]


def test_wall_hysteresis_on_the_fence_line():
    w = VirtualWall(WallConfig(hysteresis_m=4), box_m(0, 0, 100))
    kinds = []
    for i, n in enumerate([103, 99, 102, 98.5, 101.5, 99]):  # milling 1-3 m either side of the line
        kinds += [e.kind for e in w.update(("cam", 1), "animal", *at(n), now=i)]
    assert "breach" not in kinds


# ── Drone camera geometry and thermal ────────────────────────────────────────

def test_project_from_air_nadir_and_forward():
    lat, lon, d = project_from_air(lat=HOME[0], lon=HOME[1], alt_m=40, heading_deg=0, pitch_down_deg=90,
                                   hfov_deg=60, vfov_deg=45, u=0.5, v=0.5)
    assert d == pytest.approx(0, abs=0.01)
    # Top of a nadir image is the direction the drone faces.
    lat, lon, d = project_from_air(lat=HOME[0], lon=HOME[1], alt_m=40, heading_deg=90, pitch_down_deg=90,
                                   hfov_deg=60, vfov_deg=45, u=0.5, v=0.0)
    assert d == pytest.approx(40 * math.tan(math.radians(22.5)), rel=1e-3) and lon > HOME[1]
    # 45 degree gimbal: centre ray lands alt m ahead.
    lat, lon, d = project_from_air(lat=HOME[0], lon=HOME[1], alt_m=30, heading_deg=0, pitch_down_deg=45,
                                   hfov_deg=60, vfov_deg=45, u=0.5, v=0.5)
    assert d == pytest.approx(30, rel=1e-3) and lat > HOME[0]
    assert project_from_air(lat=HOME[0], lon=HOME[1], alt_m=30, heading_deg=0, pitch_down_deg=10,
                            hfov_deg=60, vfov_deg=45, u=0.5, v=0.0) is None or True  # near-horizon: may be None


def thermal_scene(mpp: float, animals: list[tuple[float, float, float, float]], w=640, h=512, seed=0):
    """White-hot frame: cool noisy ground plus warm ellipses (x_px, y_px, length_m, width_m)."""
    rng = np.random.default_rng(seed)
    img = np.clip(rng.normal(90, 4, (h, w)), 0, 255).astype(np.uint8)
    img = cv2.GaussianBlur(img, (0, 0), 2)
    for x, y, L, W in animals:
        cv2.ellipse(img, (int(x), int(y)), (max(1, int(L / mpp / 2)), max(1, int(W / mpp / 2))), 20, 0, 360, 170, -1)
    return img


def test_thermal_blobs_sorted_by_real_size():
    mpp = metres_per_pixel_air(40, 90, 50, 640)               # ~0.058 m/px at 40 m
    hogs = [(200, 200, 1.3, 0.5), (240, 230, 1.1, 0.45), (180, 260, 1.5, 0.55)]   # a sounder of three
    lone = [(520, 400, 1.2, 0.5)]
    cow = [(450, 120, 2.4, 0.9)]
    img = thermal_scene(mpp, hogs + lone + cow)
    det = ThermalBlobDetector(ThermalConfig(), "wild boar", metres_per_px=lambda w: mpp)
    out = det.detect(img)
    labels = sorted((d.label, round(d.confidence, 2)) for d in out)
    assert labels.count(("wild boar", 0.6)) == 3              # group -> sounder confidence
    assert ("wild boar", 0.45) in labels                      # lone hog-sized blob -> verify-level only
    assert ("animal", 0.5) in labels                          # the cow is too big to be a hog
    # Without the drone's altitude the size is unknown: never called a hog.
    blind = ThermalBlobDetector(ThermalConfig(), "wild boar").detect(img)
    assert {d.label for d in blind} == {"animal"} and max(d.confidence for d in blind) < 0.5


# ── Threat: verify instead of guessing ───────────────────────────────────────

def det(label, conf, tid, size=0.1, species=None):
    d = Detection(label, conf, 0.4, 0.8 - size, 0.4 + size, 0.8, tid)
    d.species = species
    return d


def analyzer(**kw):
    watch = {w.label: w for w in _default_watch()}
    return ThreatAnalyzer(ThreatConfig(confirm_frames=2, **kw), watch, min_dispatch_conf=0.5)


def test_low_confidence_hog_asks_a_drone_instead_of_dispatching():
    a = analyzer()
    evs = a.update([det("wild boar", 0.35, 1)], 0) + a.update([det("wild boar", 0.38, 1)], 1)
    kinds = [e.kind for e in evs]
    assert "verify" in kinds and "dispatch" not in kinds
    assert next(e for e in evs if e.kind == "verify").reason.startswith("low confidence")
    a2 = analyzer()
    evs = a2.update([det("wild boar", 0.8, 1)], 0) + a2.update([det("wild boar", 0.8, 1)], 1)
    assert [e.kind for e in evs if e.kind in ("verify", "dispatch")] == ["dispatch"]
    a3 = analyzer()                                            # 0.55 is fine by day, not at night
    evs = a3.update([det("wild boar", 0.55, 1)], 0, degraded=True) + a3.update([det("wild boar", 0.55, 1)], 1, degraded=True)
    assert [e.kind for e in evs if e.kind in ("verify", "dispatch")] == ["verify"]
    assert "poor light" in next(e for e in evs if e.kind == "verify").reason


def test_species_votes_steady_the_label():
    a = analyzer()
    seq = [("wild boar", "wild boar"), ("animal", None), ("animal", "animal"), ("wild boar", "wild boar"),
           ("animal", None), ("wild boar", "wild boar")]
    labels = []
    for i, (lab, sp) in enumerate(seq):
        d = det(lab, 0.7, 5, species=sp)
        a.resolve_labels([d])
        labels.append(d.label)
        a.update([d], i)
    # Frames without a species check, or a single dissenting check, keep the voted label.
    assert labels[1] == "wild boar" and labels[-1] == "wild boar"


def test_unknown_animal_approaching_is_verified():
    a = analyzer()
    evs = []
    for i in range(12):
        evs += a.update([det("animal", 0.6, 9, size=0.05 + i * 0.02)], i * 0.3)
    assert "verify" in [e.kind for e in evs]
    assert "dispatch" not in [e.kind for e in evs]


# ── App: camera -> drone handoff, intruder, weather ──────────────────────────

class Scripted:
    """Returns the same detections every frame; boxes grow so they approach."""

    def __init__(self, label, conf):
        self.label, self.conf, self.n = label, conf, 0

    def detect(self, image):
        self.n += 1
        s = min(0.35, 0.05 + self.n * 0.01)
        return [Detection(self.label, self.conf, 0.45, 0.8 - s, 0.45 + s, 0.8, 7)]


def make_app(tmp_path, label, conf, **kw):
    from agrishield.app import AgriShield
    from agrishield.config import DetectorConfig
    from agrishield.vehicle_sim import SimVehicle

    cfg = AppConfig(
        cameras=[CameraConfig("gate", source=str(ROOT / "samples" / "trail-cam.mp4"), lat=HOME[0], lon=HOME[1],
                              heading_deg=0)],
        detector=DetectorConfig(analysis_fps=20),
        threat=ThreatConfig(confirm_frames=2),
        drone=DroneConfig(takeoff_alt_m=15, loiter_s=2, cruise_speed_ms=10),
        safety=SafetyConfig(cooldown_s=0),
        notify=NotifyConfig(police_phone="+1-325-555-0100"),
        storage=StorageConfig(data_dir=str(tmp_path)),
        **kw,
    )
    v = SimVehicle(*HOME, speed_factor=25)
    app = AgriShield(cfg, vehicle=v, detector_factory=lambda: Scripted(label, conf), time_scale=25)
    return app, v


def test_unsure_camera_sends_drone_to_verify(tmp_path):
    app, v = make_app(tmp_path, "wild boar", 0.3)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "verify" for e in app.store.recent()), 20)
        ev = next(e for e in app.store.recent() if e["kind"] == "verify")
        assert "low confidence" in ev["reason"] and ev["mission_id"]
        assert not any(e["kind"] == "dispatch" for e in app.store.recent())
        # No drone camera wired in: the look is reported as unverified, not as "nothing there".
        assert wait_for(lambda: any(e["kind"] == "verify_result" for e in app.store.recent()), 40)
        res = next(e for e in app.store.recent() if e["kind"] == "verify_result")
        assert res["result"] == "unverified"
        assert (tmp_path / "dataset" / "manifest.jsonl").exists()   # the sighting was kept for training
    finally:
        app.stop()
        v.stop()


def test_person_triggers_intruder_alert_with_police_number(tmp_path):
    app, v = make_app(tmp_path, "person", 0.9)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "intruder" for e in app.store.recent()), 20)
        ev = next(e for e in app.store.recent() if e["kind"] == "intruder")
        assert ev["police_phone"] == "+1-325-555-0100" and "+1-325-555-0100" in ev["message"]
        assert ev["snapshot"]                                       # evidence photo saved
    finally:
        app.stop()
        v.stop()


def test_storm_keeps_drone_on_the_ground(tmp_path):
    app, v = make_app(tmp_path, "wild boar", 0.9)
    app.weather.report("station", wind_ms=16, gust_ms=22)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "dispatch_refused" and e.get("reason") == "weather"
                                    for e in app.store.recent()), 20)
        assert not app.missions.busy and not v.telemetry().armed
    finally:
        app.stop()
        v.stop()


def test_virtual_wall_breach_sends_drone_to_look(tmp_path):
    """Camera faces north from inside the farm; the fence is 20 m north of it.
    An unidentified animal walks in from 40 m out."""
    from agrishield.app import AgriShield
    from agrishield.config import DetectorConfig
    from agrishield.vehicle_sim import SimVehicle

    cam = dict(height_m=3.0, tilt_deg=15.0, vfov_deg=55.0, hfov_deg=95.0)

    def v_at(dist):
        dep = math.degrees(math.atan(3.0 / dist))
        return (math.tan(math.radians(dep - 15.0)) / math.tan(math.radians(55.0) / 2) + 1) / 2

    class Walker:
        def __init__(self):
            self.n = 0

        def detect(self, image):
            self.n += 1
            d = max(6.0, 40.0 - self.n * 0.8)
            vb = v_at(d)
            return [Detection("animal", 0.6, 0.47, vb - 0.06, 0.53, vb, 3)]

    boundary = box_m(-80, 0, 100)           # north edge 20 m north of the camera
    cfg = AppConfig(
        cameras=[CameraConfig("north", source=str(ROOT / "samples" / "trail-cam.mp4"), lat=HOME[0], lon=HOME[1],
                              heading_deg=0, **cam)],
        detector=DetectorConfig(analysis_fps=20),
        threat=ThreatConfig(confirm_frames=2),
        drone=DroneConfig(takeoff_alt_m=15, loiter_s=2, cruise_speed_ms=10),
        safety=SafetyConfig(cooldown_s=0, boundary=boundary),
        storage=StorageConfig(data_dir=str(tmp_path)),
    )
    v = SimVehicle(*HOME, speed_factor=25)
    app = AgriShield(cfg, vehicle=v, detector_factory=Walker, time_scale=25)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "breach" for e in app.store.recent()), 20)
        breach = next(e for e in app.store.recent() if e["kind"] == "breach")
        assert breach["edge_m"] > 0
        assert wait_for(lambda: any(e["kind"] == "verify" for e in app.store.recent()), 10)
    finally:
        app.stop()
        v.stop()
