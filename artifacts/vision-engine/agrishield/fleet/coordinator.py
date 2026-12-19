"""Fleet coordinator: keeps every sector watched and runs herding.

Call `step(now)` periodically (every `tick_s`). It never blocks, so the same
loop runs the stepped simulator in tests and real drones over MAVLink
(`run_forever` wraps it in a thread for the real system).

Per-drone states:

    ground      landed, charging; ready when battery and temperature allow
    launching   GUIDED + arm + takeoff, waiting for patrol altitude
    to_station  flying to its sector (or to relieve another drone)
    on_duty     patrolling its sector loop
    herding     part of a herding formation
    returning   RTL (battery, handover done, recall, autopilot failsafe)
    pilot       a pilot switched to a manual mode: we never command it again
                until it has landed
    lost        no telemetry for `link_loss_s`; the autopilot's own failsafe
                (FS_GCS / FS_THR) is trusted to bring it home
    fault       the autopilot refused a launch; left alone until clear_fault()
    verifying   gone to look at something a camera could not confirm
                (camera -> drone handoff); resumes its patrol or goes home after

Patrol modes (fleet.patrol.mode):

    sectors     original: drones hold sectors around the clock with battery handover
    perimeter   scheduled "wall" patrols: every interval_min a patrol launches,
                each drone sweeps one arc of the fence line and flies home to
                charge (perimeter.py)

Weather: with a WeatherGate attached, no drone launches while the gate says
no_launch, and every airborne drone is sent home when it says recall.

Safety rules match mission.py: the pilot always wins, and low battery or link
loss always beat coverage.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable

from .. import failsafe
from ..config import SafetyConfig
from .. import profiles
from ..runtime_env import is_production
from ..telemetry_validity import problems as telemetry_problems
from ..vehicle import CONFIRMS, Vehicle, send_mode
from . import energy, handover, herding
from .config import FleetConfig
from .geometry import XY, dist
from .perimeter import Arc, PerimeterPlan, plan_perimeter, split_arcs
from .sectors import FleetPlan, Sector, capacity_report, plan_fleet, resplit

log = logging.getLogger(__name__)

# Shared with mission.py: never command in a pilot mode, never override the
# autopilot's own recovery modes. Any other non-GUIDED mode (AUTO, BRAKE, ...)
# means something else is flying the drone, so it is treated like a pilot.
PILOT_MODES = failsafe.PILOT_MODES
FAILSAFE_MODES = failsafe.RECOVERY_MODES
AIRBORNE_MANAGED = {"launching", "to_station", "on_duty", "herding", "verifying"}

# Safety review item 4: a recovery command is only "done" when telemetry shows
# the mode. Until then the drone is "recovering" (supervised, never shown as
# returning / pilot). Refused or unconfirmed rungs escalate down the ladder;
# the last rung is retried until the drone lands or a pilot takes it.
RECOVERY_CONFIRM_S = 8.0
RECOVERY_RETRY_S = 5.0
RECOVERY_LADDERS = {"RTL": ("RTL", "LAND"), "LAND": ("LAND",), "HOLD": ("HOLD",)}
GOTO_RESEND_S = 2.0
ARRIVE_M = 8.0
LAUNCH_TIMEOUT_S = 90.0
HERD_MIN_BATTERY_S = 180.0


@dataclass
class Slot:
    id: str
    vehicle: Vehicle
    state: str = "ground"
    sector: str | None = None
    relieving: str | None = None       # id of the drone this one is replacing
    relieved_by: str | None = None
    target: XY | None = None
    patrol_idx: int = 0
    last_goto: float = -1e9
    since: float = 0.0
    lost_since: float | None = None
    overlap_since: float | None = None
    join_herd: bool = False
    relief_requested: bool = False
    note: str = ""
    # Perimeter patrol
    arc: Arc | None = None
    arc_passes_left: int = 0
    arc_reversed: bool = False
    # Verify look
    verify_id: int | None = None
    verify_point: XY | None = None
    verify_arrived: float | None = None
    resume_state: str | None = None     # what to go back to after the look
    pending: dict | None = None         # recovery command awaiting telemetry confirmation

    def to_dict(self) -> dict:
        return {"id": self.id, "state": self.state, "sector": self.sector, "relieving": self.relieving,
                "relieved_by": self.relieved_by, "note": self.note, "arc": self.arc.name if self.arc else None,
                "verify_id": self.verify_id}


@dataclass
class Herd:
    pos: XY
    seen_at: float
    started_at: float
    drones: list[str] = field(default_factory=list)
    push_deg: float | None = None


def fleet_safety(cfg: FleetConfig, plan: FleetPlan) -> SafetyConfig:
    """Per-drone rules from failsafe.py, sized to this farm. The fleet's own
    handover threshold normally sends drones home first; these are the
    backstop (critical LAND, geofence, minimum RTL level). The same rules feed
    every fleet drone's GuardedVehicle (safety review item 2)."""
    spec = cfg.spec
    hlat, hlon = plan.frame.to_latlon(*plan.home)
    reach = max(dist(plan.home, p) for p in plan.boundary)
    return SafetyConfig(
        home_lat=hlat, home_lon=hlon, max_distance_m=reach + cfg.herding.exit_margin_m + 100.0,
        rtl_battery_pct=spec.reserve_pct, land_battery_pct=max(5.0, spec.reserve_pct - 7.0),
        return_reserve_pct=spec.reserve_pct * 0.5,
        fallback_drain_pct_per_min=energy.drain_pct_per_s(spec) * 60.0,
        boundary=[list(p) for p in cfg.boundary], link_loss_s=cfg.link_loss_s,
    )


