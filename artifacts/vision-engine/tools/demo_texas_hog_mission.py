"""End-to-end Texas feral hog mission you can watch on the AI Command page.

A virtual sounder walks from the brush toward a crop field on a simulated
West Texas farm. The night camera is unsure, the thermal camera confirms a
warm hog-sized group, the drone launches on its own, and the tactical brain
(agrishield/autonomy/brain.py) tracks the group, predicts where it will run,
picks a push direction away from the crops, intercepts and herds it out. The
sounder ignores the drone at first (habituated hogs), so the brain has to
escalate to other deterrence tactics. A small second group and a few cattle
are on the farm too, so the threat ranking and the livestock protection
buffers show up on the page.

While it runs, this script serves the same HTTP API as the real engine
(GET /api/drone, /api/drone/ai, /api/drone/health, /api/drone/model, commands)
on port 8090. The api-server polls that address (VISION_ENGINE_URL, default
http://127.0.0.1:8090) and pushes the telemetry and the AI reasoning to the
dashboard over its WebSocket, so the **AI Command** page fills live.
Do not run it at the same time as `python -m agrishield` (both use port 8090).

    # from artifacts/vision-engine
    python tools/demo_texas_hog_mission.py                          # built-in simulated drone, no SITL
    python tools/demo_texas_hog_mission.py --drone tcp:127.0.0.1:5760    # ArduPilot SITL (sim_vehicle.py)
    python tools/demo_texas_hog_mission.py --drone udpin:0.0.0.0:14550   # SITL through MAVProxy --out
    python tools/demo_texas_hog_mission.py --drone mock             # the pymavlink mock ArduCopter

Useful flags: --day (optical confident, no thermal switch), --stubborn-s 0
(hogs react straight away), --no-serve (terminal only), --loop (run again
after each engagement), --speed N (simulation speed-up; only for the built-in
and mock drones, SITL runs in real time).

Safety: every command goes through GuardedVehicle and the failsafe monitor,
exactly like the engine. Only use simulated vehicles with this script: it
invents the hogs, so it must never be pointed at the real F450.
"""

from __future__ import annotations

import argparse
import math
import os
import random
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agrishield import jsonlog  # noqa: E402
from agrishield.autonomy.behavior_texas import Sighting  # noqa: E402
from agrishield.autonomy.config import AutonomyConfig, TexasConfig  # noqa: E402
from agrishield.autonomy.sim import confirm  # noqa: E402
from agrishield.config import DroneConfig, SafetyConfig, load_dotenv  # noqa: E402
from agrishield.failsafe import FailsafeMonitor, distance_outside_m  # noqa: E402
from agrishield.fleet.geometry import LocalFrame  # noqa: E402
from agrishield.geo import bearing_deg, destination, haversine_m  # noqa: E402
from agrishield.jsonlog import log_event  # noqa: E402
from agrishield.mission import MissionRunner, MissionTarget  # noqa: E402
from agrishield.resilience import Resilience  # noqa: E402
from agrishield.vehicle_guard import GuardedVehicle  # noqa: E402

DEFAULT_HOME = (31.4600, -100.4400)   # West Texas (Concho Valley); SITL: sim_vehicle.py -l 31.46,-100.44,580,0
HALF_M = 250.0                        # 500 m x 500 m farm (about 62 acres) centred on the launch point


# ── The farm ──────────────────────────────────────────────────────────────────

