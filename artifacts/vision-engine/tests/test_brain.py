"""Tactical brain (autonomy/brain.py, behavior_texas.py, tactics.py), the
deterrence payload and the brain inside full simulated missions. No model,
no hardware."""

from __future__ import annotations

import math
import random

import pytest

from agrishield import jsonlog
from agrishield.autonomy.behavior_texas import (Motion, Sighting, SounderTracker, Terrain, choose_push,
                                                explain_classification, fit_motion, intercept_time, kind_of,
                                                predict_escape, rank)
from agrishield.autonomy.brain import ExplainLog, TacticalBrain
from agrishield.autonomy.config import AutonomyConfig, PayloadConfig, TexasConfig
from agrishield.autonomy.pursuit import Observation, Pursuit
from agrishield.autonomy.sim import farm, run_scenario
from agrishield.autonomy.tactics import TACTICS, HabituationStore, TacticSelector
from agrishield.config import SafetyConfig
from agrishield.failsafe import target_violation
from agrishield.fleet.geometry import LocalFrame, bearing, dist
from agrishield.geo import haversine_m
from agrishield.payload import Payload

HOME = (31.46, -100.44)
F = LocalFrame(*HOME)


def ll(x, y):
    return F.to_latlon(x, y)


def square(cx, cy, h):
    return [list(ll(cx - h, cy - h)), list(ll(cx + h, cy - h)), list(ll(cx + h, cy + h)), list(ll(cx - h, cy + h))]


# ── Behaviour maths ───────────────────────────────────────────────────────────

def test_fit_motion_and_intercept_time():
    track = [(t, 2.0 * t, -1.0 * t) for t in range(0, 11)]
    vx, vy = fit_motion(track, 12)
    assert vx == pytest.approx(2.0) and vy == pytest.approx(-1.0)
    # Target 100 m east moving north at 3 m/s, drone at origin flying 10 m/s.
    t = intercept_time((0, 0), 10.0, (100, 0), (0, 3))
    assert t is not None and math.hypot(100, 3 * t) == pytest.approx(10 * t, rel=1e-6)
    assert intercept_time((0, 0), 1.0, (100, 0), (5, 0)) is None   # faster than the drone, running away


def test_kind_of_vocabularies():
    assert kind_of("wild boar") == kind_of("feral_hog") == kind_of("piglet_sounder") == "hog"
    assert kind_of("cattle_livestock") == kind_of("horse") == "livestock"
    assert kind_of("dog_predator") == "dog" and kind_of("person") == "human" and kind_of("deer") == "other"


def test_tracker_groups_sounder_finds_lead_and_piglets():
    tr = SounderTracker(TexasConfig(), F)
    for t in range(6):   # a group of 4 walking north at 1 m/s; two small ones are piglets
        tr.update([Sighting("wild boar", *ll(0, t + 0), t, 0.8, size_m=1.2),
                   Sighting("wild boar", *ll(4, t + 6), t, 0.8, size_m=1.1),     # front-most adult
                   Sighting("wild boar", *ll(-3, t - 2), t, 0.7, size_m=0.4),
                   Sighting("wild boar", *ll(2, t + 9), t, 0.7, size_m=0.4)], t)  # piglet ahead: not the lead
    assert len(tr.sounders) == 1
    s = next(iter(tr.sounders.values()))
    m = tr.motion(s)
    assert m.speed_ms == pytest.approx(1.0, abs=0.05) and m.heading_deg == pytest.approx(0.0, abs=3)
    assert m.piglets == 2 and m.adults == 2
    assert m.lead is not None and m.lead[1] == pytest.approx(5 + 6, abs=0.5)
    assert 0.0 < m.cohesion <= 1.0
    # A second group 300 m away is a separate sounder.
    tr.update([Sighting("wild boar", *ll(300, 0), 7, 0.9)], 7)
    assert len(tr.sounders) == 2


def test_escape_prediction_bends_to_cover():
    boundary, _ = farm(HOME)
    bxy = [F.to_xy(*p) for p in boundary]
    terrain = Terrain(F, [{"kind": "brush", "name": "mesquite", "points": square(150, 0, 30)}], bxy)
    cfg = TexasConfig()
    path, why = predict_escape((0, 0), Motion(), (0, -50), terrain, cfg, disturbed=True)
    assert why["model"] == "flee_to_cover" and why["cover"] == "mesquite" and why["cover_inside_farm"]
    # Straight away from the drone would be due north (0°); cover pulls it east.
    assert 10 < bearing((0, 0), path[-1]) < 90
    path2, why2 = predict_escape((0, 0), Motion(1, 0, 1, 90), None, terrain, cfg, disturbed=False)
    assert why2["model"] == "constant_velocity" and path2[0] == pytest.approx((5, 0))


