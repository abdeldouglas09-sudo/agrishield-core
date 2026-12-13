"""Failsafe tests: shared rules, simulator onboard failsafe, missions and the always-on monitor.

Run:  python -m pytest tests -q
"""

from __future__ import annotations

import time

from agrishield import failsafe
from agrishield.config import DroneConfig, SafetyConfig
from agrishield.failsafe import FailsafeMonitor
from agrishield.geo import destination, haversine_m
from agrishield.mission import MissionRunner, MissionTarget
from agrishield.vehicle import Telemetry
from agrishield.vehicle_sim import SimVehicle

HOME = (31.95, 35.93)
SPEED = 25  # simulator and mission run 25x faster than real time


def wait_for(pred, timeout=20.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def _runner(vehicle, drone=None, **safety):
    drone = drone or DroneConfig(takeoff_alt_m=20, cruise_speed_ms=10, loiter_s=5, arrive_radius_m=3)
    s = SafetyConfig(**{"cooldown_s": 0, **safety})
    changes: list[tuple[str, str]] = []
    r = MissionRunner(vehicle, drone, s, on_change=lambda m: changes.append((m.state, m.reason)), time_scale=SPEED)
    return r, changes


def _airborne(v: SimVehicle, alt=20.0, mode="GUIDED"):
    """Put the simulated drone in the air over home."""
    with v._lock:
        v._t.armed = True
        v._t.rel_alt_m = alt
    v.set_mode(mode)


def _states(changes):
    return [c[0] for c in changes]


# ── Pure rules ────────────────────────────────────────────────────────────────

SQUARE = [[31.951, 35.929], [31.951, 35.931], [31.949, 35.931], [31.949, 35.929]]


def test_polygon_inside_and_distance_outside():
    assert failsafe.point_in_polygon(31.950, 35.930, SQUARE)
    assert failsafe.distance_outside_m(31.950, 35.930, SQUARE) == 0
    lat, lon = destination(31.951, 35.930, 0, 200)  # 200 m north of the top edge
    assert abs(failsafe.distance_outside_m(lat, lon, SQUARE) - 200) < 5


def test_check_critical_battery_lands():
    t = Telemetry(connected=True, lat=HOME[0], lon=HOME[1], rel_alt_m=20, battery_pct=12, armed=True)
    d = failsafe.check(t, HOME, SafetyConfig(), 10, 4 / 60)
    assert d and d.action == "land" and d.kind == "critical_battery"


def test_check_return_threshold_grows_with_distance():
    s = SafetyConfig(rtl_battery_pct=30, land_battery_pct=15)
    near = Telemetry(connected=True, lat=HOME[0], lon=HOME[1], rel_alt_m=20, battery_pct=35, armed=True)
    assert failsafe.check(near, HOME, s, 10, 4 / 60) is None
    far_lat, far_lon = destination(*HOME, 90, 4000)
    far = Telemetry(connected=True, lat=far_lat, lon=far_lon, rel_alt_m=20, battery_pct=35, armed=True)
    d = failsafe.check(far, HOME, SafetyConfig(rtl_battery_pct=30, land_battery_pct=15, max_distance_m=10_000), 10, 4 / 60)
    assert d and d.action == "rtl" and d.kind == "low_battery"  # 35% is above the floor but not enough to get home


def test_check_geofence_altitude_distance_boundary():
    s = SafetyConfig(max_distance_m=500, fence_margin_m=50, max_alt_m=120, boundary=SQUARE, boundary_margin_m=100)
    ok = Telemetry(connected=True, lat=31.950, lon=35.930, rel_alt_m=40, battery_pct=90, armed=True)
    assert failsafe.check(ok, (31.950, 35.930), s, 10, 4 / 60) is None
    high = Telemetry(connected=True, lat=31.950, lon=35.930, rel_alt_m=130, battery_pct=90, armed=True)
    assert failsafe.check(high, (31.950, 35.930), s, 10, 4 / 60).kind == "geofence"
    lat, lon = destination(31.951, 35.930, 0, 300)
    out = Telemetry(connected=True, lat=lat, lon=lon, rel_alt_m=40, battery_pct=90, armed=True)
    assert failsafe.check(out, (31.950, 35.930), s, 10, 4 / 60).kind == "geofence"


def test_drain_estimator_measures_and_resets_on_swap():
    d = failsafe.DrainEstimator(fallback_pct_per_min=4)
    assert abs(d.rate() - 4 / 60) < 1e-9
    for i in range(61):
        d.add(90 - i * 0.1, now=1000 + i)  # 6 %/min
    assert abs(d.rate() * 60 - 6) < 0.2
    d.add(100, now=1062)  # fresh battery
    assert abs(d.rate() - 4 / 60) < 1e-9


# ── Simulator onboard failsafe (the old "keeps flying at low battery" bug) ────


def test_sim_onboard_battery_failsafe_rtl_then_land():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    _airborne(v)
    v.goto(*destination(*HOME, 0, 300), 20)
    with v._lock:
        v._t.battery_pct = SimVehicle.BATT_LOW_PCT + 0.2
    assert wait_for(lambda: v.telemetry().mode == "RTL", 10)
    assert wait_for(lambda: not v.telemetry().armed, 30)
    assert haversine_m(*HOME, v.telemetry().lat, v.telemetry().lon) < 2
    v.stop()


def test_sim_critical_battery_lands_in_place():
    v = SimVehicle(*HOME, speed_factor=50)
    v.start()
    _airborne(v)
    with v._lock:
        v._t.lat, v._t.lon = destination(*HOME, 0, 300)
        v._t.battery_pct = SimVehicle.BATT_CRT_PCT + 0.05
    assert wait_for(lambda: v.telemetry().mode == "LAND", 10)
    assert wait_for(lambda: not v.telemetry().armed, 30)
    assert haversine_m(*HOME, v.telemetry().lat, v.telemetry().lon) > 250  # landed where it was
    v.stop()


def test_sim_pilot_mode_holds_position():
    v = SimVehicle(*HOME, speed_factor=25)
    v.start()
    _airborne(v)
    v.goto(*destination(*HOME, 0, 300), 20)
    v.pilot_set_mode("LOITER")
    p1 = v.telemetry()
    time.sleep(0.5)
    p2 = v.telemetry()
    assert haversine_m(p1.lat, p1.lon, p2.lat, p2.lon) < 0.5
    v.stop()


# ── Missions ──────────────────────────────────────────────────────────────────


def test_mission_returns_home_when_battery_reaches_return_threshold():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    runner, changes = _runner(v, rtl_battery_pct=30, land_battery_pct=15)
    ok, reason, _ = runner.request(MissionTarget(*destination(*HOME, 0, 400), "x", "cam"))
    assert ok, reason
    assert wait_for(lambda: "transit" in _states(changes) and v.telemetry().rel_alt_m > 15, 10)
    time.sleep(0.3)
    with v._lock:
        v._t.battery_pct = 29.5  # at the RTL floor, above the sim's own failsafe (20%)
    assert wait_for(lambda: not runner.busy, 40)
    assert _states(changes)[-2:] == ["returning", "failed"]
    assert "حد العودة" in changes[-1][1]
    t = v.telemetry()
    assert not t.armed and haversine_m(*HOME, t.lat, t.lon) < 2
    v.stop()


def test_mission_lands_in_place_on_critical_battery():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    runner, changes = _runner(v)
    ok, reason, _ = runner.request(MissionTarget(*destination(*HOME, 0, 400), "x", "cam"))
    assert ok, reason
    assert wait_for(lambda: "transit" in _states(changes) and v.telemetry().rel_alt_m > 15, 10)
    time.sleep(0.3)
    with v._lock:
        v._t.battery_pct = 14  # below land_battery_pct (15), above the sim's own critical (10)
    assert wait_for(lambda: not runner.busy, 30)
    assert _states(changes)[-1] == "failed" and "هبوط" in changes[-1][1]
    t = v.telemetry()
    assert not t.armed and haversine_m(*HOME, t.lat, t.lon) > 20  # landed out there, not at home
    v.stop()


def test_mission_follows_onboard_autopilot_rtl_without_fighting_it():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    runner, changes = _runner(v)
    runner.request(MissionTarget(*destination(*HOME, 0, 400), "x", "cam"))
    assert wait_for(lambda: "transit" in _states(changes), 10)
    v.pilot_set_mode("RTL")  # pilot's RTL switch, or the autopilot's own failsafe
    assert wait_for(lambda: not runner.busy, 30)
    assert _states(changes)[-2:] == ["returning", "failed"]
    assert not v.telemetry().armed
    v.stop()


def test_mission_refuses_target_outside_farm_boundary():
    v = SimVehicle(31.950, 35.930)
    v.start()
    runner, _ = _runner(v, boundary=SQUARE, boundary_margin_m=50)
    ok, reason, _ = runner.request(MissionTarget(*destination(31.951, 35.930, 0, 200), "x", "cam"))
    assert not ok and "حدود المزرعة" in reason
    ok, reason, _ = runner.request(MissionTarget(*destination(31.951, 35.930, 0, 20), "x", "cam"))
    assert ok, reason  # just outside the fence is allowed (pushing hogs out)
    runner.stop()
    v.stop()


def test_mission_refuses_trip_the_battery_cannot_finish():
    v = SimVehicle(*HOME)
    v.start()
    drone = DroneConfig(takeoff_alt_m=20, cruise_speed_ms=10, loiter_s=600, arrive_radius_m=3)
    runner, _ = _runner(v, drone)
    with v._lock:
        v._t.battery_pct = 60
    ok, reason, _ = runner.request(MissionTarget(*destination(*HOME, 0, 400), "x", "cam"))
    assert not ok and "لا تكفي" in reason
    v.stop()


def test_follow_target_never_leaves_geofence():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    runner, changes = _runner(v, max_distance_m=300)
    runner.request(MissionTarget(*destination(*HOME, 0, 200), "x", "cam"))
    assert wait_for(lambda: "transit" in _states(changes), 10)
    runner.update_target(*destination(*HOME, 0, 900))
    m = runner.current
    assert m is not None and haversine_m(*HOME, m.target.lat, m.target.lon) < 250
    runner.recall()
    assert wait_for(lambda: not runner.busy, 30)
    v.stop()


def test_link_loss_ends_mission_then_monitor_sends_drone_home():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    runner, changes = _runner(v, link_loss_s=10)
    events = []
    mon = FailsafeMonitor(v, runner.safety, 10, events.append, mission_active=lambda: runner.busy,
                          time_scale=SPEED, period_s=1.0)
    mon.start()
    runner.request(MissionTarget(*destination(*HOME, 0, 450), "x", "cam"))
    assert wait_for(lambda: "transit" in _states(changes), 10)
    v.simulate_link_loss(1.5)  # 1.5 s wall = ~37 s mission time
    assert wait_for(lambda: not runner.busy, 10)
    assert _states(changes)[-1] == "failed" and "انقطع الاتصال" in changes[-1][1]
    assert wait_for(lambda: any(e.kind == "link_restored" and e.action == "rtl" for e in events), 10)
    assert wait_for(lambda: v.telemetry().mode in ("RTL", "LOITER") and not v.telemetry().armed, 30)
    assert any(e.kind == "link_loss" for e in events)
    mon.stop()
    v.stop()


# ── Always-on monitor (no mission running) ────────────────────────────────────


def _monitor(v, events, **safety):
    s = SafetyConfig(**safety)
    mon = FailsafeMonitor(v, s, 10, events.append, time_scale=SPEED, period_s=1.0)
    return mon


def test_monitor_sends_drone_home_on_low_battery_outside_missions():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    _airborne(v)
    v.goto(*destination(*HOME, 90, 200), 20)
    events = []
    mon = _monitor(v, events)
    with v._lock:
        v._t.battery_pct = 29
    mon.start()
    assert wait_for(lambda: v.telemetry().mode == "RTL", 5)
    assert events[0].kind == "low_battery" and events[0].action == "rtl"
    mon.stop()
    v.stop()


def test_monitor_geofence_breach_returns_home():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    _airborne(v)
    with v._lock:
        v._t.lat, v._t.lon = destination(*HOME, 0, 700)
    events = []
    mon = _monitor(v, events, max_distance_m=500, fence_margin_m=50)
    mon.start()
    assert wait_for(lambda: v.telemetry().mode == "RTL", 5)
    assert any(e.kind == "geofence" and e.action == "rtl" for e in events)
    mon.stop()
    v.stop()


def test_monitor_never_commands_while_pilot_flies():
    v = SimVehicle(*HOME, speed_factor=SPEED)
    v.start()
    _airborne(v)
    v.pilot_set_mode("LOITER")
    events = []
    mon = _monitor(v, events)
    with v._lock:
        v._t.battery_pct = 25  # below RTL floor, above the sim's own failsafe
    mon.start()
    assert wait_for(lambda: any(e.kind == "low_battery" for e in events), 5)
    time.sleep(0.3)
    assert v.telemetry().mode == "LOITER"
    assert all(e.action == "none" for e in events)
    assert any(e.kind == "pilot_override" for e in events)
    mon.stop()
    v.stop()
