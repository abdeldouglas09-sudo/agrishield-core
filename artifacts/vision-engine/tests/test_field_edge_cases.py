"""Field edge cases for the single-drone v1: telemetry loss, camera drop / freeze,
low-battery RTL and geofence / livestock limits.

The failsafe monitor is driven tick by tick against a scripted vehicle (no
threads, no sleeps), so every case is deterministic and fast. Camera cases use
a scripted OpenCV capture.
"""

from __future__ import annotations

import time

import numpy as np
import pytest

from agrishield import camera as camera_mod
from agrishield.autonomy.behavior_texas import Sighting
from agrishield.autonomy.brain import ExplainLog, TacticalBrain
from agrishield.autonomy.config import AutonomyConfig, TexasConfig
from agrishield.autonomy.tactics import HabituationStore
from agrishield.camera import CameraReader
from agrishield.config import SafetyConfig
from agrishield.failsafe import FailsafeMonitor, check, target_violation
from agrishield.fleet.geometry import LocalFrame, dist
from agrishield.geo import destination
from agrishield.resilience import Resilience
from agrishield.vehicle import Telemetry

HOME = (31.46, -100.44)


# ── A vehicle we fully control ────────────────────────────────────────────────

class ScriptedVehicle:
    """Just what FailsafeMonitor uses: telemetry(), link_health(), set_mode()."""

    kind = "scripted"

    def __init__(self, **t):
        base = dict(connected=True, link_ok=True, lat=HOME[0], lon=HOME[1], rel_alt_m=25.0, battery_pct=80.0,
                    armed=True, mode="GUIDED", home_lat=HOME[0], home_lon=HOME[1], gps_fix=3, gps_sats=14)
        base.update(t)
        self.t = Telemetry(**base)
        self.commands: list[str] = []
        self.refuse = False

    def telemetry(self) -> Telemetry:
        return self.t

    def link_health(self) -> dict:
        return {"connected": self.t.connected}

    def set_mode(self, mode: str) -> bool:
        self.commands.append(mode)
        if self.refuse:
            return False
        self.t.mode = mode
        return True


class Clock:
    def __init__(self, monkeypatch):
        self.now = 1000.0
        monkeypatch.setattr("agrishield.failsafe.time.monotonic", lambda: self.now)

    def advance(self, s: float) -> None:
        self.now += s


def monitor(v, *, mission=False, **safety) -> tuple[FailsafeMonitor, list]:
    events: list = []
    s = SafetyConfig(**{"link_loss_s": 10, **safety})
    return FailsafeMonitor(v, s, 10, events.append, mission_active=lambda: mission), events


def kinds(events) -> list[tuple[str, str]]:
    return [(e.kind, e.action) for e in events]


# ── Telemetry / signal loss ───────────────────────────────────────────────────