def test_push_unchanged_without_terrain_and_avoids_crops_with_it():
    boundary, _ = farm(HOME)
    bxy = [F.to_xy(*p) for p in boundary]
    bare = Terrain(F, [], bxy)
    assert choose_push((0, 100), 0.0, bare, [], [], 60).bearing_deg == 0.0
    # A crop strip due north of the herd: the push swings away from it.
    crop = {"kind": "crop", "name": "peanuts", "points": square(0, 180, 40), "value": 2.0}
    pc = choose_push((0, 100), 0.0, Terrain(F, [crop], bxy), [], [], 60)
    assert abs((pc.bearing_deg + 180) % 360 - 180) >= 20 and not any("peanuts" in r for r in pc.reasons)


def test_push_prefers_cover_outside_the_farm():
    boundary, _ = farm(HOME)
    bxy = [F.to_xy(*p) for p in boundary]
    creek = {"kind": "creek", "name": "Dry Creek", "points": [list(ll(320, -200)), list(ll(320, 200))]}
    pc = choose_push((150, 150), 0.0, Terrain(F, [creek], bxy), [], [], 90)
    assert any("Dry Creek" in r for r in pc.reasons)
    assert 30 <= pc.bearing_deg <= 120   # toward the creek (east), not straight north


def test_threat_ranking_big_group_near_crops_first():
    tx = TexasConfig()
    tr = SounderTracker(tx, F)
    crop = [F.to_xy(*p) for p in square(0, 0, 40)]
    tr.update([Sighting("wild boar", *ll(-200, -200), 0, 0.9)], 0)                            # lone boar, far
    tr.update([Sighting("wild boar", *ll(60 + i, 0), 0, 0.8) for i in range(0, 12, 2)], 0)     # 6 next to the crop
    motions = {s.id: tr.motion(s) for s in tr.sounders.values()}
    ranked = rank(list(tr.sounders.values()), motions, Terrain(F, [], []), [crop])
    assert ranked[0].size == 6 and ranked[0].distance_to_crops_m < 30
    assert ranked[0].score > ranked[1].score


def test_classification_explanations():
    v, c, why = explain_classification(Sighting("wild boar", *HOME, 0, 0.35, thermal=True, group=6), gate=0.5)
    assert v == "hog_sounder" and c == 0.5 and any("sounder" in w for w in why) and any("thermal" in w for w in why)
    v, _, why = explain_classification(Sighting("cattle", *HOME, 0, 0.9), gate=0.5)
    assert v == "livestock" and any("never chased" in w for w in why)


# ── Brain decisions ───────────────────────────────────────────────────────────

def make_brain(**tx):
    boundary, crops = farm(HOME)
    cfg = AutonomyConfig(enabled=True, protected_zones=crops, texas=TexasConfig(seed=1, **tx))
    return TacticalBrain(cfg, frame=F, boundary_xy=[F.to_xy(*p) for p in boundary],
                         protected_xy=[[F.to_xy(*p) for p in z] for z in crops], gate=0.5,
                         log=ExplainLog(), habituation=HabituationStore(None))


def test_brain_targets_switches_with_hysteresis_and_explains():
    b = make_brain()
    b.observe([Sighting("wild boar", *ll(-200, -200), 0, 0.6)], 0)
    first = b.target_id
    # A big sounder walks up to the crops: clearly worse, so the brain switches.
    changed = b.observe([Sighting("wild boar", *ll(130 + i, 70), 1, 0.9) for i in range(0, 16, 2)], 1)
    assert changed and b.target_id != first and b.target().size == 8
    kinds = {e["kind"] for e in b.log.since(0)}
    assert {"classify", "target"} <= kinds


