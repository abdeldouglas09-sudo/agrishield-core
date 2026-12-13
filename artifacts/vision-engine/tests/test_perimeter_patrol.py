"""Perimeter "wall" patrols, verify looks and the weather gate on the fleet.

Stepped simulator: hours of flying run in about a second.
"""

from __future__ import annotations

import pytest

from agrishield.fleet.config import FleetConfig, PatrolConfig, load_fleet_config, FleetConfigError
from agrishield.fleet.geometry import LocalFrame, dist
from agrishield.fleet.perimeter import plan_perimeter, split_arcs
from agrishield.fleet.sectors import plan_fleet
from agrishield.fleet.sim import FleetSim
from agrishield.weather import WeatherConfig, WeatherGate

FRAME = LocalFrame(31.46, -100.44)


def square(half_m: float) -> list[list[float]]:
    return [list(FRAME.to_latlon(x, y)) for x, y in [(-half_m, -half_m), (half_m, -half_m), (half_m, half_m), (-half_m, half_m)]]


def patrol_cfg(half_m=450.0, **patrol) -> FleetConfig:
    return FleetConfig(boundary=square(half_m), max_drones=4,
                       patrol=PatrolConfig(mode="perimeter", **{"interval_min": 30, **patrol}))


def test_arcs_cover_the_whole_fence_in_equal_parts():
    b = [FRAME.to_xy(*p) for p in square(450)]
    arcs = split_arcs(b, 4, inset_m=20)
    total = 4 * 2 * (450 - 20 * 450 / (450 * 2 ** 0.5)) * 1.0
    assert len(arcs) == 4
    assert all(a.length_m == pytest.approx(arcs[0].length_m) for a in arcs)
    # Consecutive arcs meet: the end of one is the start of the next (a closed wall).
    for a, nxt in zip(arcs, arcs[1:] + arcs[:1]):
        assert dist(a.points[-1], nxt.points[0]) < 1.0
    assert sum(a.length_m for a in arcs) == pytest.approx(total, rel=0.02)


def test_plan_is_honest_about_big_ranches():
    small = FleetConfig(boundary=square(450))           # ~200 acres
    p = plan_fleet(small)
    pp = plan_perimeter(p.boundary, p.home, small.spec, PatrolConfig(mode="perimeter"), 4)
    assert pp.feasible and pp.drones_needed <= 4
    big = FleetConfig(boundary=square(2250))            # ~5,000 acres
    p = plan_fleet(big)
    pp = plan_perimeter(p.boundary, p.home, big.spec, PatrolConfig(mode="perimeter"), 4)
    assert not pp.feasible and pp.drones_needed == 8
    assert "needs 8 drones" in pp.warnings[0]
    # Battery swaps (fast "charging") make 4 drones enough on the same ranch.
    fast = FleetConfig(boundary=square(2250))
    fast.spec.charge_pct_per_min = 20.0
    pp = plan_perimeter(p.boundary, p.home, fast.spec, PatrolConfig(mode="perimeter"), 4)
    assert pp.feasible


def test_four_drones_patrol_every_30_min_and_return_to_charge():
    sim = FleetSim(patrol_cfg(), 4)
    sim.run(3 * 3600 + 60)
    launches = [e for e in sim.coord.events if e["kind"] == "patrol_launch"]
    rounds = sim.coord.patrols
    assert len(rounds) == 7                              # t = 0, 30, ... 180 min
    assert all(r["launched"] == 4 for r in rounds)       # all four arcs flown every round
    assert all(r["late_s"] is not None and r["late_s"] <= 5 for r in rounds)
    assert len(launches) == 28
    assert sum(1 for e in sim.coord.events if e["kind"] == "returning" and "patrol done" in e["msg"]) >= 24
    # Every drone landed back on the pad with charge to spare, never below reserve.
    for v in sim.vehicles.values():
        assert len(v.landed_with_pct) >= 6 and min(v.landed_with_pct) > sim.cfg.spec.reserve_pct
        if not v.armed:
            assert dist(v.pos, v.home) < 2.0
    assert "patrol_late" not in sim.kinds()


