"""Autonomous pursuit, the flight wrapper's guardrails, the knowledge base and
the structured logs. Everything runs in simulation (SimVehicle, or the mock
ArduCopter over real MAVLink); no model, no hardware.
"""

from __future__ import annotations

import logging
import socket
import time
from pathlib import Path

import pytest

from agrishield import jsonlog
from agrishield.autonomy.config import AutonomyConfig
from agrishield.autonomy.pursuit import Observation, Pursuit
from agrishield.autonomy.sim import farm, run_scenario
from agrishield.autonomy.states import DroneState, of_mission
from agrishield.config import (AppConfig, CameraConfig, ConfigError, DetectorConfig, DroneConfig, SafetyConfig,
                               StorageConfig, ThreatConfig, WatchClass, validate)
from agrishield.detector import Detection
from agrishield.failsafe import target_violation
from agrishield.fleet.geometry import LocalFrame
from agrishield.geo import haversine_m
from agrishield.knowledge import Advisor, Context, KnowledgeBase, KnowledgeError, ingest
from agrishield.knowledge.advisor import load_rules
from agrishield.knowledge.store import BUILTIN_DIR, parse_document
from agrishield.mission import MissionRunner, MissionTarget
from agrishield.vehicle_guard import GuardedVehicle
from agrishield.vehicle_sim import SimVehicle

HOME = (31.46, -100.44)
ROOT = Path(__file__).resolve().parent.parent
F = LocalFrame(*HOME)


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def xy(x, y):
    return F.to_latlon(x, y)


# ── The state machine (pure) ─────────────────────────────────────────────────

def make_pursuit(**kw):
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    cfg = AutonomyConfig(enabled=True, protected_zones=crops, **kw)
    return Pursuit(cfg, home=HOME, boundary=boundary, max_alt_m=safety.max_alt_m,
                   fence_violation=lambda la, lo, al: target_violation(la, lo, al, HOME, safety), now=0.0)


def test_intercept_then_verify_then_deterrence():
    p = make_pursuit(track_confirm_s=6)
    p.observe(Observation(*xy(150, 150), seen_at=0.0, confidence=0.8))
    c = p.step(0.0, HOME)
    assert c.phase == "autonomous_intercept" and c.goto is not None
    assert c.goto[2] == 30.0                                     # intercept altitude
    # The intercept point is the driver slot, on the crop side of the herd.
    assert haversine_m(c.goto[0], c.goto[1], *HOME) < haversine_m(*xy(150, 150), *HOME)
    near = xy(140, 130)
    p.observe(Observation(*xy(150, 150), seen_at=1.0))
    assert p.step(1.0, near).phase == "target_verify"
    p.observe(Observation(*xy(150, 150), seen_at=6.0))
    assert p.step(6.5, near).phase == "target_verify"
    p.observe(Observation(*xy(150, 150), seen_at=7.0))
    c = p.step(7.5, near)
    assert c.phase == "deterrence" and c.goto[2] == 18.0
    assert [ph for _, ph in p.state.history] == ["autonomous_intercept", "target_verify", "deterrence"]


def test_altitude_is_clamped_to_the_floor_and_ceiling():
    p = make_pursuit(min_alt_m=15, deter_alt_m=15, intercept_alt_m=30)
    p.max_alt_m = 25.0
    p.observe(Observation(*xy(150, 150), seen_at=0.0))
    assert p.step(0.0, HOME).goto[2] == 25.0                     # 30 clamped to the 25 m ceiling
    p.cfg.deter_alt_m = 5.0                                      # a bad value never goes below the floor
    assert p._alt(5.0) == 15.0


def test_never_flies_outside_the_geofence_to_chase():
    p = make_pursuit()
    p.herd_out = lambda lat, lon: False          # pretend it is still to be pushed
    # 180 m north of the 250 m boundary: the driver slot is past the 150 m margin.
    p.observe(Observation(*xy(0, 430), seen_at=0.0))
    c = p.step(0.0, xy(0, 200))
    assert c.goto is None and p.state.fence_holds >= 1 and not c.done


def test_lost_target_searches_then_gives_up():
    p = make_pursuit(lost_after_s=10, search_s=20)
    p.observe(Observation(*xy(100, 100), seen_at=0.0))
    p.step(0.0, HOME)
    c = p.step(11.0, HOME)
    assert c.phase == "search" and c.goto is not None and not c.done
    c = p.step(40.0, HOME)
    assert c.done == "lost"


