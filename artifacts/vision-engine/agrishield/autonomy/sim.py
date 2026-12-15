"""End-to-end simulation of the autonomous loop, no hardware.

    SimSounder (moving hogs)  ──▶  perception: structured detections {lat, lon, conf, source}
                                         │  optical confident?  else thermal check
                                         ▼
                              confirmation gate ──▶ MissionRunner(pursue) ──▶ GuardedVehicle ──▶ SimVehicle
                                         │                                                     or mock ArduCopter
                                         └──▶ knowledge Advisor (worker thread) ──▶ alert + bounded tuning

The perception side only ever hands the decision side a dict with a
position, a confidence and the source camera: the same contract the real
camera pipeline (app.py) uses. Hog reactions to the drone are a GUESS (no
published flight-initiation distance for feral hogs and a small electric
quad): they walk toward the crops until the drone is within `flee_radius_m`
and below `flee_alt_m`, then move away from it.

Run it:  python -m agrishield.autonomy.demo  [--night] [--mavlink] [--takeover]
"""

from __future__ import annotations

import math
import random
import threading
import time
from dataclasses import dataclass, field

from ..config import DroneConfig, SafetyConfig
from ..fleet.geometry import LocalFrame, offset
from ..geo import bearing_deg, destination, haversine_m
from ..jsonlog import log_event
from ..mission import MissionRunner, MissionTarget
from ..vehicle_guard import GuardedVehicle
from .config import AutonomyConfig


@dataclass
class SimSounder:
    lat: float
    lon: float
    size: int = 6
    goal: tuple[float, float] | None = None     # where they want to go (the crops)
    walk_ms: float = 0.7                         # 1-3 mph walking pace (knowledge: movement)
    flee_ms: float = 3.0                         # GUESS: trot away, not a 9-13 m/s sprint
    flee_radius_m: float = 45.0                  # GUESS
    flee_alt_m: float = 35.0                     # GUESS: a drone higher than this is ignored
    seed: int = 1
    fled_s: float = 0.0
    rng: random.Random = field(init=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)

    def step(self, dt: float, drone: tuple[float, float, float] | None) -> None:
        if drone is not None and drone[2] > 2.0:
            d = haversine_m(self.lat, self.lon, drone[0], drone[1])
            if d < self.flee_radius_m and drone[2] <= self.flee_alt_m:
                away = bearing_deg(drone[0], drone[1], self.lat, self.lon)
                self.lat, self.lon = destination(self.lat, self.lon, away + self.rng.uniform(-15, 15),
                                                 self.flee_ms * dt)
                self.fled_s += dt
                return
        if self.fled_s > 0:
            return   # GUESS: once chased off they hold in cover instead of walking straight back
        if self.goal is not None and haversine_m(self.lat, self.lon, *self.goal) > 5:
            b = bearing_deg(self.lat, self.lon, *self.goal) + self.rng.uniform(-30, 30)
            self.lat, self.lon = destination(self.lat, self.lon, b, self.walk_ms * dt)

    def detect(self, night: bool) -> dict:
        """What the fixed optical camera reports (structured detection)."""
        jitter = lambda: self.rng.uniform(-2.0, 2.0)  # noqa: E731  metres of position noise
        lat, lon = destination(self.lat, self.lon, self.rng.uniform(0, 360), abs(jitter()))
        conf = self.rng.uniform(0.28, 0.42) if night else self.rng.uniform(0.7, 0.9)
        return {"label": "wild boar", "lat": lat, "lon": lon, "conf": round(conf, 3), "source": "optical",
                "group": self.size}

    def thermal(self) -> dict:
        """The thermal camera's answer at the same spot: a warm, hog-sized body."""
        return {"label": "wild boar", "lat": self.lat, "lon": self.lon, "conf": 0.6, "source": "thermal",
                "warm_body": True}


def confirm(det: dict, thermal_check, min_conf: float) -> tuple[str | None, float]:
    """The optical -> thermal confirmation gate. Returns (confirmed_by, confidence)."""
    if det["conf"] >= min_conf:
        return "optical", det["conf"]
    th = thermal_check()
    log_event("vision", "source_switch", frm="optical", to="thermal", optical_conf=det["conf"],
              verdict="confirmed" if th and th.get("warm_body") else "rejected")
    if th and th.get("warm_body"):
        return "thermal", max(det["conf"], min_conf)
    return None, det["conf"]


def farm(home: tuple[float, float], half_m: float = 250.0) -> tuple[list[list[float]], list[list[list[float]]]]:
    """A square farm around home with a crop field just north-east of the house."""
    f = LocalFrame(*home)
    corners = [(-half_m, -half_m), (half_m, -half_m), (half_m, half_m), (-half_m, half_m)]
    boundary = [list(f.to_latlon(x, y)) for x, y in corners]
    crop = [list(f.to_latlon(x, y)) for x, y in [(20, 20), (120, 20), (120, 120), (20, 120)]]
    return boundary, [crop]


