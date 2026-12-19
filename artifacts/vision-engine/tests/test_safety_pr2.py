"""Safety review items 6-9 (PR 2). Each test reproduces a failure found on
main with the reproduction scripts in the change plan
(/mnt/project-files/safety-review/repro/r6b.py, r_items.py):

  6. one target: a single-point update 1 s after a full scene moved the
     pursuit track 111 m away while the brain kept the old group; a stale
     sounder (seen 120 s earlier, 400 m away) was matched and a 0.30
     sighting inherited group 9, confidence 0.95 and thermal=True.
  7. v1 single drone: fleet.enabled with one drone silently dropped the
     standalone safety stack (no GuardedVehicle / FailsafeMonitor / brain);
     /api/drone did not say who controls the drone or whether it is simulated;
     after an engine restart an airborne GUIDED drone was left unsupervised.
  8. battery: at 300 m the defaults called relief at 23.3 % and returned at
     18.1 % (reserve 15 %); readiness trusted any battery number, however old;
     unmeasured airframe / battery profiles could launch in production.
  9. scale: the 4-drone ceiling was hard-coded (config, drones list, sectors).
"""

from __future__ import annotations

import pytest

from agrishield import failsafe
from agrishield.autonomy.behavior_texas import Sighting, SounderTracker
from agrishield.autonomy.config import AutonomyConfig, TexasConfig
from agrishield.autonomy.pursuit import Observation, Pursuit
from agrishield.autonomy.sim import farm
from agrishield.config import AppConfig, CameraConfig, ConfigError, DroneConfig, SafetyConfig
from agrishield.fleet.config import FleetConfigError, load_fleet_config
from agrishield.fleet.geometry import LocalFrame, dist
from agrishield.fleet.sim import FleetSim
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


def make_pursuit(**kw):
    boundary, crops = farm(HOME)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, max_distance_m=600)
    return Pursuit(AutonomyConfig(enabled=True, protected_zones=crops, **kw), home=HOME, boundary=boundary,
                   max_alt_m=120, fence_violation=lambda a, b, c: failsafe.target_violation(a, b, c, HOME, safety),
                   now=0.0)


def _gap(p) -> float:
    return dist(p.brain.target().pos, F.to_xy(p.state.last.lat, p.state.last.lon))


# ═══ Item 6: one target, no stale evidence ═══════════════════════════════════

def test_single_point_update_keeps_brain_and_pursuit_on_one_target():
    """Repro r6b.py: 111 m between the brain target and the pursuit track."""
    p = make_pursuit()
    p.observe_scene([Sighting("wild boar", *ll(130 + i, 70), 0.0, 0.9) for i in range(0, 16, 2)], 0.0)
    assert p.observe(Observation(*ll(30, 40), seen_at=1.0, confidence=0.8))
    assert _gap(p) == pytest.approx(0.0, abs=0.5)
    c = p.step(1.0, ll(-150, -150))
    aim = F.to_xy(*c.look_at)
    assert dist(aim, p.brain.target().pos) == pytest.approx(0.0, abs=0.5)


def test_single_point_update_keeps_the_group_members():
    p = make_pursuit()
    p.observe_scene([Sighting("wild boar", *ll(130 + i, 70), 0.0, 0.9, size_m=0.9) for i in range(0, 16, 2)], 0.0)
    p.observe(Observation(*ll(135, 72), seen_at=1.0, confidence=0.8))
    assert len(p.brain.target().members) == 8          # a track point, not a new one-hog group


def test_jump_gate_still_rejects_a_wrong_track_with_the_brain_on():
    p = make_pursuit()
    p.observe_scene([Sighting("wild boar", *ll(130 + i, 70), 0.0, 0.9) for i in range(0, 16, 2)], 0.0)
    before = p.brain.target().pos
    assert not p.observe(Observation(*ll(-300, -250), seen_at=2.0, confidence=0.8))   # ~520 m jump in 2 s
    assert p.brain.target().pos == before and _gap(p) == pytest.approx(0.0, abs=0.5)


def test_stale_sounder_does_not_lend_its_evidence_to_a_new_sighting():
    """Repro r_items.py: matched after 120 s / 400 m and inherited group 9, 0.95, thermal."""
    tr = SounderTracker(TexasConfig(), F)
    old = tr.update([Sighting("wild boar", *ll(0, 0), 0.0, 0.95, thermal=True, group=9)], 0.0)[0]
    new = tr.update([Sighting("wild boar", *ll(400, 0), 120.0, 0.30)], 120.0)[0]
    assert new.id != old.id
    assert new.size == 1 and new.best_conf == pytest.approx(0.30) and new.thermal is False