def test_herd_out_of_the_farm_ends_the_pursuit():
    p = make_pursuit()
    p.observe(Observation(*xy(0, 330), seen_at=0.0))            # 80 m beyond the 250 m boundary
    assert p.step(0.0, HOME).done == "pushed_out"


def test_implausible_jump_is_ignored():
    p = make_pursuit(max_target_jump_m=100)
    assert p.observe(Observation(*xy(100, 100), seen_at=0.0))
    assert not p.observe(Observation(*xy(-200, -200), seen_at=2.0))
    assert p.state.rejected_jumps == 1


def test_knowledge_tuning_is_bounded():
    p = make_pursuit(track_confirm_s=6, search_radius_m=25)
    out = p.tune(track_confirm_scale=10, search_radius_scale=0.1)
    assert out == {"track_confirm_s": 12.0, "search_radius_m": 25.0}


def test_state_vocabulary():
    assert of_mission("deterrence") is DroneState.DETERRENCE
    assert of_mission("transit") is DroneState.AUTONOMOUS_INTERCEPT
    assert of_mission("deterrence", rc_override=True) is DroneState.MANUAL_OVERRIDE
    assert of_mission(None) is DroneState.IDLE


# ── End to end in simulation ─────────────────────────────────────────────────

def test_night_hog_thermal_confirmed_pushed_out_and_drone_lands(tmp_path):
    jsonlog.configure(tmp_path / "logs")
    res = run_scenario(night=True, time_scale=25, advisor=Advisor(), hour=22, timeout_s=90)
    assert res.confirmed_by == "thermal"
    assert [p[1] for p in res.phases][:3] == ["autonomous_intercept", "target_verify", "deterrence"]
    assert res.outcome == "pushed_out" and not res.herd_inside
    assert res.landed
    assert res.advice and "sounder" in res.advice["rules"] and "night-window" in res.advice["rules"]
    jsonlog.flush()
    dec = jsonlog.read(tmp_path / "logs", "decision", 500)
    assert any(r["event"] == "transition" and r["to"] == "deterrence" for r in dec)
    assert any(r["event"] == "rag_advice" for r in dec)
    assert any(r["event"] == "source_switch" for r in jsonlog.read(tmp_path / "logs", "vision", 500))
    assert any(r["event"] == "command" and r["cmd"] == "goto" for r in jsonlog.read(tmp_path / "logs", "mavlink", 500))


def test_pilot_takeover_stops_the_pursuit_immediately():
    res = run_scenario(night=False, time_scale=25, takeover_after_s=12, timeout_s=60)
    assert res.confirmed_by == "optical"
    assert res.final_state == "cancelled"
    assert "deterrence" not in [p[1] for p in res.phases]


def test_pursuit_over_mavlink_against_the_mock_autopilot():
    from agrishield.mock_autopilot import FakeAutopilot
    from agrishield.vehicle_mavlink import MavlinkVehicle

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    v = MavlinkVehicle(f"udpin:127.0.0.1:{port}", 57600)
    ap = FakeAutopilot(port, home=HOME, speed_factor=25, battery=95)
    v.start()
    ap.start()
    try:
        res = run_scenario(vehicle=v, night=True, time_scale=25, timeout_s=120)
        assert res.outcome == "pushed_out", res.summary()
        assert "deterrence" in [p[1] for p in res.phases]
        assert not ap.armed
    finally:
        ap.stop()
        v.stop()


def test_patrol_is_retasked_to_pursue_without_landing():
    boundary, _ = farm(HOME)
    safety = SafetyConfig(boundary=boundary, cooldown_s=0, max_distance_m=600)
    auto = AutonomyConfig(enabled=True, patrol_points=[list(xy(-200, -200)), list(xy(200, -200))])
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    r = MissionRunner(GuardedVehicle(v, safety), DroneConfig(takeoff_alt_m=20), safety, time_scale=25,
                      autonomy=auto)
    try:
        ok, _, m = r.request(MissionTarget(*xy(-200, -200), "patrol", "patrol", mode="patrol"), manual=True)
        assert ok
        assert wait_for(lambda: m.state == "patrol", 20)
        ok, why, same = r.request(MissionTarget(*xy(100, 150), "hog", "cam", confidence=0.8, mode="pursue"))
        assert ok and same is m and "أُعيد" in why
        assert wait_for(lambda: m.state == "autonomous_intercept", 10)
        assert v.telemetry().armed                                # no landing between patrol and pursuit
        assert [p[1] for p in m.phases][:2] == ["patrol", "autonomous_intercept"]
    finally:
        r.stop()
        v.stop()