def test_brain_buffers_livestock_and_moves_or_holds_the_slot():
    b = make_brain()
    herd = (100.0, 100.0)
    behind = (100.0, 75.0)   # push north, slot 25 m south
    b.observe([Sighting("cattle", *F.to_latlon(*behind), 0, 0.9)], 0)
    assert b.sensitive_near(herd)
    q = b.safe_point(behind, herd, 25.0, 0.0)
    assert q is not None and dist(q, behind) > 0 and all(dist(q, x.xy) > x.radius_m for x in b.buffers)
    # Cattle all around the herd: no safe slot, hold.
    b.observe([Sighting("cattle", *F.to_latlon(100 + 25 * math.sin(a), 100 + 25 * math.cos(a)), 0, 0.9)
               for a in [i * math.pi / 6 for i in range(12)]], 0)
    assert b.safe_point(behind, herd, 25.0, 0.0) is None and b.holds == 1
    assert any(e["kind"] == "safety" for e in b.log.since(0))


def test_pursuit_with_brain_leads_a_moving_herd():
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    p = Pursuit(AutonomyConfig(enabled=True, protected_zones=crops), home=HOME, boundary=boundary,
                max_alt_m=120, fence_violation=lambda a, b, c: target_violation(a, b, c, HOME, safety), now=0.0)
    for t in range(0, 11):   # walking east at 1.5 m/s
        p.observe(Observation(*ll(-150 + 1.5 * t, 150), seen_at=float(t), confidence=0.8))
    c = p.step(10.0, ll(-150, -150))
    assert c.phase == "autonomous_intercept" and c.goto is not None
    gx, _ = F.to_xy(c.goto[0], c.goto[1])
    assert p.brain.intercept["lead_m"] > 10
    assert gx > -150 + 15 + 5   # aimed ahead of where the herd is now


def test_pursuit_livestock_near_herd_keeps_drone_high():
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    p = Pursuit(AutonomyConfig(enabled=True, protected_zones=crops, track_confirm_s=0), home=HOME, boundary=boundary,
                max_alt_m=120, fence_violation=lambda a, b, c: target_violation(a, b, c, HOME, safety), now=0.0)
    herd = ll(150, 150)
    p.observe_scene([Sighting("wild boar", *herd, 0, 0.9), Sighting("horse", *ll(190, 150), 0, 0.9)], 0.0)
    p.step(0.0, ll(140, 140))
    c = p.step(1.0, ll(140, 140))
    assert c.phase == "deterrence" and c.goto[2] >= 25.0          # track altitude, not the 18 m push
    assert c.tactic and not TACTICS[c.tactic].low and not TACTICS[c.tactic].needs_sound


# ── Anti-habituation ──────────────────────────────────────────────────────────

def test_tactics_without_payload_are_flight_only():
    sel = TacticSelector(TexasConfig(seed=2), PayloadConfig(), HabituationStore(None))
    names = {t.name for t in sel.available(sensitive_nearby=False)}
    assert names == {"approach_behind", "flank_weave", "low_flank"}
    full = TacticSelector(TexasConfig(seed=2), PayloadConfig(light_relay=5, sound_servo=9), HabituationStore(None))
    assert len(full.available(sensitive_nearby=False)) == len(TACTICS)
    assert all(not t.low and not t.needs_sound for t in full.available(sensitive_nearby=True))


def test_no_reaction_escalates_and_never_repeats_the_failed_tactic(tmp_path):
    store = HabituationStore(tmp_path / "hab.json")
    sel = TacticSelector(TexasConfig(seed=3, no_response_s=20), PayloadConfig(light_relay=5, sound_servo=9), store)
    t, _ = sel.first(1e9, (0, 0), sensitive_nearby=False, mission_t=0)
    assert t.name == "approach_behind"
    seen = [t.name]
    for k in range(1, 6):   # the herd never moves
        t, why = sel.update(21.0 * k, 1e9, (0, 0), 0.0, 0.0, sensitive_nearby=False)
        assert why and "no reaction" in why and t.name != seen[-1]
        assert t.level >= 0
        seen.append(t.name)
    assert len(set(seen)) >= 4
    assert store.effectiveness("approach_behind", 1e9) < 0.5
    # Persisted: a new night starts with the record.
    again = HabituationStore(tmp_path / "hab.json")
    assert again.trials("approach_behind", 1e9) == pytest.approx(1.0)


