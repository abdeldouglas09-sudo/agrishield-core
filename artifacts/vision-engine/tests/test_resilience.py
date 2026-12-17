"""Edge-case resilience (resilience.py) wired into the failsafe rules, the
missions and the dashboard API. Simulation only."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from agrishield import failsafe
from agrishield.app import AgriShield
from agrishield.config import AppConfig, CameraConfig, DroneConfig, SafetyConfig
from agrishield.drone_api import TOKEN_HEADER, shared_token
from agrishield.failsafe import FailsafeMonitor, return_need_pct
from agrishield.geo import destination
from agrishield.mission import MissionRunner, MissionTarget
from agrishield.resilience import Resilience, headwind_factor
from agrishield.vehicle import Telemetry
from agrishield.vehicle_sim import SimVehicle
from agrishield.web import create_web_app

HOME = (31.46, -100.44)


def wait_for(pred, timeout=30.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


def airborne(**kw) -> Telemetry:
    base = dict(connected=True, lat=HOME[0], lon=HOME[1], rel_alt_m=30, battery_pct=80, armed=True, mode="GUIDED",
                gps_fix=3, gps_sats=12, home_lat=HOME[0], home_lon=HOME[1])
    base.update(kw)
    return Telemetry(**base)


def test_flapping_link_is_unstable_and_sends_the_drone_home():
    s = SafetyConfig()
    r = Resilience(s)
    t = 0.0
    for _ in range(3):
        r.update(airborne(connected=True), None, t)
        r.update(airborne(connected=False), None, t + 1)
        t += 5
    r.update(airborne(connected=True), None, t)
    assert r.link_state == "flapping"
    d = failsafe.check(airborne(), HOME, s, 10, 0.07, resilience=r)
    assert d is not None and d.kind == "link_unstable" and d.action == "rtl"
    assert any("الاتصال" in b for b in r.launch_blockers())
    # Old dropouts age out.
    r.update(airborne(), None, t + 120)
    assert r.link_state == "ok"


def test_packet_loss_marks_link_degraded():
    r = Resilience(SafetyConfig())
    r.update(airborne(), {"packets_received": 1000, "packets_lost": 0}, 0)
    r.update(airborne(), {"packets_received": 1100, "packets_lost": 150}, 10)
    assert r.loss_pct_recent == pytest.approx(60.0) and r.link_state == "degraded"


def test_wind_raises_the_return_margin_and_gusts_abort():
    s = SafetyConfig()
    r = Resilience(s)
    calm = return_need_pct(400, 30, s, 10, 0.07, resilience=r)
    for i in range(20):
        r.update(airborne(wind_speed_ms=6.0 + (4 if i == 10 else 0)), None, i)
    assert r.wind_margin(10) > s.wind_margin
    assert return_need_pct(400, 30, s, 10, 0.07, resilience=r) > calm
    assert headwind_factor(10, 5) == pytest.approx(2.0)
    assert failsafe.check(airborne(), HOME, s, 10, 0.07, resilience=r) is None   # 6 m/s, gust 10: fly on
    r.update(airborne(wind_speed_ms=16.0), None, 21)
    d = failsafe.check(airborne(), HOME, s, 10, 0.07, resilience=r)
    assert d is not None and d.kind == "gust_abort"
    assert any("الرياح" in b for b in r.launch_blockers())


def test_battery_heat_and_cold():
    s = SafetyConfig()
    r = Resilience(s)
    r.update(airborne(battery_temp_c=62.0), None, 0)
    d = failsafe.check(airborne(), HOME, s, 10, 0.07, resilience=r)
    assert d is not None and d.kind == "battery_hot"
    r.update(airborne(battery_temp_c=4.0), None, 1)
    assert r.extra_reserve_pct() == s.cold_reserve_pct
    assert return_need_pct(0, 0, s, 10, 0.07, resilience=r) == pytest.approx(s.return_reserve_pct + s.cold_reserve_pct)


def test_fence_lookahead_turns_before_the_fence():
    s = SafetyConfig(max_distance_m=500, fence_margin_m=50, fence_lookahead_s=3)
    r = Resilience(s)
    lat, lon = destination(*HOME, 90.0, 530.0)   # 20 m inside the hard limit
    out = airborne(lat=lat, lon=lon, heading_deg=90.0, groundspeed_ms=12.0)
    d = failsafe.check(out, HOME, s, 10, 0.07, resilience=r)
    assert d is not None and d.kind == "geofence_predicted"
    back = airborne(lat=lat, lon=lon, heading_deg=270.0, groundspeed_ms=12.0)
    assert failsafe.check(back, HOME, s, 10, 0.07, resilience=r) is None


def test_stale_thermal_feed_is_reported():
    r = Resilience(SafetyConfig(camera_stale_s=5))
    r.update_sensors({"optical": {"kind": "optical", "connected": True, "frame_age_s": 0.1, "fps": 25},
                      "thermal": {"kind": "thermal", "connected": True, "frame_age_s": 9.0, "fps": 0}})
    assert r.thermal_ok() is False and r.sensors["thermal"]["stale"]
    r.update_sensors({"thermal": {"kind": "thermal", "connected": True, "frame_age_s": 0.5, "fps": 9}})
    assert r.thermal_ok() is True


def test_monitor_reports_flapping_and_status_has_resilience():
    class Flaky:
        kind = "sim"

        def __init__(self):
            self.c = True

        def telemetry(self):
            return airborne(connected=self.c, armed=False)

        def link_health(self):
            return {"packets_received": 10, "packets_lost": 0}

        def set_mode(self, m):
            return True

    v = Flaky()
    s = SafetyConfig(link_loss_s=100)
    mon = FailsafeMonitor(v, s, 10, resilience=Resilience(s))
    for _ in range(3):
        v.c = True
        mon.evaluate()
        v.c = False
        mon.evaluate()
    v.c = True
    mon.evaluate()
    assert any(e.kind == "link_flapping" for e in mon.events)
    assert mon.status()["resilience"]["link_state"] == "flapping"


def test_mission_returns_when_the_battery_overheats():
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0)
    res = Resilience(s, time_scale=20)
    v = SimVehicle(*HOME, speed_factor=20)
    v.start()
    runner = MissionRunner(v, DroneConfig(takeoff_alt_m=15, loiter_s=60), s, time_scale=20, resilience=res)
    try:
        lat, lon = destination(*HOME, 45.0, 150.0)
        ok, why, m = runner.request(MissionTarget(lat, lon, "hog", "cam"))
        assert ok, why
        assert wait_for(lambda: m.state == "on_station", 30)
        v._set_extra(battery_temp_c=63.0)
        res.update(v.telemetry(), None)
        assert wait_for(lambda: m.state in ("returning", "failed"), 10)
        assert "حرارة البطارية" in m.reason
    finally:
        runner.stop()
        v.stop()


def test_launch_refused_in_strong_wind():
    s = SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0)
    res = Resilience(s)
    res.update(airborne(armed=False, rel_alt_m=0, wind_speed_ms=13.0), None, 0)
    v = SimVehicle(*HOME)
    runner = MissionRunner(v, DroneConfig(), s, resilience=res)
    ok, why, _ = runner.request(MissionTarget(*destination(*HOME, 0, 100), "hog", "cam"))
    assert not ok and "الرياح" in why


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "s")
    cfg = AppConfig(
        cameras=[CameraConfig(name="cam", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1])],
        drone=DroneConfig(type="sim", takeoff_alt_m=15, loiter_s=2),
        safety=SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0),
    )
    cfg.storage.data_dir = str(tmp_path)
    v = SimVehicle(*HOME, speed_factor=20)
    shield = AgriShield(cfg, vehicle=v, time_scale=20)
    shield.start()
    yield TestClient(create_web_app(shield)), shield, {TOKEN_HEADER: shared_token("s")}
    shield.stop()


def test_api_exposes_ai_health_and_model(api, tmp_path):
    client, shield, h = api
    body = client.get("/api/drone", headers=h).json()
    assert body["ai"]["enabled"] is False and body["health"]["resilience"]["link_state"] in ("ok", "unknown")
    ai = client.get("/api/drone/ai?since=0", headers=h).json()
    assert ai["active"] is False and ai["explanations"] == []
    shield.missions.explain.add("safety", "test entry")
    ai = client.get("/api/drone/ai?since=0", headers=h).json()
    assert ai["explanations"][0]["text"] == "test entry" and ai["last_seq"] == 1
    assert client.get(f"/api/drone/ai?since={ai['last_seq']}", headers=h).json()["explanations"] == []
    health = client.get("/api/drone/health", headers=h).json()
    assert health["failsafe"]["resilience"]["limits"]["gust_abort_ms"] == 15.0
    model = client.get("/api/drone/model", headers=h).json()
    assert set(model["missing"]) == {"dataset", "training", "bench"}
    assert client.get("/api/drone/ai").status_code == 401


def test_only_the_headwind_component_counts_when_directions_are_known():
    s = SafetyConfig()
    r = Resilience(s)
    for i in range(5):
        r.update(airborne(wind_speed_ms=8.0, wind_dir_deg=90.0), None, i)   # wind FROM the east
    assert r.wind_margin(10, track_deg=90.0) == pytest.approx(10 / 2 - 1)   # flying home into it (capped at 80 %)
    assert r.wind_margin(10, track_deg=270.0) == s.wind_margin               # tailwind home: base margin
    assert r.wind_margin(10) == r.wind_margin(10, track_deg=90.0)            # unknown course: worst case


def test_noisy_first_fixes_do_not_invent_a_heading():
    from agrishield.autonomy.behavior_texas import fit_motion
    assert fit_motion([(0.0, 0.0, 0.0), (1.0, 3.0, -2.0)], 12) == (0.0, 0.0)