class FleetCoordinator:
    def __init__(self, vehicles: dict[str, Vehicle], cfg: FleetConfig,
                 on_event: Callable[[dict], None] | None = None, safety: SafetyConfig | None = None,
                 weather=None):
        self.cfg = cfg
        self.spec = cfg.spec
        self.plan: FleetPlan = plan_fleet(cfg, available=len(vehicles))
        self.safety = safety or self._default_safety()
        self.frame = self.plan.frame
        self.protected = [[self.frame.to_xy(p[0], p[1]) for p in z] for z in cfg.protected_zones]
        self.slots = {vid: Slot(vid, v) for vid, v in vehicles.items()}
        self.sectors: dict[str, Sector] = {}
        self.herd: Herd | None = None
        self.on_event = on_event
        self.events: deque[dict] = deque(maxlen=500)
        self.now = 0.0
        self.running = False
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self.uncovered_s: dict[str, float] = {}
        self._ever_covered: set[str] = set()
        self.weather = weather              # agrishield.weather.WeatherGate or None
        self.weather_state = "ok"
        self._profile_warned = False
        self.perimeter: PerimeterPlan | None = None
        if cfg.patrol.mode == "perimeter":
            self.perimeter = plan_perimeter(self.plan.boundary, self.plan.home, self.spec, cfg.patrol,
                                            len(vehicles), cfg.wind_speed_ms, cfg.wind_from_deg)
        self.next_patrol_at: float | None = None
        self.pending_arcs: list[Arc] = []
        self.patrols: list[dict] = []       # start time, arcs launched, late by
        self.verifies: dict[int, dict] = {}
        self._verify_seq = 0
        # True when run_forever drives the clock (time.monotonic): the weather
        # gate then uses its own wall clock instead of the coordinator's `now`.
        self._realtime = False

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self, now: float) -> None:
        with self._lock:
            self.now = now
            self.running = True
            if self.perimeter is not None:
                self.next_patrol_at = now
                self._event("fleet_start", None,
                            f"perimeter patrols every {self.cfg.patrol.interval_min:.0f} min, "
                            f"{self.perimeter.drones_per_patrol} drone(s) per patrol",
                            plan=self.perimeter.summary())
                for w in self.perimeter.warnings:
                    self._event("plan_warning", None, w)
                return
            self._set_sectors(resplit(self.plan, self.plan.active, self.cfg))
            self._event("fleet_start", None, f"{self.plan.active} sector(s), {self.plan.spares} spare(s)",
                        plan=self.plan.summary())

    def recall_all(self, reason: str = "operator recall") -> None:
        """Every managed drone flies home and patrols pause until resume()."""
        with self._lock:
            self.running = False
            self.herd = None
            self.pending_arcs = []
            for s in self.slots.values():
                if s.state in AIRBORNE_MANAGED:
                    self._rtl(s, reason)
            self._event("fleet_paused", None, reason)

    def resume(self, now: float | None = None) -> None:
        """Restart patrols after recall_all() (a perimeter patrol launches now)."""
        with self._lock:
            if self.running:
                return
            self.start(self.now if now is None else now)

    def patrol_now(self) -> tuple[bool, str]:
        """Perimeter mode: start the next patrol round on the next tick."""
        with self._lock:
            if self.perimeter is None:
                return False, "not in perimeter patrol mode"
            if not self.running:
                return False, "patrols are paused (resume first)"
            self.next_patrol_at = self.now
            return True, "patrol starts now"

    def command_drone(self, drone_id: str, command: str) -> tuple[bool, str]:
        """Operator command for one drone: rtl, land, hold or clear_fault.
        rtl/land/hold take the drone out of the fleet's hands until it lands."""
        with self._lock:
            s = self.slots.get(drone_id)
            if s is None:
                return False, f"unknown drone {drone_id}"
            if command == "clear_fault":
                if s.state != "fault":
                    return False, f"{drone_id} is not in fault"
                self._release(s, "ground", "fault cleared by operator")
                return True, "fault cleared"
            if command == "rtl":
                ok = self._recover(s, "RTL", "returning", "operator RTL")
            elif command == "land":
                ok = self._recover(s, "LAND", "returning", "operator LAND")
            elif command == "hold":
                # The operator has the drone once BRAKE/LOITER is confirmed:
                # never commanded again until landed.
                ok = self._recover(s, "HOLD", "pilot", "operator HOLD")
            else:
                return False, f"unknown command {command}"
            return ok, "ok" if ok else "autopilot refused"

    def engage_herd(self, lat: float, lon: float, now: float) -> tuple[bool, str]:
        """Start herding a confirmed hog group seen at (lat, lon)."""
        with self._lock:
            pos = self.frame.to_xy(lat, lon)
            if self.herd is not None:
                self.herd.pos, self.herd.seen_at = pos, now
                return True, "herd position updated"
            if not self.running:
                return False, "fleet paused by operator"
            avail = [s for s in self.slots.values() if s.state in ("on_duty", "to_station") and not s.relieved_by
                     and self._battery_ok_for_herd(s)]
            avail.sort(key=lambda s: dist(self._pos(s) or self.plan.home, pos))
            team = avail[:3]
            # Charged spares on the ground join as flankers so the on-duty
            # sectors are not all stripped.
            joiners = []
            while len(team) + len(joiners) < 3:
                spare = self._pick_ready(pos, exclude_ids={j.id for j in joiners})
                if spare is None:
                    break
                joiners.append(spare)
            if not team and not joiners:
                return False, "no drone on duty with enough battery and no charged spare"
            self.herd = Herd(pos, now, now, [s.id for s in team])
            for i, s in enumerate(team):
                s.state, s.since, s.note = "herding", now, ("driver" if i == 0 else "flank")
                s.last_goto = -1e9
            for j in joiners:
                self._launch(j, None, join_herd=True)
            self._event("herd_start", None, f"herding with {[s.id for s in team]}"
                        + (f", launching {[j.id for j in joiners]} to join" if joiners else ""))
            return True, "herding"

    def update_herd(self, lat: float, lon: float, now: float) -> None:
        with self._lock:
            if self.herd is not None:
                self.herd.pos, self.herd.seen_at = self.frame.to_xy(lat, lon), now

    def clear_fault(self, drone_id: str) -> None:
        self.command_drone(drone_id, "clear_fault")

    def status(self) -> dict:
        with self._lock:
            out = {"running": self.running, "sectors": [s.summary() for s in self.sectors.values()],
                   "drones": [], "herd": None, "uncovered_s": {k: round(v) for k, v in self.uncovered_s.items()},
                   "capacity": capacity_report(self.cfg, self.plan)}
            for s in self.slots.values():
                t = s.vehicle.telemetry()
                d = s.to_dict()
                d.update(battery_pct=t.battery_pct, lat=t.lat, lon=t.lon, alt_m=t.rel_alt_m, mode=t.mode,
                         connected=t.connected, armed=t.armed, heading_deg=t.heading_deg,
                         groundspeed_ms=t.groundspeed_ms, gps_fix=t.gps_fix, gps_sats=t.gps_sats,
                         battery_temp_c=getattr(t, "battery_temp_c", None), kind=s.vehicle.kind,
                         # Item 8: simulated charging is never mistaken for a real battery reading.
                         charge_source="simulated" if s.vehicle.kind in ("sim", "stepped-sim") else "telemetry",
                         battery_age_s=getattr(t, "battery_age_s", None))
                out["drones"].append(d)
            if self.herd:
                lat, lon = self.frame.to_latlon(*self.herd.pos)
                out["herd"] = {"lat": lat, "lon": lon, "drones": self.herd.drones, "push_deg": self.herd.push_deg}
            out["weather"] = self.weather_state
            out["mode"] = "perimeter" if self.perimeter is not None else "sectors"
            out["interval_min"] = self.cfg.patrol.interval_min
            out["home"] = list(self.frame.to_latlon(*self.plan.home))
            out["boundary"] = self.cfg.boundary_latlon()
            if self.perimeter is not None:
                out["perimeter"] = self.perimeter.summary()
                out["next_patrol_in_s"] = None if self.next_patrol_at is None else round(self.next_patrol_at - self.now)
                out["patrols"] = self.patrols[-10:]
            out["verifies"] = list(self.verifies.values())[-10:]
            return out

    def verify(self, lat: float, lon: float, now: float, label: str = "") -> tuple[bool, str, int | None]:
        """Camera -> drone handoff: send the best drone to look at (lat, lon).
        Prefers a drone already in the air (it diverts, then resumes); else
        launches a charged one from the pad."""
        with self._lock:
            pt = self.frame.to_xy(lat, lon)
            self._verify_seq += 1
            vid = self._verify_seq
            busy = [s for s in self.slots.values() if s.state in ("verifying", "launching")
                    and s.verify_point is not None and dist(s.verify_point, pt) < 60.0]
            if busy:
                return True, f"{busy[0].id} is already looking there", busy[0].verify_id
            if not self.running:
                return False, "fleet paused by operator", None
            air = [s for s in self.slots.values() if s.state in ("on_duty", "to_station") and not s.relieved_by
                   and not s.relieving and self._battery_ok_for_trip(s, pt)]
            if air:
                s = min(air, key=lambda o: dist(self._pos(o) or self.plan.home, pt))
                s.resume_state = s.state
                self._start_verify(s, vid, pt, label)
                return True, f"{s.id} diverted to verify", vid
            spare = self._pick_ready(pt)
            if spare is None:
                why = "weather" if not self._launch_allowed() else "no drone in the air with battery and none charged"
                self.verifies[vid] = {"id": vid, "label": label, "state": "refused", "reason": why, "drone": None}
                self._prune_verifies()
                self._event("verify_refused", None, why)
                return False, why, None
            self._launch(spare, None)
            if spare.state != "launching":
                self.verifies[vid] = {"id": vid, "label": label, "state": "refused", "reason": "launch refused",
                                      "drone": spare.id}
                return False, "launch refused", None
            spare.resume_state = None
            self._start_verify(spare, vid, pt, label, launching=True)
            return True, f"{spare.id} launched to verify", vid

    def finish_verify(self, vid: int, result: str, label: str | None = None) -> None:
        """Report what the drone camera saw: result 'confirmed' or 'not_found'.
        A confirmed hog group is herded straight away."""
        with self._lock:
            v = self.verifies.get(vid)
            if v is None or "lat" not in v:
                return
            v["state"], v["result_label"] = result, label
            self._event("verify_result", v.get("drone"), f"{result} {label or ''}".strip())
            if result == "confirmed" and label and self._is_hog(label) and self.herd is None:
                lat, lon = v["lat"], v["lon"]
                self.engage_herd(lat, lon, self.now)

    @staticmethod
    def _is_hog(label: str) -> bool:
        return label.lower() in ("wild boar", "hog", "boar", "feral pig", "wild pig")

    def run_forever(self) -> threading.Thread:
        """Real-time loop for real drones."""
        self._realtime = True

        def loop():
            self.start(time.monotonic())
            while not self._stop.wait(self.cfg.tick_s):
                try:
                    self.step(time.monotonic())
                except Exception:
                    log.exception("fleet step failed")
        th = threading.Thread(target=loop, name="fleet", daemon=True)
        th.start()
        return th

    def stop(self) -> None:
        self._stop.set()
        self.recall_all("software shutdown")

    # ── Tick ──────────────────────────────────────────────────────────────────

    def step(self, now: float) -> None:
        with self._lock:
            dt = max(0.0, now - self.now)
            self.now = now
            self._weather_step()
            for s in self.slots.values():
                self._safety(s)
            if self.running and self.perimeter is not None:
                self._patrol_schedule()
            elif self.running:
                self._rebalance()
                self._handover()
                self._fill_vacancies()
            if self.herd is not None:
                self._herd_step()
            for s in self.slots.values():
                self._fly(s)
            self._track_coverage(dt)

    # ── Safety (runs first, every tick, for every drone) ─────────────────────

    def _safety(self, s: Slot) -> None:
        t = s.vehicle.telemetry()
        if not t.connected:
            if s.lost_since is None:
                s.lost_since = self.now
            elif self.now - s.lost_since > self.cfg.link_loss_s and s.state not in ("ground", "lost"):
                self._release(s, "lost", "link lost: autopilot failsafe brings it home")
            return
        if s.lost_since is not None:
            s.lost_since = None
            if s.state == "lost":
                self._release(s, "returning" if t.armed else "ground", "link restored")
        if s.state == "fault":
            return
        if s.state == "recovering":
            self._recovery_step(s, t)
            return
        if s.state in ("returning", "pilot", "lost"):
            if not t.armed:
                self._release(s, "ground", "landed")
            elif s.state == "returning":
                self._shared_failsafe(s, t)    # critical battery: land in place
            return
        if s.state == "ground" and t.armed and t.rel_alt_m > 2.0:
            self._release(s, "pilot", "airborne without being launched by the fleet")
            return
        if s.state not in AIRBORNE_MANAGED:
            return
        if s.state != "launching" or self.now - s.since > 3.0:
            if t.mode in FAILSAFE_MODES:
                self._release(s, "returning", f"autopilot switched to {t.mode}")
                return
            if t.mode != "GUIDED":
                self._release(s, "pilot", f"pilot took control ({t.mode})")
                return
        if self._shared_failsafe(s, t):
            return
        temp = getattr(t, "battery_temp_c", None)
        if temp is not None and temp > self.spec.max_flight_temp_c:
            self._rtl(s, f"battery {temp:.0f}C over flight limit")
            return
        pos = self._pos(s)
        if pos is None or t.battery_pct is None:
            return
        th = self._thresholds(s, pos)
        if t.battery_pct <= th.must_leave_pct:
            self._rtl(s, f"battery {t.battery_pct:.0f}% at return threshold {th.must_leave_pct:.0f}%")

    def _default_safety(self) -> SafetyConfig:
        return fleet_safety(self.cfg, self.plan)

    def _shared_failsafe(self, s: Slot, t) -> bool:
        """Apply failsafe.check(); True when it took the drone off duty."""
        if not t.armed or t.rel_alt_m <= 2.0:
            return False
        hlat, hlon = self.plan.frame.to_latlon(*self.plan.home)
        d = failsafe.check(t, (hlat, hlon), self.safety, self.spec.cruise_speed_ms, energy.drain_pct_per_s(self.spec))
        if d is None:
            return False
        if d.action == "land":
            if t.mode != "LAND":
                self._event("failsafe", s.id, d.reason)
                self._recover(s, "LAND", "returning", f"{d.kind}: land now")
            return True
        if s.state in AIRBORNE_MANAGED:
            self._event("failsafe", s.id, d.reason)
            self._rtl(s, d.kind)
            return True
        return False

    # ── Sector management ────────────────────────────────────────────────────

    def _set_sectors(self, secs: list[Sector]) -> None:
        old = self.sectors
        self.sectors = {s.name: s for s in secs}
        if old and set(old) != set(self.sectors):
            self._event("resector", None, f"sectors now {list(self.sectors)}")
        # Reassign drones on duty to the nearest new sector, one each.
        duty = [s for s in self.slots.values() if s.sector is not None and s.state in AIRBORNE_MANAGED
                and not s.relieved_by]
        free = dict(self.sectors)
        for s in duty:
            if s.sector in free:
                free.pop(s.sector)
            else:
                s.sector = None
        for s in duty:
            if s.sector is None and free:
                pos = self._pos(s) or self.plan.home
                name = min(free, key=lambda n: dist(pos, free[n].station))
                free.pop(name)
                s.sector = name
                if s.state == "on_duty":
                    s.state, s.since, s.patrol_idx, s.last_goto = "to_station", self.now, 0, -1e9

    def _capacity(self) -> int:
        n = 0
        for s in self.slots.values():
            if s.relieved_by:
                continue
            if s.state in AIRBORNE_MANAGED:
                n += 1
            elif s.state == "ground" and self._ready(s):
                n += 1
        return n

    def _rebalance(self) -> None:
        want = max(1, min(self.plan.active, self._capacity()))
        if want != len(self.sectors):
            self._set_sectors(resplit(self.plan, want, self.cfg))

    def _holder(self, name: str) -> Slot | None:
        for s in self.slots.values():
            if s.sector == name and s.state in AIRBORNE_MANAGED and not s.relieved_by:
                return s
        return None

    def _fill_vacancies(self) -> None:
        for name in self.sectors:
            if self._holder(name) is None:
                spare = self._pick_ready(self.sectors[name].station)
                if spare is None:
                    continue
                self._launch(spare, name)

    def _handover(self) -> None:
        for s in list(self.slots.values()):
            if s.state not in ("on_duty", "to_station") or s.relieved_by or s.sector is None:
                continue
            pos = self._pos(s)
            t = s.vehicle.telemetry()
            if pos is None or t.battery_pct is None:
                continue
            th = self._thresholds(s, pos)
            if t.battery_pct > th.call_relief_pct:
                continue
            relief = self._pick_ready(self.sectors[s.sector].station, exclude_ids={s.id})
            if relief is None:
                if not s.relief_requested:
                    s.relief_requested = True
                    self._event("no_relief", s.id, f"{s.sector}: battery {t.battery_pct:.0f}%, no charged spare")
                continue
            s.relieved_by = relief.id
            self._launch(relief, s.sector, relieving=s.id)
            self._event("handover_start", s.id, f"{relief.id} launched to relieve {s.id} in {s.sector} "
                        f"(battery {t.battery_pct:.0f}%, call at {th.call_relief_pct:.0f}%)")

    # ── Herding ──────────────────────────────────────────────────────────────

    def _herd_step(self) -> None:
        h = self.herd
        hc = self.cfg.herding
        team = [self.slots[i] for i in h.drones if self.slots[i].state == "herding"]
        done = None
        if herding.herd_is_out(h.pos, self.plan.boundary, hc):
            done = "herd pushed out of the farm"
        elif self.now - h.seen_at > hc.lost_after_s:
            done = "herd lost from view"
        elif self.now - h.started_at > hc.max_herd_s:
            done = "herding time limit"
        elif not team and not any(o.join_herd and o.state == "launching" for o in self.slots.values()):
            done = "no drones left in the formation"
        if done:
            self._event("herd_end", None, done)
            self.herd = None
            for s in team:
                s.state, s.since, s.note, s.last_goto, s.target = "to_station", self.now, "", -1e9, None
                if s.sector in self.sectors and self._holder(s.sector) is s:
                    continue
                vacant = [n for n in self.sectors if self._holder(n) is None]
                s.sector = None
                if vacant:
                    s.sector = min(vacant, key=lambda n: dist(self._pos(s) or self.plan.home, self.sectors[n].station))
                else:
                    self._rtl(s, "herding done, not needed on duty")
            return
        f = herding.formation(h.pos, len(team), self.plan.boundary, self.protected, hc)
        h.push_deg = round(f.push_deg)
        spots = [f.driver] + f.flankers
        for s, spot in zip(team, spots):
            if s.target is None or dist(s.target, spot) > 3.0:
                s.target, s.last_goto = spot, -1e9

    # ── Flying ───────────────────────────────────────────────────────────────

    def _fly(self, s: Slot) -> None:
        t = s.vehicle.telemetry()
        if not t.connected or s.state not in AIRBORNE_MANAGED:
            return
        pos = self._pos(s)
        if s.state == "launching":
            if t.rel_alt_m >= self._launch_alt(s) * 0.9:
                s.state, s.since, s.last_goto = "to_station", self.now, -1e9
                s.vehicle.set_speed(self.spec.cruise_speed_ms)
                if s.verify_point is not None:
                    s.state = "verifying"
                elif s.arc is not None:
                    s.state = "on_duty"
                if s.join_herd:
                    s.join_herd = False
                    if self.herd is not None and len(self.herd.drones) < 3:
                        s.state, s.note = "herding", ("driver" if not self.herd.drones else "flank")
                        self.herd.drones.append(s.id)
                    else:
                        self._rtl(s, "herding already over")
            elif self.now - s.since > LAUNCH_TIMEOUT_S:
                self._rtl(s, "did not reach patrol altitude")
            return
        alt = self.cfg.patrol.alt_m or self.spec.patrol_alt_m
        if s.state == "verifying":
            alt = self.cfg.patrol.verify_alt_m
            s.target = s.verify_point
            if pos and s.verify_point and dist(pos, s.verify_point) <= ARRIVE_M:
                if s.verify_arrived is None:
                    s.verify_arrived = self.now
                    v = self.verifies.get(s.verify_id)
                    if v is not None:
                        v["state"] = "on_station"
                    self._event("verify_on_station", s.id, f"looking at verify #{s.verify_id}")
                    s.vehicle.look_at(*self.frame.to_latlon(*s.verify_point))
                elif self.now - s.verify_arrived >= self.cfg.patrol.verify_hold_s:
                    self._end_verify(s)
                    return
        elif s.state == "herding":
            alt = self.cfg.herding.herd_alt_m
        elif s.arc is not None and s.state in ("on_duty", "to_station"):
            route = list(reversed(s.arc.points)) if s.arc_reversed else s.arc.points
            s.patrol_idx = min(s.patrol_idx, len(route) - 1)
            if pos and dist(pos, route[s.patrol_idx]) <= ARRIVE_M:
                if s.patrol_idx == len(route) - 1:
                    s.arc_passes_left -= 1
                    if s.arc_passes_left <= 0:
                        self._rtl(s, f"{s.arc.name} patrol done, back to charge")
                        return
                    s.arc_reversed, s.patrol_idx = not s.arc_reversed, 0
                    route = list(reversed(s.arc.points)) if s.arc_reversed else s.arc.points
                s.patrol_idx = min(s.patrol_idx + 1, len(route) - 1) if dist(pos, route[s.patrol_idx]) <= ARRIVE_M \
                    else s.patrol_idx
                s.last_goto = -1e9
            s.target = route[s.patrol_idx]
        elif s.sector in self.sectors:
            sec = self.sectors[s.sector]
            if s.state == "to_station":
                s.target = sec.station
                if pos and dist(pos, sec.station) <= ARRIVE_M:
                    self._arrived(s)
            if s.state == "on_duty":
                route = sec.patrol or [sec.station]
                s.patrol_idx %= len(route)
                if pos and dist(pos, route[s.patrol_idx]) <= ARRIVE_M:
                    s.patrol_idx = (s.patrol_idx + 1) % len(route)
                    s.last_goto = -1e9
                s.target = route[s.patrol_idx]
        elif s.state in ("to_station", "on_duty"):
            s.target = None   # sector vanished in a resplit and none free: hold
        if s.target is not None and self.now - s.last_goto >= GOTO_RESEND_S:
            lat, lon = self.frame.to_latlon(*s.target)
            s.vehicle.goto(lat, lon, alt)
            s.last_goto = self.now

    def _arrived(self, s: Slot) -> None:
        if s.relieving:
            old = self.slots.get(s.relieving)
            if old is not None and old.state in ("on_duty", "to_station") and old.relieved_by == s.id:
                if s.overlap_since is None:
                    s.overlap_since = self.now
                    self._event("handover_overlap", s.id, f"on station with {old.id}")
                if self.now - s.overlap_since < self.cfg.handover_overlap_s:
                    return   # both drones watch the sector until the overlap is over
                self._rtl(old, f"handed over to {s.id}")
            self._event("handover_done", s.id, f"took over {s.sector}")
            s.relieving, s.overlap_since = None, None
        s.state, s.since, s.patrol_idx, s.last_goto = "on_duty", self.now, 0, -1e9

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _pos(self, s: Slot) -> XY | None:
        t = s.vehicle.telemetry()
        return None if t.lat is None else self.frame.to_xy(t.lat, t.lon)

    def _wind(self, s: Slot) -> tuple[float, float]:
        t = s.vehicle.telemetry()
        ws = getattr(t, "wind_speed_ms", None)
        # vehicle_mavlink exposes `wind_dir_deg` (ArduPilot WIND.direction: where
        # the wind comes FROM); accept either spelling.
        wd = getattr(t, "wind_dir_deg", getattr(t, "wind_from_deg", None))
        return (ws, wd) if ws is not None and wd is not None else (self.cfg.wind_speed_ms, self.cfg.wind_from_deg)

    def _thresholds(self, s: Slot, pos: XY) -> handover.Thresholds:
        sec = self.sectors.get(s.sector) if s.sector else None
        station = sec.station if sec else pos
        ws, wd = self._wind(s)
        th = handover.thresholds(pos, station, self.plan.home, self.spec, overlap_s=self.cfg.handover_overlap_s,
                                 wind_speed_ms=ws, wind_from_deg=wd,
                                 battery_temp_c=getattr(s.vehicle.telemetry(), "battery_temp_c", None))
        # Safety review item 8: provisional floors until the battery is measured.
        leave = max(th.must_leave_pct, self.cfg.min_return_reserve_pct)
        call = min(100.0, max(th.call_relief_pct, self.cfg.min_handover_pct, leave))
        return handover.Thresholds(leave, call, th.relief_eta_s)

    def _battery_ok_for_herd(self, s: Slot) -> bool:
        pos = self._pos(s)
        t = s.vehicle.telemetry()
        if pos is None or t.battery_pct is None:
            return False
        # Need a few minutes of herding above the return threshold; the normal
        # must-leave guard still pulls it out of the formation later. GUESS.
        extra = energy.drain_pct_per_s(self.spec) * min(self.cfg.herding.max_herd_s, HERD_MIN_BATTERY_S)
        return t.battery_pct > self._thresholds(s, pos).must_leave_pct + extra

    def _ready(self, s: Slot) -> bool:
        t = s.vehicle.telemetry()
        if not t.connected or t.armed or t.lat is None or t.gps_fix < 3:
            return False
        # Safety review item 8: readiness needs a fresh, valid battery reading
        # (never "time on the charger"): a stale or impossible number is not ready.
        age = getattr(t, "battery_age_s", None)
        if age is not None and not age <= self.safety.max_battery_age_s:
            return False
        if any(r.startswith("battery") for _, r in telemetry_problems(t, self.safety, need_position=False)):
            return False
        return not energy.launch_blockers(self.spec, t.battery_pct, getattr(t, "battery_temp_c", None))

    def _pick_ready(self, near: XY, exclude_ids: set[str] = frozenset()) -> Slot | None:  # type: ignore[assignment]
        if not self._launch_allowed():
            return None
        ready = [s for s in self.slots.values() if s.state == "ground" and s.id not in exclude_ids and self._ready(s)]
        if not ready:
            return None
        return max(ready, key=lambda s: (s.vehicle.telemetry().battery_pct or 0, -dist(self._pos(s) or near, near)))

    def _launch(self, s: Slot, sector: str | None, relieving: str | None = None, join_herd: bool = False) -> None:
        s.sector, s.relieving, s.relieved_by, s.overlap_since, s.relief_requested = sector, relieving, None, None, False
        s.join_herd = join_herd
        s.patrol_idx, s.last_goto, s.target, s.note = 0, -1e9, None, ""
        s.arc, s.arc_passes_left, s.arc_reversed = None, 0, False
        s.verify_id, s.verify_point, s.verify_arrived, s.resume_state = None, None, None, None
        v = s.vehicle
        if not v.set_mode("GUIDED") or not v.arm() or not v.takeoff(self.cfg.patrol.alt_m or self.spec.patrol_alt_m):
            self._event("launch_failed", s.id, "autopilot refused GUIDED/arm/takeoff")
            if v.telemetry().armed:
                self._rtl(s, "launch aborted")
            else:
                s.sector, s.relieving = None, None
                # Do not retry this drone until an operator clears it (clear_fault).
                s.state, s.note = "fault", "launch refused, check pre-arm messages"
            if relieving and relieving in self.slots:
                self.slots[relieving].relieved_by = None
            return
        s.state, s.since = "launching", self.now
        self._event("launch", s.id, ("to join herding" if join_herd else f"to {sector}" if sector else "")
                    + (f" relieving {relieving}" if relieving else ""))

    def _rtl(self, s: Slot, reason: str) -> None:
        self._recover(s, "RTL", "returning", reason)

    # ── Recovery commands with confirmation (safety review item 4) ──────────

    def _recover(self, s: Slot, mode: str, final: str, reason: str) -> bool:
        """Start a confirmed recovery: the drone is "recovering" until the
        telemetry shows the mode, then `final`. Returns whether the first rung
        was accepted by the autopilot."""
        if s.state != "recovering":
            self._release(s, "recovering", reason)
        return self._try_rung(s, RECOVERY_LADDERS.get(mode, (mode,)), final, reason)

    def _try_rung(self, s: Slot, ladder, final: str, reason: str) -> bool:
        first = True
        while ladder:
            mode = ladder[0]
            if send_mode(s.vehicle, mode):
                s.pending = {"mode": mode, "ladder": tuple(ladder), "final": final, "reason": reason,
                             "sent": True, "deadline": self.now + RECOVERY_CONFIRM_S}
                s.note = f"{reason}: {mode} requested, waiting for confirmation"
                try:
                    t = s.vehicle.telemetry()
                except Exception:
                    t = None
                if t is not None and t.mode in CONFIRMS.get(mode, {mode}):   # already confirmed
                    s.pending = None
                    self._release(s, final, f"{reason} ({mode} confirmed: {t.mode})")
                return first
            self._event("command_failed", s.id, f"{reason}: autopilot refused {mode}",
                        mode=mode, outcome="rejected")
            first = False
            if len(ladder) == 1:
                break
            ladder = ladder[1:]
        s.pending = {"mode": ladder[0], "ladder": tuple(ladder[-1:]), "final": final, "reason": reason,
                     "sent": False, "deadline": self.now + RECOVERY_RETRY_S}
        s.note = f"{reason}: {ladder[0]} REFUSED, retrying; take manual control"
        return False

    def _recovery_step(self, s: Slot, t) -> None:
        p = s.pending
        if not t.armed:
            s.pending = None
            self._release(s, "ground", "landed")
            return
        if getattr(t, "rc_override", False):
            s.pending = None
            self._release(s, "pilot", f"pilot took control during recovery ({t.mode})")
            return
        if p is None:               # nothing in flight: start from RTL
            self._try_rung(s, RECOVERY_LADDERS["RTL"], "returning", "recovering")
            return
        if p["sent"] and t.mode in CONFIRMS.get(p["mode"], {p["mode"]}):
            s.pending = None
            self._release(s, p["final"], f"{p['reason']} ({p['mode']} confirmed: {t.mode})")
            return
        if self.now < p["deadline"]:
            return
        if p["sent"]:
            self._event("command_failed", s.id,
                        f"{p['reason']}: {p['mode']} accepted but mode still {t.mode} after {RECOVERY_CONFIRM_S:.0f} s",
                        mode=p["mode"], outcome="timed_out")
        rest = p["ladder"][1:] or p["ladder"][-1:]
        self._try_rung(s, rest, p["final"], p["reason"])

    def _release(self, s: Slot, state: str, reason: str) -> None:
        """Take a drone off duty and clear the links other drones have to it."""
        prev = s.state
        for o in self.slots.values():
            if o.relieving == s.id:
                o.relieving, o.overlap_since = None, None
            if o.relieved_by == s.id:
                o.relieved_by = None
        s.state, s.since, s.note, s.target = state, self.now, reason, None
        s.relieved_by = None
        if state in ("ground", "returning", "pilot", "lost", "recovering"):
            s.sector, s.relieving = None, None
            if s.verify_id is not None and state != "ground":
                v = self.verifies.get(s.verify_id)
                if v is not None and v["state"] in ("flying", "on_station"):
                    v["state"], v["reason"] = "aborted", reason
            s.arc, s.verify_id, s.verify_point, s.verify_arrived, s.resume_state = None, None, None, None, None
        if self.herd and s.id in self.herd.drones and state != "herding":
            self.herd.drones.remove(s.id)
        if prev != state:
            self._event(state, s.id, reason)

    # ── Weather, perimeter patrols, verify looks ─────────────────────────────

    def _launch_allowed(self) -> bool:
        if self.weather_state in ("no_launch", "recall"):
            return False
        if is_production():
            why = profiles.production_problem(self.cfg.profile)
            if why:   # safety review item 8 / decision 3
                if not self._profile_warned:
                    self._profile_warned = True
                    self._event("plan_warning", None, f"launch blocked: {why}")
                return False
        return True

    def _weather_step(self) -> None:
        if self.weather is None:
            return
        for s in self.slots.values():
            self.weather.report_telemetry(s.id, s.vehicle.telemetry())
        v = self.weather.evaluate(None if self._realtime else self.now)
        if v.state != self.weather_state:
            self._event("weather", None, f"{v.state}: {'; '.join(v.reasons)}")
            if v.must_recall:
                self.herd = None
                for s in self.slots.values():
                    if s.state in AIRBORNE_MANAGED:
                        self._rtl(s, "weather recall: " + "; ".join(v.reasons))
                self.pending_arcs = []
        self.weather_state = v.state

    def _launch_alt(self, s: Slot) -> float:
        if s.verify_point is not None:
            return min(self.cfg.patrol.verify_alt_m, self.cfg.patrol.alt_m or self.spec.patrol_alt_m)
        return self.cfg.patrol.alt_m or self.spec.patrol_alt_m

    def _patrol_schedule(self) -> None:
        cfg = self.cfg.patrol
        if self.next_patrol_at is not None and self.now >= self.next_patrol_at:
            if self.pending_arcs:
                self._event("patrol_late", None, f"{len(self.pending_arcs)} arc(s) of the last patrol never "
                            "launched (no charged drone / weather)")
            k = self.perimeter.drones_per_patrol
            rnd = len(self.patrols)
            # Rotate where the arcs start so the joins between arcs move each round.
            offset = (rnd % 2) * self.perimeter.perimeter_m / (2 * k)
            self.pending_arcs = split_arcs(self.plan.boundary, k, cfg.inset_m, offset)
            self.patrols.append({"round": rnd + 1, "due": round(self.now), "launched": 0, "late_s": None})
            del self.patrols[:-100]
            self.next_patrol_at += cfg.interval_min * 60.0
            if self.next_patrol_at <= self.now:       # fell behind (e.g. weather): restart the cadence
                self.next_patrol_at = self.now + cfg.interval_min * 60.0
        while self.pending_arcs:
            arc = self.pending_arcs[0]
            s = self._pick_ready(arc.start)
            if s is None:
                break
            self._launch(s, None)
            if s.state != "launching":
                continue
            self.pending_arcs.pop(0)
            s.arc, s.arc_passes_left, s.note = arc, max(1, cfg.passes), arc.name
            p = self.patrols[-1]
            p["launched"] += 1
            if p["late_s"] is None:
                p["late_s"] = round(self.now - p["due"])
            self._event("patrol_launch", s.id, f"{arc.name} ({arc.length_m / 1000:.1f} km), round {p['round']}")

    def _battery_ok_for_trip(self, s: Slot, pt: XY) -> bool:
        pos = self._pos(s)
        t = s.vehicle.telemetry()
        if pos is None or t.battery_pct is None:
            return False
        trip = energy.leg_cost_pct(dist(pos, pt), self.spec) \
            + energy.drain_pct_per_s(self.spec) * self.cfg.patrol.verify_hold_s
        th = handover.thresholds(pt, pt, self.plan.home, self.spec, overlap_s=0.0)
        return t.battery_pct - trip > max(th.must_leave_pct, self.cfg.min_return_reserve_pct)   # item 8 floor

    def _start_verify(self, s: Slot, vid: int, pt: XY, label: str, launching: bool = False) -> None:
        s.verify_id, s.verify_point, s.verify_arrived = vid, pt, None
        if not launching:
            s.state, s.since, s.last_goto = "verifying", self.now, -1e9
        lat, lon = self.frame.to_latlon(*pt)
        self.verifies[vid] = {"id": vid, "label": label, "lat": lat, "lon": lon, "drone": s.id, "state": "flying",
                              "requested": round(self.now, 1)}
        self._prune_verifies()
        self._event("verify_start", s.id, f"verify #{vid} {label}".strip())

    def _end_verify(self, s: Slot) -> None:
        v = self.verifies.get(s.verify_id)
        if v is not None and v["state"] == "on_station":
            v["state"] = "looked"          # finish_verify() fills in what was seen
        resume = s.resume_state
        s.verify_id, s.verify_point, s.verify_arrived, s.resume_state = None, None, None, None
        s.last_goto = -1e9
        if resume in ("on_duty", "to_station") and (s.arc is not None or s.sector in self.sectors):
            s.state, s.since = resume if s.arc is not None else "to_station", self.now
            self._event("verify_done", s.id, "back to patrol")
        else:
            self._rtl(s, "verify look done")

    def _prune_verifies(self, keep: int = 200) -> None:
        """Bounded history: a field system runs for months."""
        active = {s.verify_id for s in self.slots.values() if s.verify_id is not None}
        for vid in list(self.verifies)[:-keep]:
            if vid not in active:
                del self.verifies[vid]

    def _track_coverage(self, dt: float) -> None:
        """Seconds each sector had no drone patrolling it, counted from the
        first time it was covered (initial launch is not a gap)."""
        for name in self.sectors:
            covered = any(o.sector == name and o.state == "on_duty" for o in self.slots.values())
            if covered:
                self._ever_covered.add(name)
            elif name in self._ever_covered:
                self.uncovered_s[name] = self.uncovered_s.get(name, 0.0) + dt

    def _event(self, kind: str, drone: str | None, msg: str, **extra) -> None:
        e = {"t": round(self.now, 1), "at": time.time(), "kind": kind, "drone": drone, "msg": msg, **extra}
        self.events.append(e)
        log.info("fleet %s %s %s", kind, drone or "", msg)
        if self.on_event:
            try:
                self.on_event(e)
            except Exception:
                log.exception("fleet event callback failed")