def test_shorter_interval_than_30_min():
    sim = FleetSim(patrol_cfg(interval_min=15), 4)
    sim.run(3600 + 30)
    assert len(sim.coord.patrols) == 5
    assert all(r["launched"] == 4 for r in sim.coord.patrols)


def test_big_ranch_patrols_start_late_and_say_why():
    sim = FleetSim(patrol_cfg(half_m=2250), 4)
    sim.run(2 * 3600)
    assert any(e["kind"] == "plan_warning" for e in sim.coord.events)
    late = [r for r in sim.coord.patrols if r["late_s"] is None or r["late_s"] > 60]
    assert late, "4 drones cannot hold a 30-minute wall on 5,000 acres at 2 %/min charging"


def test_verify_diverts_a_patrolling_drone_then_resumes():
    sim = FleetSim(patrol_cfg(), 4)
    sim.run(120)                                        # patrol under way
    lat, lon = FRAME.to_latlon(300, 0)
    ok, msg, vid = sim.coord.verify(lat, lon, sim.t, "wild boar")
    assert ok and "diverted" in msg
    drone = sim.coord.verifies[vid]["drone"]
    assert sim.run(300, until=lambda s: s.coord.verifies[vid]["state"] == "on_station")
    assert sim.run(120, until=lambda s: s.coord.verifies[vid]["state"] == "looked")
    assert sim.coord.slots[drone].state in ("on_duty", "returning")
    assert any(e["kind"] == "verify_done" for e in sim.coord.events) or sim.coord.slots[drone].state == "returning"


def test_verify_launches_from_the_pad_and_confirmed_hogs_are_herded():
    cfg = FleetConfig(boundary=square(450), max_drones=4,
                      patrol=PatrolConfig(mode="perimeter", interval_min=30))
    sim = FleetSim(cfg, 4)
    sim.run(25 * 60)                                    # between patrols: everyone on the pad
    assert all(s == "ground" for s in sim.states().values())
    lat, lon = FRAME.to_latlon(-250, 200)
    ok, msg, vid = sim.coord.verify(lat, lon, sim.t, "animal")
    assert ok and "launched" in msg
    assert sim.run(300, until=lambda s: s.coord.verifies[vid]["state"] == "on_station")
    sim.coord.finish_verify(vid, "confirmed", "wild boar")
    assert sim.coord.herd is not None
    assert any(e["kind"] == "herd_start" for e in sim.coord.events)


def test_storm_grounds_and_recalls_the_fleet():
    class SimClock:
        t = 0.0

        def __call__(self):
            return self.t

    clk = SimClock()
    gate = WeatherGate(WeatherConfig(), clock=clk)
    sim = FleetSim(patrol_cfg(), 4, weather=gate)
    sim.run(120)
    assert sum(1 for s in sim.states().values() if s == "on_duty") == 4
    gate.report("station", wind_ms=15, gust_ms=21, at=sim.t)
    sim.run(1)
    assert all(s in ("returning", "ground") for s in sim.states().values())
    sim.run(20 * 60)
    assert all(s == "ground" for s in sim.states().values())
    # Still windy at the next patrol time: nobody launches.
    gate.report("station", wind_ms=12, gust_ms=15, at=sim.t)
    sim.run(15 * 60)
    assert all(s == "ground" for s in sim.states().values())
    # Calm for 10 minutes: patrols resume.
    gate.report("station", wind_ms=3, gust_ms=5, at=sim.t)
    sim.run(5)
    gate.report("station", wind_ms=3, gust_ms=5, at=sim.t + 700)
    sim.run(40 * 60, until=lambda s: any(v == "on_duty" for v in s.states().values()))
    assert any(e["kind"] == "patrol_launch" and e["t"] > 40 * 60 for e in sim.coord.events)


def test_patrol_config_validation():
    with pytest.raises(FleetConfigError):
        load_fleet_config({"boundary": square(100), "patrol": {"mode": "wall"}})
    with pytest.raises(FleetConfigError):
        load_fleet_config({"boundary": square(100), "patrol": {"intervall_min": 20}})
    cfg = load_fleet_config({"boundary": square(100), "patrol": {"mode": "perimeter", "interval_min": 20}})
    assert cfg.patrol.interval_min == 20