@dataclass
class ScenarioResult:
    outcome: str
    final_state: str
    phases: list
    herd_outside_m: float
    herd_inside: bool
    confirmed_by: str | None
    alerts: list[str]
    advice: dict | None
    landed: bool
    mission: dict

    def summary(self) -> str:
        ph = " -> ".join(p[1] for p in self.phases)
        return (f"confirmed by: {self.confirmed_by}\nphases: {ph}\noutcome: {self.outcome} ({self.final_state})\n"
                f"herd inside farm: {self.herd_inside} (outside by {self.herd_outside_m:.0f} m)\n"
                f"drone landed: {self.landed}")


def run_scenario(
    *,
    vehicle=None,
    home: tuple[float, float] = (31.46, -100.44),
    night: bool = True,
    time_scale: float = 25.0,
    takeover_after_s: float | None = None,
    timeout_s: float = 60.0,
    advisor=None,
    hour: int | None = None,
    on_alert=None,
    herd_kwargs: dict | None = None,
    autonomy_kwargs: dict | None = None,
    runner_out: list | None = None,
) -> ScenarioResult:
    from ..failsafe import distance_outside_m
    from ..vehicle_sim import SimVehicle

    boundary, crops = farm(home)
    safety = SafetyConfig(boundary=boundary, boundary_margin_m=150, cooldown_s=0, max_distance_m=600,
                          max_mission_s=900)
    auto = AutonomyConfig(**{"enabled": True, "protected_zones": crops, "track_confirm_s": 6, "lost_after_s": 20,
                             "max_engage_s": 600, **(autonomy_kwargs or {})})
    drone = DroneConfig(takeoff_alt_m=20, cruise_speed_ms=10, arrive_radius_m=5)
    raw = vehicle or SimVehicle(*home, speed_factor=time_scale)
    own_vehicle = vehicle is None
    v = GuardedVehicle(raw, safety)
    alerts: list[str] = []

    def alert(text: str) -> None:
        alerts.append(text)
        if on_alert:
            on_alert(text)

    runner = MissionRunner(v, drone, safety, on_change=lambda m: alert(f"[{m.state}] {m.reason}"),
                           time_scale=time_scale, autonomy=auto)
    if runner_out is not None:
        runner_out.append(runner)
    f = LocalFrame(*home)
    herd = SimSounder(*f.to_latlon(*offset((0.0, 0.0), 40.0, 180.0)), goal=tuple(f.to_latlon(70, 70)),
                      **(herd_kwargs or {}))
    if own_vehicle:
        raw.start()
    t_end = time.monotonic() + timeout_s
    confirmed_by, advice = None, None
    try:
        if not own_vehicle:
            while not v.telemetry().connected and time.monotonic() < t_end:
                time.sleep(0.1)
        # Perception: watch until a detection is confirmed (optical, else thermal).
        while confirmed_by is None and time.monotonic() < t_end:
            det = herd.detect(night)
            log_event("vision", "frame", camera="optical", source="optical", dets=[det])
            confirmed_by, conf = confirm(det, herd.thermal, safety.min_dispatch_conf)
            herd.step(0.1 * time_scale, None)
            time.sleep(0.1)
        alert(f"hog confirmed by {confirmed_by}: launching autonomously")
        ok, why, m = runner.request(MissionTarget(det["lat"], det["lon"], "wild boar", "optical",
                                                  confidence=conf, mode="pursue", confirmed_by=confirmed_by))
        if not ok:
            raise RuntimeError(f"engagement refused: {why}")
        if advisor is not None:
            def _advise():
                nonlocal advice
                from ..knowledge import Context
                ctx = Context.now(group_size=herd.size, thermal_confirmed=confirmed_by == "thermal",
                                  **({"hour": hour} if hour is not None else {}))
                adv = advisor.advise(ctx)
                runner.tune(**adv.tuning)
                advice = adv.to_dict()
                log_event("decision", "rag_advice", mission=m.id, rules=adv.rules, tuning=adv.tuning,
                          citations=[c["id"] for c in adv.citations])
                alert("knowledge: " + adv.message(2).replace("\n", " "))
            threading.Thread(target=_advise, daemon=True).start()
        started = time.monotonic()
        took_over = False
        while runner.busy and time.monotonic() < t_end:
            t = v.telemetry()
            herd.step(0.1 * time_scale, (t.lat, t.lon, t.rel_alt_m) if t.lat is not None else None)
            d = herd.detect(night)
            runner.update_target(d["lat"], d["lon"], d["conf"], "optical")
            if (takeover_after_s is not None and not took_over
                    and (time.monotonic() - started) * time_scale >= takeover_after_s):
                raw.pilot_set_mode("LOITER")   # ELRS mode switch flipped by the pilot
                took_over = True
                alert("pilot took over with the RC switch")
            time.sleep(0.1)
        if took_over:
            raw.pilot_set_mode("RTL")
        while v.telemetry().armed and time.monotonic() < t_end:
            time.sleep(0.1)
        hist = list(runner.history)
        mission = hist[0] if hist else m
        out = distance_outside_m(herd.lat, herd.lon, boundary)
        return ScenarioResult(mission.outcome or mission.reason, mission.state, mission.phases, out, out == 0.0,
                              confirmed_by, alerts, advice, not v.telemetry().armed, mission.to_dict())
    finally:
        runner.stop()
        if own_vehicle:
            raw.stop()