def test_thermal_confirmation_and_confidence_expire():
    tx = TexasConfig()
    tr = SounderTracker(tx, F)
    tr.update([Sighting("wild boar", *ll(0, 0), 0.0, 0.95, thermal=True, group=9)], 0.0)
    t = 0.0
    while t < tx.evidence_ttl_s + 20:
        t += 10.0
        snd = tr.update([Sighting("wild boar", *ll(0, 0), t, 0.40)], t)[0]
    assert snd.thermal is False and snd.best_conf == pytest.approx(0.40) and snd.counted == 0


# ═══ Item 7: single-drone execution ══════════════════════════════════════════

def _app_cfg(tmp_path, **kw):
    cfg = AppConfig(cameras=[CameraConfig(name="cam", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1])],
                    drone=DroneConfig(type="sim", takeoff_alt_m=15),
                    safety=SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0), **kw)
    cfg.storage.data_dir = str(tmp_path)
    return cfg


def test_fleet_of_one_is_refused_in_v1(tmp_path):
    cfg = _app_cfg(tmp_path, fleet={"enabled": True, "boundary": square(0, 0, 300), "max_drones": 1})
    with pytest.raises(ConfigError, match="standalone"):
        cfg.fleet_config()


def test_status_says_who_controls_the_drone_and_whether_it_is_simulated(tmp_path):
    from agrishield.app import AgriShield

    shield = AgriShield(_app_cfg(tmp_path), vehicle=SimVehicle(*HOME), time_scale=20)
    st = shield.status()
    assert st["controller"] == "standalone"
    assert st["data_origin"] == "simulation"


def test_engine_restart_with_the_drone_airborne_holds_and_alerts():
    v = SimVehicle(*HOME)
    v._t.armed, v._t.mode, v._t.rel_alt_m = True, "GUIDED", 30.0   # left flying by a crashed engine
    events = []
    mon = failsafe.FailsafeMonitor(v, SafetyConfig(home_lat=HOME[0], home_lon=HOME[1]), 10.0,
                                   on_event=events.append, mission_active=lambda: False, startup_check=True)
    mon.evaluate()
    assert any(e.kind == "engine_restart" for e in events)
    assert v.telemetry().mode in ("BRAKE", "LOITER")


def test_drone_unavailable_at_start_refuses_missions():
    v = SimVehicle(*HOME)
    v.simulate_link_loss(True)
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0)
    r = MissionRunner(GuardedVehicle(v, s), DroneConfig(takeoff_alt_m=20), s)
    ok, why, _ = r.request(MissionTarget(*ll(100, 100), "hog", "cam"))
    assert not ok and why


# ═══ Item 8: battery and hardware assumptions ════════════════════════════════

def test_handover_and_return_never_below_the_floors():
    """Repro: call relief 23.3 %, return 18.1 % at 300 m with the defaults."""
    cfg = load_fleet_config({"boundary": square(0, 0, 400), "max_drones": 2})
    assert cfg.min_handover_pct == 30 and cfg.min_return_reserve_pct == 20
    sim = FleetSim(cfg, 2)
    s = sim.coord.slots["D1"]
    th = sim.coord._thresholds(s, (300.0, 0.0))
    assert th.must_leave_pct >= 20.0 and th.call_relief_pct >= 30.0


def test_verify_trip_check_respects_the_return_floor():
    cfg = load_fleet_config({"boundary": square(0, 0, 400), "max_drones": 2})
    sim = FleetSim(cfg, 2)
    s = sim.coord.slots["D1"]
    real = s.vehicle.telemetry

    def at(pct):
        def tel():
            t = real()
            t.battery_pct = pct
            return t
        return tel

    home = sim.coord.plan.home
    # Next to home the computed must-leave is ~16.5 % and the 30 s look costs ~3.3 %:
    # 22 % passed before (18.7 > 16.5), the 20 % floor now refuses it.
    s.vehicle.telemetry = at(22.0)
    assert not sim.coord._battery_ok_for_trip(s, home)
    s.vehicle.telemetry = at(60.0)
    assert sim.coord._battery_ok_for_trip(s, home)