def test_pursue_needs_autonomy_enabled():
    v = SimVehicle(*HOME)
    r = MissionRunner(v, DroneConfig(), SafetyConfig())
    ok, why, _ = r.request(MissionTarget(*xy(50, 50), "hog", "cam", mode="pursue"))
    assert not ok and "autonomy" in why


# ── Flight wrapper guardrails ────────────────────────────────────────────────

def test_guard_refuses_unsafe_commands_and_clamps(tmp_path):
    jsonlog.configure(tmp_path / "glogs")
    boundary, _ = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=50, min_alt_m=12, max_alt_m=60, max_speed_ms=12)
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    g = GuardedVehicle(v, safety)
    try:
        assert g.set_mode("GUIDED") and g.arm() and g.takeoff(5)
        assert wait_for(lambda: v.telemetry().rel_alt_m > 11.5, 10)      # takeoff clamped up to the 12 m floor
        assert not g.goto(*xy(0, 400), 20)                                # 150 m outside the farm: refused
        assert g.goto(*xy(50, 50), 500)                                   # accepted, altitude clamped to 60
        assert wait_for(lambda: v.telemetry().rel_alt_m > 50, 15)
        g.set_speed(40)
        assert v._speed == 12
        v.pilot_set_mode("LOITER")                                        # ELRS switch: pilot has it
        g.telemetry()
        assert not g.goto(*xy(10, 10), 20) and not g.set_mode("GUIDED") and not g.rtl()
        assert g.rejected >= 4
        jsonlog.flush()
        recs = jsonlog.read(tmp_path / "glogs", "mavlink", 200)
        assert any(r["event"] == "rejected" and "RC override" in r["reason"] for r in recs)
        assert any(r["event"] == "pilot_override" for r in recs)
    finally:
        v.stop()


# ── Knowledge base ───────────────────────────────────────────────────────────

def test_builtin_knowledge_is_complete_and_cited():
    kb = KnowledgeBase()
    assert kb.errors == []
    st = kb.stats()
    assert st["documents"] >= 7 and st["chunks"] >= 15
    for c in kb.chunks:
        assert c.cited(), c.key
        assert all(s.url.startswith("https://") for s in c.sources), c.key
    rules = load_rules(BUILTIN_DIR / "rules.yaml", set(kb.sources()))
    assert len(rules) >= 8


def test_retrieval_finds_the_right_passages():
    kb = KnowledgeBase()
    top = kb.search("drought hogs concentrate at water", k=1)[0].chunk
    assert top.doc_id == "heat-water"
    top = kb.search("do frightening devices or scare deterrents work", k=1)[0].chunk
    assert top.doc_id == "management"
    top = kb.search("thermal drone detection under canopy afternoon", k=1)[0].chunk
    assert top.doc_id == "drone"


def test_advice_from_context():
    adv = Advisor().advise(Context(group_size=6, hour=13, temp_c=35, thermal_confirmed=True, visits_7d=4))
    assert {"sounder", "midday-heat-unusual", "thermal-afternoon", "repeat-visits"} <= set(adv.rules)
    assert adv.priority == "high" and adv.expect_more
    assert adv.tuning == {"track_confirm_scale": 1.5, "search_radius_scale": 1.5}
    assert all(c["url"] for c in adv.citations) and adv.passages
    lone = Advisor().advise(Context(group_size=1, hour=23))
    assert "lone-hog" in lone.rules and "sounder" not in lone.rules


def test_rules_cannot_touch_safety(tmp_path):
    bad = tmp_path / "rules.yaml"
    bad.write_text("- id: x\n  when: {}\n  then: {max_alt_m: 5, cite: [b6149]}\n", encoding="utf-8")
    with pytest.raises(KnowledgeError, match="not allowed"):
        load_rules(bad, {"b6149"})
    bad.write_text("- id: y\n  when: {}\n  then: {advice: hi}\n", encoding="utf-8")
    with pytest.raises(KnowledgeError, match="cite"):
        load_rules(bad, {"b6149"})


