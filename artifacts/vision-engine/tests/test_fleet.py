"""Fleet: sizing, sectors, battery handover, failsafes and herding.

All scenarios run on the stepped simulator, so they are deterministic and
take well under a second each.  Run:  python -m pytest tests/test_fleet.py -q
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from agrishield.fleet import energy, handover, herding
from agrishield.fleet.config import DroneSpec, FleetConfig, FleetConfigError, HerdingConfig, load_fleet_config
from agrishield.fleet.coordinator import FleetCoordinator
from agrishield.fleet.geometry import LocalFrame, area, clip_wedge, contains, dist
from agrishield.fleet.sectors import plan_fleet
from agrishield.fleet.sim import FleetSim
from agrishield.vehicle_sim import SimVehicle

FRAME = LocalFrame(31.46, -100.44)   # Concho Valley, TX


def square(half_m: float) -> list[list[float]]:
    return [list(FRAME.to_latlon(x, y)) for x, y in [(-half_m, -half_m), (half_m, -half_m), (half_m, half_m), (-half_m, half_m)]]


def rect(w: float, h: float) -> list[list[float]]:
    return [list(FRAME.to_latlon(x, y)) for x, y in [(-w / 2, -h / 2), (w / 2, -h / 2), (w / 2, h / 2), (-w / 2, h / 2)]]


# ── Geometry and sectors ─────────────────────────────────────────────────────

def test_wedge_clip_quadrant():
    sq = [(-100, -100), (100, -100), (100, 100), (-100, 100)]
    ne = clip_wedge(sq, (0, 0), 0, 90)
    assert area(ne) == pytest.approx(10_000, rel=1e-6)
    assert contains(ne, (50, 50)) and not contains(ne, (-50, 50))


@pytest.mark.parametrize("half,resp,expect", [(200, 120, 1), (900, 100, 3), (900, 70, 4), (2250, 170, 4)])
def test_fleet_size_follows_farm_size_and_response(half, resp, expect):
    plan = plan_fleet(FleetConfig(boundary=square(half), max_drones=4, target_response_s=resp,
                                coverage_mode="max_response"))
    assert plan.active == expect
    assert plan.meets_response
    assert sum(s.area_m2 for s in plan.sectors) == pytest.approx(area(plan.boundary), rel=1e-6)


def test_four_sector_names_and_two_sector_axis():
    p4 = plan_fleet(FleetConfig(boundary=square(2250), max_drones=4, target_response_s=60, coverage_mode="max_response"))
    assert [s.name for s in p4.sectors] == ["Northeast", "Southeast", "Southwest", "Northwest"]
    compass = plan_fleet(FleetConfig(boundary=square(2250), max_drones=4, target_response_s=60,
                                     four_sector_layout="compass", coverage_mode="max_response"))
    assert [s.name for s in compass.sectors] == ["North", "East", "South", "West"]
    assert max(s.worst_response_s for s in p4.sectors) < max(s.worst_response_s for s in compass.sectors)
    assert p4.farm_acres == pytest.approx(5000, rel=0.01)
    assert not p4.meets_response and p4.warnings   # 5,000 acres is too big for 60 s at 10 m/s: say so
    wide = plan_fleet(FleetConfig(boundary=rect(4000, 1500), max_drones=2, target_response_s=30, coverage_mode="max_response"))
    assert [s.name for s in wide.sectors] == ["West", "East"]
    tall = plan_fleet(FleetConfig(boundary=rect(1500, 4000), max_drones=2, target_response_s=30, coverage_mode="max_response"))
    assert [s.name for s in tall.sectors] == ["North", "South"]


def test_l_shaped_farm_stations_inside_their_sectors():
    pts = [(0, 0), (3000, 0), (3000, 1000), (1000, 1000), (1000, 3000), (0, 3000)]
    cfg = FleetConfig(boundary=[list(FRAME.to_latlon(x, y)) for x, y in pts], max_drones=4, target_response_s=60,
                      coverage_mode="max_response")
    plan = plan_fleet(cfg)
    assert plan.active == 4
    for s in plan.sectors:
        assert contains(s.polygon, s.station), s.name


def test_continuous_mode_only_puts_sustainable_drones_on_duty():
    cfg = FleetConfig(boundary=square(2250), max_drones=4, target_response_s=180)
    plan = plan_fleet(cfg)
    assert plan.active < 4 and plan.spares == 4 - plan.active
    assert plan.drones_for_response_target > 4
    assert any("around the clock" in w for w in plan.warnings)
    small = FleetConfig(boundary=square(900), max_drones=4, target_response_s=70)
    slow = plan_fleet(small)
    small.spec.charge_pct_per_min = 75.0     # ~1 minute battery swap
    fast = plan_fleet(small)
    plan = slow
    assert fast.active > plan.active


def test_config_rejects_typos_and_bad_counts():
    cfg = load_fleet_config({"boundary": square(300), "max_drones": 2, "spec": {"endurance_min": 25}})
    assert cfg.spec.endurance_min == 25
    with pytest.raises(FleetConfigError, match="endurence"):
        load_fleet_config({"spec": {"endurence_min": 25}})
    with pytest.raises(FleetConfigError):
        load_fleet_config({"max_drones": 6})


# ── Energy ───────────────────────────────────────────────────────────────────

def test_headwind_and_heat_raise_return_threshold():
    spec = DroneSpec()
    calm = energy.must_leave_pct(2000, 0, spec)
    headwind = energy.must_leave_pct(2000, 0, spec, wind_speed_ms=7, wind_from_deg=0)
    tailwind = energy.must_leave_pct(2000, 0, spec, wind_speed_ms=7, wind_from_deg=180)
    hot = energy.must_leave_pct(2000, 0, spec, battery_temp_c=55)
    assert tailwind < calm < headwind
    assert hot > calm
    th = handover.thresholds((2000, 0), (2000, 0), (0, 0), spec, overlap_s=30)
    assert th.call_relief_pct > th.must_leave_pct


def test_hot_battery_blocks_launch():
    spec = DroneSpec()
    assert energy.launch_blockers(spec, 100, 35) == []
    assert any("too hot" in r for r in energy.launch_blockers(spec, 100, 58))
    assert energy.launch_blockers(spec, 60, 30)


# ── Handover ─────────────────────────────────────────────────────────────────

def test_handover_overlaps_without_coverage_gap():
    cfg = FleetConfig(boundary=square(700), max_drones=2, target_response_s=100, handover_overlap_s=30)
    sim = FleetSim(cfg, 2)
    assert sim.coord.plan.active == 1 and sim.coord.plan.spares == 1
    assert sim.run(3600, until=lambda s: "handover_done" in s.kinds())
    k = sim.kinds()
    assert k.index("handover_start") < k.index("handover_overlap") < k.index("handover_done")
    overlap_t = next(e["t"] for e in sim.coord.events if e["kind"] == "handover_overlap")
    done_t = next(e["t"] for e in sim.coord.events if e["kind"] == "handover_done")
    assert done_t - overlap_t >= 30
    assert sum(sim.coord.uncovered_s.values()) == 0
    sim.run(600)
    d1 = sim.vehicles["D1"]
    assert d1.landed_with_pct and d1.landed_with_pct[0] >= cfg.spec.reserve_pct


def test_far_sector_calls_relief_earlier_than_near_one():
    spec = DroneSpec()
    near = handover.thresholds((300, 0), (300, 0), (0, 0), spec, overlap_s=30)
    far = handover.thresholds((3000, 0), (3000, 0), (0, 0), spec, overlap_s=30)
    assert far.call_relief_pct > near.call_relief_pct + 10


def test_continuous_coverage_for_hours_with_two_drones():
    cfg = FleetConfig(boundary=square(600), max_drones=2, target_response_s=100)
    cfg.spec.charge_pct_per_min = 4.0   # fast charger / battery swap
    sim = FleetSim(cfg, 2)
    sim.run(4 * 3600)
    assert sim.kinds().count("handover_done") >= 4
    assert sum(sim.coord.uncovered_s.values()) == 0
    for v in sim.vehicles.values():
        assert all(p >= cfg.spec.reserve_pct for p in v.landed_with_pct)


def test_no_spare_resplits_then_restores_sectors():
    cfg = FleetConfig(boundary=square(1200), max_drones=2, target_response_s=90, coverage_mode="max_response")
    sim = FleetSim(cfg, 2, battery_pct=[100, 92])
    assert sim.coord.plan.active == 2 and sim.coord.plan.spares == 0
    assert sim.run(3600, until=lambda s: len(s.coord.sectors) == 1)
    assert "no_relief" in sim.kinds() and "resector" in sim.kinds()
    assert sim.run(4 * 3600, until=lambda s: len(s.coord.sectors) == 2
                   and all(sl.state == "on_duty" for sl in s.coord.slots.values()))


def test_single_drone_goes_home_and_returns_after_charging():
    cfg = FleetConfig(boundary=square(300), max_drones=1, target_response_s=100)
    cfg.spec.charge_pct_per_min = 10.0
    sim = FleetSim(cfg, 1)
    assert sim.run(3600, until=lambda s: s.states()["D1"] == "returning")
    assert sim.run(3600, until=lambda s: s.states()["D1"] == "ground")
    assert sim.run(3600, until=lambda s: s.states()["D1"] == "on_duty")
    assert sum(sim.coord.uncovered_s.values()) > 0   # a single drone cannot avoid the gap; it is reported


# ── Failsafes ────────────────────────────────────────────────────────────────

def test_pilot_takeover_is_never_overridden():
    cfg = FleetConfig(boundary=square(500), max_drones=2, target_response_s=100)
    sim = FleetSim(cfg, 2)
    assert sim.run(600, until=lambda s: s.states()["D1"] == "on_duty")
    sim.vehicles["D1"].pilot_takeover("LOITER")
    sim.run(5)
    assert sim.states()["D1"] == "pilot"
    pos = sim.vehicles["D1"].pos
    sim.run(120)
    assert sim.vehicles["D1"].mode == "LOITER" and dist(pos, sim.vehicles["D1"].pos) < 1.0
    assert sim.states()["D2"] in ("launching", "to_station", "on_duty")   # spare covers the sector


def test_link_loss_trusts_autopilot_failsafe_and_spare_covers():
    cfg = FleetConfig(boundary=square(500), max_drones=2, target_response_s=100, link_loss_s=10)
    sim = FleetSim(cfg, 2)
    assert sim.run(600, until=lambda s: s.states()["D1"] == "on_duty")
    sim.vehicles["D1"].link_up = False
    sim.run(15)
    assert sim.states()["D1"] == "lost"
    assert sim.vehicles["D1"].mode == "RTL"         # sim autopilot GCS failsafe
    assert sim.run(300, until=lambda s: s.states()["D2"] == "on_duty")
    sim.run(300)
    sim.vehicles["D1"].link_up = True
    sim.run(2)
    assert sim.states()["D1"] == "ground"


def test_launch_refused_marks_fault_and_uses_other_drone():
    cfg = FleetConfig(boundary=square(500), max_drones=2, target_response_s=100)
    sim = FleetSim(cfg, 2)
    # D1 was launched at start; make D2 refuse and force a vacancy by recalling D1.
    sim.vehicles["D2"].refuse_arm = True
    sim.run(60)
    sim.coord._rtl(sim.coord.slots["D1"], "test")
    sim.run(5)
    assert sim.states()["D2"] == "fault"
    sim.coord.clear_fault("D2")
    assert sim.states()["D2"] == "ground"


# ── Herding ──────────────────────────────────────────────────────────────────

def _farm_with_crops(mode: str = "max_response"):
    boundary = [(-800, -800), (800, -800), (800, 800), (-800, 800)]
    crops = [(-300, -300), (300, -300), (300, 300), (-300, 300)]
    cfg = FleetConfig(boundary=[list(FRAME.to_latlon(*p)) for p in boundary],
                      protected_zones=[[list(FRAME.to_latlon(*p)) for p in crops]],
                      max_drones=4, target_response_s=60, coverage_mode=mode)
    return cfg, crops


def test_push_direction_points_away_from_crops_to_nearest_exit():
    cfg, crops = _farm_with_crops()
    plan = plan_fleet(cfg)
    prot = [[FRAME.to_xy(*p) for p in z] for z in cfg.protected_zones]
    push, exit_pt = herding.push_bearing(FRAME.to_xy(*FRAME.to_latlon(450, 50)), plan.boundary, prot, HerdingConfig())
    assert 60 <= push <= 120      # roughly east, out through the east fence
    f = herding.formation((450, 50), 3, plan.boundary, prot, HerdingConfig())
    assert dist(f.driver, (450, 50)) == pytest.approx(25, abs=0.5)
    assert len(f.flankers) == 2
    # Driver is between the herd and the crops.
    assert dist(f.driver, (0, 0)) < dist((450, 50), (0, 0))


def _duty_settled(s) -> bool:
    on = [sl for sl in s.coord.slots.values() if sl.state == "on_duty"]
    return len(on) == len(s.coord.sectors) and all(sl.state in ("on_duty", "ground") for sl in s.coord.slots.values())


@pytest.mark.parametrize("n_drones,mode", [(1, "max_response"), (3, "max_response"), (3, "continuous")])
def test_herd_is_pushed_out_without_crossing_crops(n_drones, mode):
    cfg, crops = _farm_with_crops(mode)
    sim = FleetSim(cfg, n_drones)
    assert sim.run(900, until=_duty_settled)
    ok, msg = sim.spawn_herd((400, 420))
    assert ok, msg
    # Spares on the ground launch and join so the formation reaches 3 drones.
    assert sim.run(120, until=lambda s: s.coord.herd is not None and len(s.coord.herd.drones) == n_drones)
    assert sim.run(900, until=lambda s: "herd_end" in s.kinds())
    end = next(e for e in sim.coord.events if e["kind"] == "herd_end")
    assert end["msg"] == "herd pushed out of the farm"
    assert not any(contains(crops, p) for p in sim.herd.track)
    # Drones go back to their sectors (extra ones fly home) afterwards.
    assert sim.run(900, until=_duty_settled)


def test_herding_aborts_when_herd_lost():
    cfg, _ = _farm_with_crops()
    cfg.herding.lost_after_s = 20
    sim = FleetSim(cfg, 2)
    assert sim.run(900, until=_duty_settled)
    sim.coord.engage_herd(*FRAME.to_latlon(400, 420), sim.t)   # no sim herd: no further sightings
    assert sim.run(60, until=lambda s: "herd_end" in s.kinds())
    assert sim.coord.events[-1]["msg"] == "herd lost from view" or "herd lost from view" in [
        e["msg"] for e in sim.coord.events]


# ── Sim-to-real parity: the same coordinator on the existing threaded SimVehicle ──

def test_coordinator_drives_threaded_sim_vehicle():
    cfg = FleetConfig(boundary=square(150), max_drones=2, target_response_s=100)
    cfg.spec.patrol_alt_m = 20
    plan = plan_fleet(cfg, available=2)
    hlat, hlon = plan.frame.to_latlon(*plan.home)
    vs = {f"D{i}": SimVehicle(hlat, hlon, speed_factor=40.0) for i in (1, 2)}
    for v in vs.values():
        v.start()
    try:
        coord = FleetCoordinator(vs, cfg)
        t0 = time.monotonic()
        coord.start(0.0)
        end = t0 + 20
        while time.monotonic() < end:
            coord.step((time.monotonic() - t0) * 40.0)
            if coord.slots["D1"].state == "on_duty":
                break
            time.sleep(0.02)
        assert coord.slots["D1"].state == "on_duty"
        coord.recall_all()
        assert coord.slots["D1"].state == "returning"
        assert vs["D1"].telemetry().mode == "RTL"
    finally:
        for v in vs.values():
            v.stop()


def test_shared_failsafe_lands_in_place_on_critical_battery():
    cfg = FleetConfig(boundary=square(500), max_drones=2, target_response_s=100)
    sim = FleetSim(cfg, 2)
    assert sim.run(600, until=lambda s: s.states()["D1"] == "on_duty")
    v = sim.vehicles["D1"]
    v.battery = 6.0
    v.batt_fs_pct = 0.0          # take the sim autopilot's own battery failsafe out of the picture
    pos = v.pos
    sim.run(1)
    assert v.mode == "LAND" and sim.states()["D1"] == "returning"
    assert "failsafe" in sim.kinds()
    sim.run(60)
    assert not v.armed and dist(pos, v.pos) < 15.0


def test_v1_defaults_are_one_standalone_drone():
    # Abdel, 2026-12-17: Phase 1 runs a single drone; the fleet is optional and off.
    from agrishield.config import AppConfig
    from agrishield.fleet.config import FleetConfigError, load_fleet_config

    assert FleetConfig().max_drones == 1 and FleetConfig().enabled is False
    assert load_fleet_config({"fleet_size": 1}).max_drones == 1
    assert load_fleet_config({"fleet_size": 3}).max_drones == 3
    with pytest.raises(FleetConfigError):
        load_fleet_config({"fleet_size": 2, "max_drones": 3})
    import yaml

    root = Path(__file__).resolve().parents[1]
    for example in ("config.example.yaml", "config.f450.example.yaml"):
        section = yaml.safe_load((root / example).read_text(encoding="utf-8"))["fleet"]
        fc = load_fleet_config(section)
        assert fc.enabled is False and fc.max_drones == 1, example
    assert AppConfig().fleet_config() is None   # no fleet section at all: single drone