def test_standalone_return_reserve_floor():
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], min_battery_pct=50, rtl_battery_pct=10, land_battery_pct=5)
    assert s.min_return_reserve_pct == 20
    t = Telemetry(connected=True, lat=HOME[0], lon=HOME[1], rel_alt_m=20, armed=True, mode="GUIDED",
                  battery_pct=18.0, gps_fix=3)
    d = failsafe.check(t, HOME, s, 10.0, 0.0)
    assert d is not None and d.kind == "low_battery"


def test_profiles_are_versioned_and_marked_unmeasured():
    from agrishield import profiles

    for name in ("f450-4s-prototype", "6s-standard"):
        p = profiles.load(name)
        assert p.version >= 1 and p.measured is False and p.cells in (4, 6) and p.capacity_mah > 0


def _runner(**drone):
    v = SimVehicle(*HOME)
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0)
    return MissionRunner(GuardedVehicle(v, s), DroneConfig(takeoff_alt_m=20, **drone), s)


def test_unmeasured_profile_blocks_production_launch(monkeypatch):
    monkeypatch.setenv("AGRISHIELD_ENV", "production")
    for drone in ({}, {"profile": "f450-4s-prototype"}):
        ok, why = _runner(**drone)._preflight(MissionTarget(*ll(100, 100), "hog", "cam"))
        assert not ok and "profile" in why.lower()
    monkeypatch.setenv("AGRISHIELD_ENV", "development")
    ok, why = _runner(profile="f450-4s-prototype")._preflight(MissionTarget(*ll(100, 100), "hog", "cam"))
    assert ok, why


def test_measured_profile_may_launch_in_production(monkeypatch, tmp_path):
    from agrishield import profiles

    monkeypatch.setenv("AGRISHIELD_PROFILE_DIR", str(tmp_path))
    (tmp_path / "logged.yaml").write_text("name: logged\nversion: 2\nmeasured: true\nmeasured_on: '2026-12-18'\n"
                                          "source_log: flight-12.bin\nbattery: {cells: 4, capacity_mah: 3300}\n")
    assert profiles.production_problem("logged") == ""
    (tmp_path / "half.yaml").write_text("name: half\nversion: 1\nmeasured: true\n"
                                        "battery: {cells: 4, capacity_mah: 3300}\n")
    assert "source_log" in profiles.production_problem("half")       # "measured" needs evidence
    assert profiles.production_problem("../etc/passwd")


def test_fleet_does_not_launch_unmeasured_profile_in_production(monkeypatch):
    monkeypatch.setenv("AGRISHIELD_ENV", "production")
    cfg = load_fleet_config({"boundary": square(0, 0, 300), "max_drones": 2, "profile": "6s-standard"})
    sim = FleetSim(cfg, 2)
    sim.run(60)
    assert all(st == "ground" for st in sim.states().values())
    assert any("profile" in e["msg"].lower() for e in sim.coord.events)


def test_no_fresh_battery_reading_is_not_ready_whatever_the_time_on_the_charger():
    cfg = load_fleet_config({"boundary": square(0, 0, 300), "max_drones": 2})
    sim = FleetSim(cfg, 2)
    s = sim.coord.slots["D1"]
    real = s.vehicle.telemetry

    def stale():
        t = real()
        t.battery_age_s = 600.0
        return t

    s.vehicle.telemetry = stale
    assert not sim.coord._ready(s)


# ═══ Item 9: drone ceiling in validated config ═══════════════════════════════

def test_fleet_ceiling_comes_from_config():
    with pytest.raises(FleetConfigError, match="max_fleet_size"):
        load_fleet_config({"boundary": square(0, 0, 600), "max_drones": 6})
    cfg = load_fleet_config({"boundary": square(0, 0, 600), "max_drones": 6, "max_fleet_size": 6})
    from agrishield.fleet.sectors import plan_fleet, split_sectors

    plan = plan_fleet(cfg, available=6)
    assert plan.active + plan.spares == 6
    secs = split_sectors(plan.boundary, 6, plan.frame, plan.home, cfg.spec)
    assert len(secs) == 6 and len({s.name for s in secs}) == 6


def test_capacity_report_is_honest_about_charging():
    from agrishield.fleet.sectors import capacity_report, plan_fleet

    cfg = load_fleet_config({"boundary": square(0, 0, 600), "max_drones": 6, "max_fleet_size": 6,
                             "charging_pads": 2})
    rep = capacity_report(cfg, plan_fleet(cfg, available=6))
    assert rep["drones"] == 6 and rep["on_duty"] + rep["spares"] == 6
    assert rep["charging_pads"] == 2 and any("charg" in w for w in rep["warnings"])