def test_ingest_requires_a_source_and_is_searchable(tmp_path):
    note = tmp_path / "north-pasture.txt"
    note.write_text("Sounder of about 9 hogs crosses the north creek crossing every night around 2 am.", "utf-8")
    with pytest.raises(KnowledgeError, match="source"):
        ingest(note, tmp_path / "kb")
    out = ingest(note, tmp_path / "kb", source_title="Owner field notes, Dec 2026", topics=["local"])
    assert parse_document(out.read_text("utf-8"))
    kb = KnowledgeBase([tmp_path / "kb"])
    assert kb.search("creek crossing", k=1)[0].chunk.doc_id == "north-pasture"


def test_unknown_citation_is_rejected():
    with pytest.raises(KnowledgeError, match="unknown source"):
        parse_document("---\nid: a\ntitle: t\nsources:\n  - {id: s1, title: x}\n---\n## h\nfact [s2]\n")


# ── Structured logs ──────────────────────────────────────────────────────────

def test_errors_are_logged_with_stack_traces(tmp_path):
    jsonlog.configure(tmp_path / "elogs")
    try:
        raise ValueError("boom")
    except ValueError:
        logging.getLogger("agrishield.test").exception("something failed")
    jsonlog.flush()
    rec = jsonlog.read(tmp_path / "elogs", "errors")[-1]
    assert rec["exc_type"] == "ValueError" and "boom" in rec["trace"] and rec["func"]


# ── Whole app: a confirmed hog engages on its own ────────────────────────────

class ConfidentHog:
    def __init__(self):
        self.n = 0

    def detect(self, image):
        self.n += 1
        return [Detection("wild boar", 0.85, 0.45, 0.6, 0.55, 0.8, 7)]


def test_app_engages_autonomously_and_explains_why(tmp_path):
    from agrishield.app import AgriShield

    boundary, crops = farm(HOME)
    cfg = AppConfig(
        simulation=True,
        cameras=[CameraConfig("optical", sim_source=str(ROOT / "samples" / "trail-cam.mp4"), lat=HOME[0],
                              lon=HOME[1], heading_deg=0)],
        watch=[WatchClass("wild boar", "خنزير بري", dispatch=True, response="herd")],
        detector=DetectorConfig(analysis_fps=10),
        threat=ThreatConfig(confirm_frames=2),
        drone=DroneConfig(takeoff_alt_m=20, cruise_speed_ms=10),
        safety=SafetyConfig(cooldown_s=0, boundary=boundary),
        autonomy=AutonomyConfig(enabled=True, protected_zones=crops, track_radius_m=200, track_confirm_s=4,
                                max_engage_s=40),
        storage=StorageConfig(data_dir=str(tmp_path)),
    )
    validate(cfg)
    v = SimVehicle(*HOME, speed_factor=25)
    app = AgriShield(cfg, vehicle=v, detector_factory=ConfidentHog, time_scale=25)
    app.start()
    try:
        assert wait_for(lambda: any(e["kind"] == "dispatch" and e.get("autonomous") for e in app.store.recent()), 20)
        assert wait_for(lambda: any(e["kind"] == "knowledge" for e in app.store.recent()), 10)
        assert wait_for(lambda: any(e.get("state") == "deterrence" for e in app.store.recent()), 30)
        assert app.status()["missions"]["autonomy"] is True
        assert wait_for(lambda: any(e.get("state") == "completed" for e in app.store.recent()), 60)
        jsonlog.flush()
        dec = jsonlog.read(tmp_path / "logs", "decision", 1000)
        gate = next(r for r in dec if r["event"] == "engage_gate")
        assert gate["passed"] and gate["confidence"] == 0.85
        assert any(r["event"] == "rag_advice" for r in dec)
        assert jsonlog.read(tmp_path / "logs", "vision", 5)
    finally:
        app.stop()
        v.stop()


def test_autonomy_config_validation():
    cfg = AppConfig(cameras=[CameraConfig("a", source="0")], autonomy=AutonomyConfig(enabled=True, deter_alt_m=5))
    with pytest.raises(ConfigError, match="deter_alt_m"):
        validate(cfg)
    cfg.autonomy = AutonomyConfig(enabled=True, engage_min_conf=0.2)
    with pytest.raises(ConfigError, match="engage_min_conf"):
        validate(cfg)