def build_farm(home: tuple[float, float]) -> dict:
    """Boundary, crop field and terrain in the brain's config format, all in
    metres east / north of the launch point."""
    f = LocalFrame(*home)
    ll = lambda pts: [[round(v, 7) for v in f.to_latlon(x, y)] for x, y in pts]  # noqa: E731
    h = HALF_M
    boundary = ll([(-h, -h), (h, -h), (h, h), (-h, h)])
    crop = ll([(20, 30), (170, 30), (170, 170), (20, 170)])          # sorghum, north-east of the barn
    terrain = [
        {"kind": "crop", "name": "sorghum field", "points": crop, "value": 1.0},
        # Escape cover just outside the east fence: the brain prefers pushing toward it.
        {"kind": "brush", "name": "mesquite thicket", "points": ll([(270, -200), (420, -200), (420, 60), (270, 60)])},
        # A creek bed along the south side, outside the fence.
        {"kind": "creek", "name": "dry creek", "points": ll([(-300, -300), (0, -285), (300, -300)])},
        # Stock tank inside the farm: do not push the herd through it.
        {"kind": "water", "name": "stock tank", "points": ll([(-160, 60), (-110, 60), (-110, 110), (-160, 110)])},
    ]
    return {"frame": f, "boundary": boundary, "crops": [crop], "terrain": terrain}


# ── Virtual animals ───────────────────────────────────────────────────────────

@dataclass
class Group:
    """A group of animals that moves together. `members` are (east, north)
    offsets in metres and body sizes, so the brain sees individual animals
    (lead sow, piglets) the way a camera would report them."""
    label: str
    lat: float
    lon: float
    members: list[tuple[float, float, float]]
    goal: tuple[float, float] | None = None
    walk_ms: float = 0.7          # 1-3 mph walking pace (knowledge base: movement)
    flee_ms: float = 3.0          # GUESS: trot away, same as autonomy/sim.py
    flee_radius_m: float = 45.0   # GUESS
    flee_alt_m: float = 35.0      # GUESS: a drone higher than this is ignored
    stubborn_s: float = 0.0       # habituated: ignores the drone for this many seconds of pressure
    seed: int = 7
    pressure_s: float = 0.0
    fled_s: float = 0.0
    rng: random.Random = field(init=False)

    def __post_init__(self) -> None:
        self.rng = random.Random(self.seed)

    def step(self, dt: float, drone: tuple[float, float, float] | None) -> None:
        if drone is not None and drone[2] > 2.0 and self.flee_ms > 0:
            d = haversine_m(self.lat, self.lon, drone[0], drone[1])
            if d < self.flee_radius_m and drone[2] <= self.flee_alt_m:
                self.pressure_s += dt
                if self.pressure_s >= self.stubborn_s:
                    away = bearing_deg(drone[0], drone[1], self.lat, self.lon)
                    self.lat, self.lon = destination(self.lat, self.lon, away + self.rng.uniform(-15, 15),
                                                     self.flee_ms * dt)
                    self.fled_s += dt
                    return
                # Habituated: barely moves, keeps rooting.
                self.lat, self.lon = destination(self.lat, self.lon, self.rng.uniform(0, 360), 0.1 * dt)
                return
        if self.fled_s > 0:
            return   # GUESS: once chased off they hold in cover
        if self.goal is not None and haversine_m(self.lat, self.lon, *self.goal) > 5:
            b = bearing_deg(self.lat, self.lon, *self.goal) + self.rng.uniform(-25, 25)
            self.lat, self.lon = destination(self.lat, self.lon, b, self.walk_ms * dt)

    def sightings(self, *, conf: float, thermal: bool | None, source: str) -> list[Sighting]:
        out = []
        for dx, dy, size in self.members:
            dist = math.hypot(dx, dy) + self.rng.uniform(-1.0, 1.0)
            brg = math.degrees(math.atan2(dx, dy))
            lat, lon = destination(self.lat, self.lon, brg, max(dist, 0.0))
            out.append(Sighting(self.label, lat, lon, 0.0, round(conf + self.rng.uniform(-0.04, 0.04), 3), source,
                                size_m=size, thermal=thermal, group=len(self.members)))
        return out


def sounder(frame, stubborn_s: float) -> Group:
    # 5 adults + 3 piglets coming out of the south-east brush toward the sorghum.
    members = [(0, 4, 1.5), (-3, 1, 1.4), (3, 0, 1.4), (-2, -3, 1.3), (2, -4, 1.3),
               (-1, -1, 0.6), (1, -2, 0.55), (0, -5, 0.6)]
    lat, lon = frame.to_latlon(120, -150)
    return Group("feral hog", lat, lon, members, goal=frame.to_latlon(100, 100), stubborn_s=stubborn_s, seed=11)


