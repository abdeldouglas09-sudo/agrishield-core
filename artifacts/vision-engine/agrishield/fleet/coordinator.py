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
from ..vehicle import Vehicle
from . import energy, handover, herding
from .config import FleetConfig
from .geometry import XY, dist
from .sectors import FleetPlan, Sector, plan_fleet, resplit

log = logging.getLogger(__name__)

# Shared with mission.py: never command in a pilot mode, never override the
# autopilot's own recovery modes. Any other non-GUIDED mode (AUTO, BRAKE, ...)
# means something else is flying the drone, so it is treated like a pilot.
PILOT_MODES = failsafe.PILOT_MODES
FAILSAFE_MODES = failsafe.RECOVERY_MODES
AIRBORNE_MANAGED = {"launching", "to_station", "on_duty", "herding"}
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

    def to_dict(self) -> dict:
        return {"id": self.id, "state": self.state, "sector": self.sector, "relieving": self.relieving,
                "relieved_by": self.relieved_by, "note": self.note}


@dataclass
class Herd:
    pos: XY
    seen_at: float
    started_at: float
    drones: list[str] = field(default_factory=list)
    push_deg: float | None = None


class FleetCoordinator:
    def __init__(self, vehicles: dict[str, Vehicle], cfg: FleetConfig,
                 on_event: Callable[[dict], None] | None = None, safety: SafetyConfig | None = None):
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

    # ── Public API ────────────────────────────────────────────────────────────

    def start(self, now: float) -> None:
        with self._lock:
            self.now = now
            self.running = True
            self._set_sectors(resplit(self.plan, self.plan.active, self.cfg))
            self._event("fleet_start", None, f"{self.plan.active} sector(s), {self.plan.spares} spare(s)",
                        plan=self.plan.summary())

    def recall_all(self, reason: str = "operator recall") -> None:
        with self._lock:
            self.running = False
            self.herd = None
            for s in self.slots.values():
                if s.state in AIRBORNE_MANAGED:
                    self._rtl(s, reason)

    def engage_herd(self, lat: float, lon: float, now: float) -> tuple[bool, str]:
        """Start herding a confirmed hog group seen at (lat, lon)."""
        with self._lock:
            pos = self.frame.to_xy(lat, lon)
            if self.herd is not None:
                self.herd.pos, self.herd.seen_at = pos, now
                return True, "herd position updated"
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
        with self._lock:
            s = self.slots[drone_id]
            if s.state == "fault":
                self._release(s, "ground", "fault cleared by operator")

    def status(self) -> dict:
        with self._lock:
            out = {"running": self.running, "sectors": [s.summary() for s in self.sectors.values()],
                   "drones": [], "herd": None, "uncovered_s": {k: round(v) for k, v in self.uncovered_s.items()}}
            for s in self.slots.values():
                t = s.vehicle.telemetry()
                d = s.to_dict()
                d.update(battery_pct=t.battery_pct, lat=t.lat, lon=t.lon, alt_m=t.rel_alt_m, mode=t.mode,
                         connected=t.connected, battery_temp_c=getattr(t, "battery_temp_c", None))
                out["drones"].append(d)
            if self.herd:
                lat, lon = self.frame.to_latlon(*self.herd.pos)
                out["herd"] = {"lat": lat, "lon": lon, "drones": self.herd.drones, "push_deg": self.herd.push_deg}
            return out

    def run_forever(self) -> threading.Thread:
        """Real-time loop for real drones."""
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
            for s in self.slots.values():
                self._safety(s)
            if self.running:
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
        """Per-drone rules from failsafe.py, sized to this farm. The fleet's own
        handover threshold normally sends drones home first; these are the
        backstop (critical LAND, geofence, minimum RTL level)."""
        hlat, hlon = self.plan.frame.to_latlon(*self.plan.home)
        reach = max(dist(self.plan.home, p) for p in self.plan.boundary)
        return SafetyConfig(
            home_lat=hlat, home_lon=hlon, max_distance_m=reach + self.cfg.herding.exit_margin_m + 100.0,
            rtl_battery_pct=self.spec.reserve_pct, land_battery_pct=max(5.0, self.spec.reserve_pct - 7.0),
            return_reserve_pct=self.spec.reserve_pct * 0.5,
            fallback_drain_pct_per_min=energy.drain_pct_per_s(self.spec) * 60.0,
            boundary=[list(p) for p in self.cfg.boundary], link_loss_s=self.cfg.link_loss_s,
        )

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
                ok = s.vehicle.set_mode("LAND")
                self._release(s, "returning", f"{d.kind}: land now" + ("" if ok else " (LAND REFUSED)"))
                self._event("failsafe", s.id, d.reason)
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
            if t.rel_alt_m >= self.spec.patrol_alt_m * 0.9:
                s.state, s.since, s.last_goto = "to_station", self.now, -1e9
                s.vehicle.set_speed(self.spec.cruise_speed_ms)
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
        alt = self.spec.patrol_alt_m
        if s.state == "herding":
            alt = self.cfg.herding.herd_alt_m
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
        return handover.thresholds(pos, station, self.plan.home, self.spec, overlap_s=self.cfg.handover_overlap_s,
                                   wind_speed_ms=ws, wind_from_deg=wd,
                                   battery_temp_c=getattr(s.vehicle.telemetry(), "battery_temp_c", None))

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
        return not energy.launch_blockers(self.spec, t.battery_pct, getattr(t, "battery_temp_c", None))

    def _pick_ready(self, near: XY, exclude_ids: set[str] = frozenset()) -> Slot | None:  # type: ignore[assignment]
        ready = [s for s in self.slots.values() if s.state == "ground" and s.id not in exclude_ids and self._ready(s)]
        if not ready:
            return None
        return max(ready, key=lambda s: (s.vehicle.telemetry().battery_pct or 0, -dist(self._pos(s) or near, near)))

    def _launch(self, s: Slot, sector: str | None, relieving: str | None = None, join_herd: bool = False) -> None:
        s.sector, s.relieving, s.relieved_by, s.overlap_since, s.relief_requested = sector, relieving, None, None, False
        s.join_herd = join_herd
        s.patrol_idx, s.last_goto, s.target, s.note = 0, -1e9, None, ""
        v = s.vehicle
        if not v.set_mode("GUIDED") or not v.arm() or not v.takeoff(self.spec.patrol_alt_m):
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
        self._event("launch", s.id, ("to join herding" if join_herd else f"to {sector}")
                    + (f" relieving {relieving}" if relieving else ""))

    def _rtl(self, s: Slot, reason: str) -> None:
        ok = s.vehicle.set_mode("RTL")
        self._release(s, "returning", reason if ok else reason + " (RTL REFUSED: take manual control)")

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
        if state in ("ground", "returning", "pilot", "lost"):
            s.sector, s.relieving = None, None
        if self.herd and s.id in self.herd.drones and state != "herding":
            self.herd.drones.remove(s.id)
        if prev != state:
            self._event(state, s.id, reason)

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
        e = {"t": round(self.now, 1), "kind": kind, "drone": drone, "msg": msg, **extra}
        self.events.append(e)
        log.info("fleet %s %s %s", kind, drone or "", msg)
        if self.on_event:
            try:
                self.on_event(e)
            except Exception:
                log.exception("fleet event callback failed")