def test_short_telemetry_blip_is_not_a_link_loss(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle()
    mon, events = monitor(v)
    v.t.connected = False
    for _ in range(9):           # 9 s without heartbeats, limit is 10 s
        mon.evaluate()
        clk.advance(1)
    v.t.connected = True
    mon.evaluate()
    assert events == [] and v.commands == []


def test_link_loss_never_sends_commands_into_the_void_and_rtls_once_on_restore(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle()
    mon, events = monitor(v)
    v.t.connected = False
    for _ in range(30):
        mon.evaluate()
        clk.advance(1)
    assert kinds(events) == [("link_loss", "none")]      # ArduPilot's own FS_GCS owns this phase
    assert v.commands == []
    v.t.connected = True                                  # drone still parked in GUIDED, no mission
    mon.evaluate()
    mon.evaluate()
    assert ("link_restored", "rtl") in kinds(events)
    assert v.commands == ["RTL"]                          # exactly once


def test_link_restored_while_the_pilot_flies_sends_nothing(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle()
    mon, events = monitor(v)
    v.t.connected = False
    for _ in range(12):
        mon.evaluate()
        clk.advance(1)
    v.t.connected, v.t.mode = True, "LOITER"              # RC switch flipped during the outage
    mon.evaluate()
    assert ("link_restored", "none") in kinds(events)
    assert ("pilot_override", "none") in kinds(events)
    assert v.commands == []


def test_link_restored_during_a_mission_is_left_to_the_mission(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle()
    mon, events = monitor(v, mission=True)
    v.t.connected = False
    for _ in range(12):
        mon.evaluate()
        clk.advance(1)
    v.t.connected = True
    mon.evaluate()
    assert ("link_restored", "none") in kinds(events) and v.commands == []


def test_link_back_with_a_critical_battery_lands_instead_of_flying_home(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle()
    mon, events = monitor(v)
    v.t.connected = False
    for _ in range(12):
        mon.evaluate()
        clk.advance(1)
    v.t.connected, v.t.mode, v.t.battery_pct = True, "RTL", 12.0   # autopilot RTL'd, pack drained meanwhile
    mon.evaluate()
    assert ("critical_battery", "land") in kinds(events)
    assert v.commands == ["LAND"]


def test_link_loss_on_the_ground_does_not_command_a_disarmed_drone(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle(armed=False, rel_alt_m=0.0, mode="STABILIZE")
    mon, events = monitor(v)
    v.t.connected = False
    for _ in range(12):
        mon.evaluate()
        clk.advance(1)
    v.t.connected = True
    mon.evaluate()
    assert v.commands == []
    assert ("link_restored", "none") in kinds(events)


def test_refused_rtl_tells_the_pilot_to_take_over(monkeypatch):
    Clock(monkeypatch)
    v = ScriptedVehicle(battery_pct=25.0)
    v.refuse = True
    mon, events = monitor(v)
    mon.evaluate()
    assert ("low_battery", "rtl") in kinds(events)
    assert ("command_refused", "none") in kinds(events)


def test_flapping_link_blocks_launch_and_brings_the_drone_home():
    s = SafetyConfig(link_flap_count=3)
    r = Resilience(s)
    t0 = 1000.0
    on = Telemetry(connected=True, armed=True, lat=HOME[0], lon=HOME[1], rel_alt_m=20, battery_pct=80)
    off = Telemetry(connected=False)
    for i in range(3):
        r.update(on, None, t0 + i * 10)
        r.update(off, None, t0 + i * 10 + 5)
    r.update(on, None, t0 + 40)
    assert r.link_state == "flapping"
    assert r.launch_blockers()
    d = check(on, HOME, s, 10, 0.1, resilience=r)
    assert d is not None and d.action == "rtl"


# ── Low battery ───────────────────────────────────────────────────────────────

def test_low_battery_rtl_fires_once_not_every_second(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle(battery_pct=29.0)
    mon, events = monitor(v)
    for _ in range(5):
        mon.evaluate()
        clk.advance(1)
    assert kinds(events).count(("low_battery", "rtl")) == 1
    assert v.commands == ["RTL"]


def test_battery_dropping_to_critical_during_rtl_switches_to_land(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle(battery_pct=29.0)
    mon, events = monitor(v)
    mon.evaluate()
    assert v.t.mode == "RTL"
    v.t.battery_pct = 14.0       # heavy headwind home: below land_battery_pct (15)
    clk.advance(1)
    mon.evaluate()
    assert v.commands == ["RTL", "LAND"]
    assert ("critical_battery", "land") in kinds(events)


def test_far_drone_returns_earlier_than_a_near_one():
    # Same pack (26 %), same drain (20 %/min: hot day, headwind). Near home the
    # fixed 20 % floor is fine; 450 m out the flight home itself needs more.
    s = SafetyConfig(rtl_battery_pct=20, land_battery_pct=10)
    near = Telemetry(connected=True, armed=True, lat=HOME[0], lon=HOME[1], rel_alt_m=25, battery_pct=26)
    far_ll = destination(*HOME, 90, 450)
    far = Telemetry(connected=True, armed=True, lat=far_ll[0], lon=far_ll[1], rel_alt_m=25, battery_pct=26)
    drain = 20.0 / 60
    assert check(near, HOME, s, 8, drain) is None
    d = check(far, HOME, s, 8, drain)
    assert d is not None and d.kind == "low_battery" and d.action == "rtl"


def test_no_battery_reading_still_enforces_the_geofence(monkeypatch):
    Clock(monkeypatch)
    lat, lon = destination(*HOME, 0, 700)
    v = ScriptedVehicle(battery_pct=None, lat=lat, lon=lon)
    mon, events = monitor(v, max_distance_m=500, fence_margin_m=50)
    mon.evaluate()
    assert kinds(events) == [("geofence", "rtl")] and v.commands == ["RTL"]


def test_disarm_resets_the_latch_so_the_next_flight_is_protected_again(monkeypatch):
    clk = Clock(monkeypatch)
    v = ScriptedVehicle(battery_pct=29.0)
    mon, events = monitor(v)
    mon.evaluate()
    v.t.armed, v.t.mode = False, "STABILIZE"     # landed, battery swapped... badly
    clk.advance(1)
    mon.evaluate()
    v.t.armed, v.t.mode = True, "GUIDED"
    clk.advance(1)
    mon.evaluate()
    assert kinds(events).count(("low_battery", "rtl")) == 2


# ── Geofence ──────────────────────────────────────────────────────────────────

FARM = [list(destination(*HOME, b, 300)) for b in (45, 135, 225, 315)]   # ~420 m square around home


def test_altitude_ceiling_breach_returns_home(monkeypatch):
    Clock(monkeypatch)
    v = ScriptedVehicle(rel_alt_m=130.0)
    mon, events = monitor(v, max_alt_m=120)
    mon.evaluate()
    assert ("geofence", "rtl") in kinds(events)


def test_farm_boundary_allows_the_push_margin_but_not_more(monkeypatch):
    Clock(monkeypatch)
    s = dict(boundary=FARM, boundary_margin_m=100, max_distance_m=2000)
    edge_n = destination(*HOME, 0, 212)                    # north edge of the square
    inside_margin = destination(*edge_n, 0, 60)
    v = ScriptedVehicle(lat=inside_margin[0], lon=inside_margin[1])
    mon, events = monitor(v, **s)
    mon.evaluate()
    assert events == []                                    # pushing hogs just past the fence is allowed
    beyond = destination(*edge_n, 0, 180)
    v.t.lat, v.t.lon = beyond
    mon.evaluate()
    assert ("geofence", "rtl") in kinds(events)


def test_targets_outside_the_farm_or_too_high_are_refused():
    s = SafetyConfig(boundary=FARM, boundary_margin_m=100, max_distance_m=2000, max_alt_m=120)
    far = destination(*HOME, 0, 600)
    assert "خارج حدود المزرعة" in target_violation(*far, 30, HOME, s)
    assert target_violation(*HOME, 150, HOME, s)
    assert target_violation(*destination(*HOME, 0, 100), 30, HOME, s) == ""


# ── Livestock safety ──────────────────────────────────────────────────────────

def test_drone_slot_is_never_inside_a_livestock_buffer():
    frame = LocalFrame(*HOME)
    cfg = AutonomyConfig(enabled=True, texas=TexasConfig(seed=1, cattle_buffer_m=40))
    b = TacticalBrain(cfg, frame=frame, boundary_xy=[], protected_xy=[], gate=0.5, log=ExplainLog(),
                      habituation=HabituationStore(None))
    herd = (100.0, 100.0)
    behind = (100.0, 75.0)
    # A cow standing exactly where the drone wants to be, and a horse nearby.
    b.observe([Sighting("cow", *frame.to_latlon(*behind), 0, 0.9),
               Sighting("horse", *frame.to_latlon(120.0, 70.0), 0, 0.9)], 0)
    q = b.safe_point(behind, herd, 25.0, 0.0)
    assert q is not None
    assert all(dist(q, buf.xy) >= buf.radius_m for buf in b.buffers)


# ── Camera drop / freeze ──────────────────────────────────────────────────────

class ScriptedCapture:
    """cv2.VideoCapture stand-in: plays `frames` (None = read failure)."""

    def __init__(self, frames):
        self.frames = list(frames)

    def isOpened(self):
        return True

    def read(self):
        time.sleep(0.005)
        if not self.frames:
            return True, self.last          # keeps repeating the last picture
        f = self.frames.pop(0)
        if f is None:
            return False, None
        self.last = f
        return True, f

    def set(self, *a):
        return True

    def get(self, *a):
        return 0.0

    def release(self):
        pass


def _img(seed: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 255, (48, 64, 3), dtype=np.uint8)


def _wait(pred, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_frozen_picture_is_not_served_as_live_and_forces_a_reconnect(monkeypatch):
    opened = []

    def fake_open(self):
        opened.append(1)
        return ScriptedCapture([_img(i) for i in range(5)])   # 5 live frames, then the same one forever

    monkeypatch.setattr(CameraReader, "_open", fake_open)
    r = CameraReader("cam", "rtsp://x/stream", freeze_timeout_s=0.4, max_backoff_s=0.1)
    r.start()
    try:
        assert _wait(lambda: r.latest() is not None and r.latest().index >= 5)
        idx = r.latest().index
        time.sleep(0.2)
        assert r.latest().index == idx              # repeats are not new frames
        assert r.latest(max_age_s=0.15) is None     # so the frozen picture goes stale
        assert _wait(lambda: r.freezes >= 1 and len(opened) >= 2)
        assert r.reconnects >= 1
        st = r.status()
        assert st["freezes"] >= 1 and "frozen_s" in st
    finally:
        r.stop()


def test_changing_picture_never_counts_as_frozen(monkeypatch):
    monkeypatch.setattr(CameraReader, "_open", lambda self: ScriptedCapture([_img(i) for i in range(400)]))
    r = CameraReader("cam", "rtsp://x/stream", freeze_timeout_s=0.3)
    r.start()
    try:
        assert _wait(lambda: r.latest() is not None and r.latest().index > 100)
        assert r.freezes == 0 and r.frozen_s < 0.3
    finally:
        r.stop()


def test_video_files_are_never_frozen_even_on_a_still_image(monkeypatch):
    still = _img(1)
    monkeypatch.setattr(CameraReader, "_open", lambda self: ScriptedCapture([still] * 200))
    r = CameraReader("cam", "samples/still.jpg", freeze_timeout_s=0.1)
    assert r.backend == "file"
    r.start()
    try:
        assert _wait(lambda: r.latest() is not None and r.latest().index > 50)
        assert r.freezes == 0
    finally:
        r.stop()


def test_camera_drop_mid_stream_reconnects_with_backoff(monkeypatch):
    calls = []

    def fake_open(self):
        calls.append(time.monotonic())
        # first link: 3 frames then read failures (camera unplugged)
        return ScriptedCapture([_img(len(calls) * 10 + i) for i in range(3)] + [None] * 1000)

    monkeypatch.setattr(CameraReader, "_open", fake_open)
    r = CameraReader("cam", "rtsp://x/stream", stall_timeout_s=0.2, max_backoff_s=0.2)
    r.start()
    try:
        assert _wait(lambda: len(calls) >= 3, 8)
        assert r.reconnects >= 2
    finally:
        r.stop()


def test_camera_link_changes_are_logged(monkeypatch, tmp_path):
    from agrishield import jsonlog
    jsonlog.configure(tmp_path / "logs")
    monkeypatch.setattr(CameraReader, "_open", lambda self: ScriptedCapture([_img(1)] + [None] * 1000))
    r = CameraReader("cam", "rtsp://u:pw@x/stream", stall_timeout_s=0.1, max_backoff_s=0.1)
    r.start()
    try:
        assert _wait(lambda: r.reconnects >= 1)
    finally:
        r.stop()
    jsonlog.flush()
    rows = [x for x in jsonlog.read(tmp_path / "logs", "vision", 200) if x["event"] == "camera_link"]
    assert {x["state"] for x in rows} >= {"connected", "disconnected"}
    assert all("pw@" not in (x.get("source") or "") for x in rows)


def test_reader_module_default_freeze_timeout_is_sane():
    assert 5 <= camera_mod.FREEZE_TIMEOUT_S <= 60