def second_group(frame) -> Group:
    lat, lon = frame.to_latlon(-200, -60)
    return Group("feral hog", lat, lon, [(0, 0, 1.4), (2, -2, 1.3), (-2, -1, 1.2)], goal=frame.to_latlon(-150, -80),
                 walk_ms=0.3, seed=12)


def cattle(frame) -> Group:
    lat, lon = frame.to_latlon(60, -90)
    return Group("cattle", lat, lon, [(0, 0, 2.4), (6, 3, 2.3), (-5, 4, 2.5)], walk_ms=0.0, flee_ms=0.0, seed=13)


# ── The engine-compatible API the dashboard polls ─────────────────────────────

class _Store:
    def add(self, kind: str, text: str, **data) -> None:
        print(f"  [{kind}] {text}")


class DemoShield:
    """Just enough of agrishield.app.AgriShield for drone_api's routers."""

    def __init__(self, vehicle, missions, failsafe, resilience, data_dir: str, night: bool):
        self.vehicle = vehicle
        self.missions = missions
        self.failsafe = failsafe
        self.resilience = resilience
        self.fleet = None
        self.store = _Store()
        self.night = night
        self.cfg = SimpleNamespace(web=SimpleNamespace(password=""), storage=SimpleNamespace(data_dir=data_dir),
                                   detector=SimpleNamespace(model="yoloe-11s-seg.pt"))

    def refresh_sensors(self) -> dict:
        cams = {"optical-sim": {"kind": "optical", "connected": True, "frame_age_s": 0.1, "fps": 15},
                "thermal-sim": {"kind": "thermal", "connected": True, "frame_age_s": 0.1, "fps": 9}}
        self.resilience.update_sensors(cams)
        return self.resilience.sensors

    def start_patrol(self):
        return False, "patrol is not part of this demo"


def serve(shield: DemoShield, host: str, port: int):
    import uvicorn
    from fastapi import FastAPI

    from agrishield.drone_api import create_drone_router, create_fleet_router

    app = FastAPI(title="AgriShield demo engine", docs_url=None, redoc_url=None)
    app.include_router(create_drone_router(shield))
    app.include_router(create_fleet_router(shield))

    @app.get("/api/status")
    def status() -> dict:
        return {"demo": "texas_hog_mission", "night": shield.night}

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False))
    th = threading.Thread(target=server.run, name="demo-api", daemon=True)
    th.start()
    return server


# ── Vehicle ───────────────────────────────────────────────────────────────────

LOCAL_HOSTS = ("127.0.0.1", "0.0.0.0", "localhost")


def is_simulated(spec: str) -> bool:
    """sim, mock, or a MAVLink address on this machine (SITL). Serial ports
    (COM5, /dev/ttyUSB0: the LR900-F radio) and remote hosts are refused."""
    if spec in ("sim", "mock"):
        return True
    proto, _, rest = spec.partition(":")
    host = rest.rsplit(":", 1)[0] if ":" in rest else ""
    return proto in ("tcp", "udp", "udpin", "udpout") and host in LOCAL_HOSTS


def make_vehicle(spec: str, baud: int, speed: float, home: tuple[float, float]):
    """Returns (vehicle, helper_to_stop_or_None, real_time)."""
    if spec == "sim":
        from agrishield.vehicle_sim import SimVehicle

        return SimVehicle(*home, speed_factor=speed), None, False
    from agrishield.vehicle_mavlink import MavlinkVehicle

    if spec == "mock":
        from agrishield.mock_autopilot import FakeAutopilot

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        v = MavlinkVehicle(f"udpin:127.0.0.1:{port}", baud)
        ap = FakeAutopilot(port, home=home, speed_factor=speed, battery=95)
        return v, ap, False
    # A real MAVLink endpoint: ArduPilot SITL (tcp:127.0.0.1:5760, udpin:0.0.0.0:14550, ...).
    return MavlinkVehicle(spec, baud), None, True