def test_reaction_is_recorded_and_working_tactic_rotates():
    sel = TacticSelector(TexasConfig(seed=4), PayloadConfig(), HabituationStore(None))
    sel.first(1e9, (0, 0), sensitive_nearby=False, mission_t=0)
    t, why = sel.update(5.0, 1e9, (0, 12), 0.5, 0.0, sensitive_nearby=False)   # moved 12 m along the push
    assert not why and sel.cur.responded
    assert sel.store.effectiveness("approach_behind", 1e9) > 0.5
    t, why = sel.update(80.0, 1e9, (0, 30), 0.5, 0.0, sensitive_nearby=False)
    assert "rotating" in why and t.name != "approach_behind"


def test_old_failures_fade():
    store = HabituationStore(None)
    for _ in range(5):
        store.record("approach_behind", False, now=0.0)
    assert store.effectiveness("approach_behind", 0.0) < 0.2
    assert store.effectiveness("approach_behind", 60 * 86400.0) > 0.35   # two months later


def test_payload_sends_relay_and_servo_and_strobes_randomly():
    sent = []

    class V:
        def set_relay(self, n, on):
            sent.append(("relay", n, on))
            return True

        def set_servo(self, ch, pwm):
            sent.append(("servo", ch, pwm))
            return True

    p = Payload(V(), PayloadConfig(light_relay=2, sound_servo=10), rng=random.Random(0))
    p.apply("random", "high", 0.0)
    assert ("relay", 2, True) in sent and ("servo", 10, 1800) in sent
    for i in range(100):
        p.tick(i * 0.1)
    assert sum(1 for s in sent if s[0] == "relay") > 5
    p.off()
    assert sent[-1] == ("servo", 10, 1000) or sent[-2] == ("relay", 2, False)
    assert Payload(object(), PayloadConfig()).fitted is False


# ── Full simulated missions with the brain ────────────────────────────────────

def test_mission_with_brain_pushes_out_and_streams_reasoning(tmp_path):
    jsonlog.configure(tmp_path / "logs")
    runners = []
    res = run_scenario(night=False, time_scale=25, timeout_s=90, runner_out=runners)
    assert res.outcome == "pushed_out" and not res.herd_inside and res.landed
    feed = runners[0].explain.since(0, 300)
    kinds = {e["kind"] for e in feed}
    assert {"classify", "target", "push", "tactic", "phase"} <= kinds
    assert any("approach from behind" in e["text"] for e in feed if e["kind"] == "tactic")
    jsonlog.flush()
    assert any(r["event"] == "explain" for r in jsonlog.read(tmp_path / "logs", "decision", 2000))


def test_unresponsive_sounder_makes_the_brain_switch_tactics():
    runners = []
    # These hogs ignore the drone (flee_alt 0): no reaction to any tactic.
    res = run_scenario(night=False, time_scale=25, timeout_s=90, runner_out=runners,
                       herd_kwargs={"flee_alt_m": 0.0, "walk_ms": 0.0},
                       autonomy_kwargs={"max_engage_s": 120, "texas": TexasConfig(no_response_s=15, seed=5)})
    assert res.outcome == "time"
    feed = runners[0].explain.since(0, 300)
    switches = [e for e in feed if e["kind"] == "tactic" and "no reaction" in e["text"]]
    assert len(switches) >= 2
    assert len({e["data"]["tactic"] for e in switches}) >= 2


def test_single_point_updates_do_not_shrink_a_scene_sounder():
    # Seen on the AI Command page during the SITL demo: the mission's one-point
    # target updates replaced the 8 hogs of the camera scene, so the page showed
    # "adults / piglets 1 / 0" and cohesion 1.00.
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    p = Pursuit(AutonomyConfig(enabled=True, protected_zones=crops), home=HOME, boundary=boundary,
                max_alt_m=120, fence_violation=lambda a, b, c: target_violation(a, b, c, HOME, safety), now=0.0)
    members = [(0, 4, 1.5), (-3, 1, 1.4), (3, 0, 1.4), (-2, -3, 1.3), (2, -4, 1.3), (-1, -1, 0.6), (1, -2, 0.55),
               (0, -5, 0.6)]
    for t in range(6):
        p.observe_scene([Sighting("feral hog", *ll(100 + dx, -100 + dy), float(t), 0.8, "thermal", size_m=s,
                                  thermal=True) for dx, dy, s in members], float(t))
        p.observe(Observation(*ll(100, -96), seen_at=float(t) + 0.5, confidence=0.8))
    m = p.brain.target_motion()
    assert p.brain.target().size == 8 and (m.adults, m.piglets) == (5, 3) and m.cohesion < 1.0