def wait_ready(v, timeout_s: float) -> tuple[float, float] | None:
    """Wait for heartbeat + GPS fix + home; returns home (lat, lon)."""
    t_end = time.monotonic() + timeout_s
    last = ""
    while time.monotonic() < t_end:
        t = v.telemetry()
        msg = (f"connected={t.connected} fix={t.gps_fix} sats={t.gps_sats} mode={t.mode} "
               f"home={'yes' if t.home_lat is not None else 'no'} ready_to_arm={t.ready_to_arm}")
        if msg != last:
            print("  vehicle:", msg)
            last = msg
        if t.connected and (t.gps_fix or 0) >= 3 and t.lat is not None:
            if t.home_lat is not None:
                return t.home_lat, t.home_lon
        time.sleep(0.5)
    return None


# ── One engagement ────────────────────────────────────────────────────────────

def engagement(args, runner: MissionRunner, v, farm: dict, scale: float, advisor) -> dict:
    frame = farm["frame"]
    herd = sounder(frame, args.stubborn_s)
    small = second_group(frame)
    cows = cattle(frame)
    night = not args.day
    dt_wall = 0.2
    t_end = time.monotonic() + args.timeout
    step = lambda drone: [g.step(dt_wall * scale, drone) for g in (herd, small, cows)]  # noqa: E731

    print("\n== perception: watching the south-east brush line")
    confirmed_by, conf, det = None, 0.0, None
    while confirmed_by is None and time.monotonic() < t_end:
        lead = herd.sightings(conf=0.35 if night else 0.8, thermal=None, source="optical")[0]
        det = {"label": "wild boar", "lat": lead.lat, "lon": lead.lon, "conf": lead.confidence, "source": "optical",
               "group": len(herd.members)}
        log_event("vision", "frame", camera="optical-sim", source="optical", dets=[det])
        thermal = lambda: {"label": "wild boar", "lat": herd.lat, "lon": herd.lon, "conf": 0.62,  # noqa: E731
                           "source": "thermal", "warm_body": True}
        confirmed_by, conf = confirm(det, thermal, runner.safety.min_dispatch_conf)
        step(None)
        time.sleep(dt_wall)
    if confirmed_by is None:
        return {"outcome": "never confirmed"}
    print(f"  sounder of {len(herd.members)} confirmed by {confirmed_by} (optical {det['conf']:.2f}): launching on its own")
    runner.explain.add("classify", f"camera alert: {len(herd.members)} hogs moving toward the sorghum, optical "
                                   f"{det['conf']:.2f}, confirmed by {confirmed_by}; launching without waiting "
                                   "for the operator", conf, source=confirmed_by)
    ok, why, m = runner.request(MissionTarget(det["lat"], det["lon"], "wild boar", "optical-sim", confidence=conf,
                                              mode="pursue", confirmed_by=confirmed_by))
    if not ok:
        print("  engagement refused:", why)
        return {"outcome": f"refused: {why}"}
    if advisor is not None:
        def _advise():
            from agrishield.knowledge import Context

            try:
                adv = advisor.advise(Context.now(group_size=len(herd.members),
                                                 thermal_confirmed=confirmed_by == "thermal"))
                runner.tune(**adv.tuning)
                runner.explain.add("phase", "knowledge base: " + adv.message(1).replace("\n", " "), None,
                                   rules=adv.rules)
            except Exception as e:   # advice is optional; the engagement never waits for it
                print("  knowledge advice failed:", e)
        threading.Thread(target=_advise, daemon=True).start()

    last_print, seq = 0.0, runner.explain.last_seq
    while runner.busy and time.monotonic() < t_end:
        t = v.telemetry()
        drone = (t.lat, t.lon, t.rel_alt_m) if t.lat is not None else None
        step(drone)
        src = "thermal-sim" if night else "optical-sim"
        cnf = 0.62 if night else 0.82
        scene = (herd.sightings(conf=cnf, thermal=night or None, source=src)
                 + small.sightings(conf=cnf - 0.05, thermal=night or None, source=src)
                 + cows.sightings(conf=0.8, thermal=night or None, source=src))
        runner.observe_scene(scene)
        lead = scene[0]
        runner.update_target(lead.lat, lead.lon, lead.confidence, src)
        for e in runner.explain.since(seq, 50):
            seq = e["seq"]
            print(f"    AI {e['kind']:>9}: {e['text']}")
        if time.monotonic() - last_print > 3:
            last_print = time.monotonic()
            ai = runner.ai_status(0)
            out = distance_outside_m(herd.lat, herd.lon, farm["boundary"])
            tac = ((ai.get("brain") or {}).get("tactic") or {}).get("tactic")
            print(f"  t+{(time.monotonic() - (t_end - args.timeout)):5.0f}s  phase={ai.get('phase')}  "
                  f"drone alt={t.rel_alt_m or 0:4.0f} m batt={t.battery_pct or 0:3.0f}%  "
                  f"herd {'OUTSIDE by %.0f m' % out if out else 'inside'}  tactic={tac}")
        time.sleep(dt_wall)
    if runner.busy:
        print("  demo timeout: recalling the drone")
        runner.recall()
    while v.telemetry().armed and time.monotonic() < t_end + 300:
        time.sleep(0.5)
    hist = list(runner.history)
    mission = hist[0] if hist else m
    out = distance_outside_m(herd.lat, herd.lon, farm["boundary"])
    return {"outcome": mission.outcome or mission.reason, "state": mission.state,
            "phases": " -> ".join(p[1] for p in mission.phases), "herd_outside_m": round(out),
            "landed": not v.telemetry().armed}


# ── Main ──────────────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python tools/demo_texas_hog_mission.py",
                                 description="Virtual Texas sounder -> tactical brain -> AI Command dashboard")
    ap.add_argument("--drone", default="sim",
                    help="sim (built-in), mock (pymavlink mock ArduCopter), or a MAVLink address for ArduPilot SITL "
                         "such as tcp:127.0.0.1:5760 or udpin:0.0.0.0:14550")
    ap.add_argument("--baud", type=int, default=57600, help="serial baud (only for a serial port; LR900-F = 57600)")
    ap.add_argument("--speed", type=float, default=None,
                    help="simulation speed-up for sim/mock (default 4); SITL always runs at 1")
    ap.add_argument("--day", action="store_true", help="daylight: optical camera is confident, no thermal switch")
    ap.add_argument("--stubborn-s", type=float, default=35.0,
                    help="seconds of drone pressure the sounder ignores before it runs (forces tactic escalation)")
    ap.add_argument("--timeout", type=float, default=900.0, help="give up on one engagement after N wall seconds")
    ap.add_argument("--host", default="0.0.0.0", help="address for the engine API (the api-server polls it)")
    ap.add_argument("--port", type=int, default=8090, help="engine API port (VISION_ENGINE_URL in the api-server)")
    ap.add_argument("--no-serve", action="store_true", help="do not serve the engine API (terminal only)")
    ap.add_argument("--loop", action="store_true", help="run another engagement after each one")
    ap.add_argument("--linger", type=float, default=120.0,
                    help="keep serving the dashboard this many seconds after the last engagement (0 = exit)")
    ap.add_argument("--data", default="data/demo", help="logs and habituation memory go here")
    ap.add_argument("--connect-timeout", type=float, default=180.0,
                    help="seconds to wait for heartbeat + GPS + home (SITL EKF takes ~30-60 s)")
    ap.add_argument("--env", default=str(ROOT / ".env"),
                    help="KEY=VALUE file read first (SESSION_SECRET for the dashboard token); '' to skip")
    args = ap.parse_args(argv)

    if not is_simulated(args.drone):
        print(f"refusing --drone {args.drone}: this script invents hogs, so it only flies sim, mock or a local "
              "SITL address (tcp:127.0.0.1:5760, udpin:0.0.0.0:14550). Fly the real F450 with python -m agrishield.")
        return 2
    if args.env:
        load_dotenv(args.env)   # existing environment variables win
    jsonlog.configure(f"{args.data}/logs")
    v, helper, real_time = make_vehicle(args.drone, args.baud, args.speed or 4.0, DEFAULT_HOME)
    scale = 1.0 if real_time else (args.speed or 4.0)
    if real_time and args.speed not in (None, 1.0):
        print("note: --speed is ignored for SITL (use sim_vehicle.py --speedup and keep this at 1)")
    print(f"drone: {args.drone}  (time scale {scale:g})")
    v.start()
    if helper is not None:
        helper.start()

    try:
        home = wait_ready(v, args.connect_timeout)
        if home is None:
            print("vehicle never became ready (heartbeat + 3D fix + home). Is SITL running and the address right?")
            return 2
        print(f"home: {home[0]:.6f}, {home[1]:.6f}")
        farm = build_farm(home)
        safety = SafetyConfig(boundary=farm["boundary"], boundary_margin_m=150, cooldown_s=0, max_distance_m=700,
                              max_mission_s=900, home_lat=home[0], home_lon=home[1])
        texas = TexasConfig(terrain=farm["terrain"], no_response_s=15.0,
                            habituation_file=f"{args.data}/ai/habituation.json")
        auto = AutonomyConfig(enabled=True, protected_zones=farm["crops"], track_confirm_s=6, lost_after_s=25,
                              max_engage_s=480, texas=texas)
        drone_cfg = DroneConfig(takeoff_alt_m=20, cruise_speed_ms=8, arrive_radius_m=5)
        guarded = GuardedVehicle(v, safety)
        resilience = Resilience(safety, scale)
        runner = MissionRunner(guarded, drone_cfg, safety, lambda m: print(f"  mission [{m.state}] {m.reason}"),
                               time_scale=scale, autonomy=auto, resilience=resilience)
        failsafe = FailsafeMonitor(guarded, safety, drone_cfg.cruise_speed_ms,
                                   lambda e: print(f"  FAILSAFE {e.to_dict()}"),
                                   mission_active=lambda: runner.busy, time_scale=scale, resilience=resilience)
        failsafe.start()
        shield = DemoShield(guarded, runner, failsafe, resilience, args.data, night=not args.day)
        server = None
        if not args.no_serve:
            # A simulator demo: without SESSION_SECRET it runs as an open
            # development engine, and then only on this computer.
            if not os.environ.get("SESSION_SECRET") and not os.environ.get("AGRISHIELD_ENV"):
                os.environ["AGRISHIELD_ENV"] = "development"
            from agrishield.drone_api import effective_host

            host = effective_host(SimpleNamespace(web=SimpleNamespace(host=args.host, password="")))
            server = serve(shield, host, args.port)
            print(f"engine API on http://127.0.0.1:{args.port}/api/drone  "
                  f"(token auth {'on' if os.environ.get('SESSION_SECRET') else 'OFF: set SESSION_SECRET'})")
            print("open the dashboard -> AI Command")
            time.sleep(2.0)   # let the api-server's 2 Hz poll pick the engine up before the action starts
        advisor = None
        try:
            from agrishield.knowledge import Advisor

            advisor = Advisor()
        except Exception as e:   # the demo still runs without the knowledge base
            print("knowledge base not loaded:", e)

        while True:
            res = engagement(args, runner, guarded, farm, scale, advisor)
            print("\n== result")
            for k, val in res.items():
                print(f"  {k}: {val}")
            jsonlog.flush()
            if not args.loop:
                break
            time.sleep(5)
        if server is not None and args.linger > 0:
            print(f"\nserving the dashboard for {args.linger:.0f} s more (Ctrl+C to quit)")
            time.sleep(args.linger)
        failsafe.stop()
        runner.stop()
        if server is not None:
            server.should_exit = True
        return 0 if str(res.get("outcome")) == "pushed_out" else 1
    except KeyboardInterrupt:
        print("\nstopped")
        return 130
    finally:
        if helper is not None:
            helper.stop()
        v.stop()


if __name__ == "__main__":
    sys.exit(main())
