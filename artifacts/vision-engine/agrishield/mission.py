"""Drone missions: launch, fly to the target, watch it, come home.

    preflight -> launching -> transit -> on_station -> returning -> completed
                       any step can end in: failed / cancelled (operator recall)

With `autonomy.enabled` a confirmed hog gets a "pursue" mission instead:

    launching -> intercept -> track -> deter (push out) -> returning -> completed
                     ^__________ search (lost) __|
    launching -> patrol -(hog confirmed anywhere)-> intercept -> ...

The pursuit decisions are in autonomy/pursuit.py; this runner flies them
under exactly the same guard as every other mission.

Every step is guarded by the shared rules in failsafe.py: low battery
(distance-aware), critical battery (LAND), geofence (distance, altitude, farm
boundary), mission time limit, operator recall and link loss send the drone
home. If the pilot switches the drone out of GUIDED mode, the mission stops
commanding it immediately: the pilot always wins. If the autopilot switches to
RTL/LAND by itself (onboard failsafe or the pilot's RTL switch), the mission
lets it finish and only follows it down.
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Callable

from . import failsafe, failsafe_params, profiles, runtime_env, telemetry_validity
from .autonomy.config import AutonomyConfig
from .autonomy.behavior_texas import Sighting
from .autonomy.brain import ExplainLog
from .autonomy.pursuit import Observation, Pursuit
from .autonomy.tactics import HabituationStore
from .config import DroneConfig, SafetyConfig
from .failsafe import PILOT_MODES, RECOVERY_MODES  # noqa: F401  (re-exported for the fleet runner)
from .geo import haversine_m
from .jsonlog import log_event
from .payload import Payload
from .vehicle import CommandOutcome, Vehicle

log = logging.getLogger(__name__)

GO_HOME_MODE = "RTL"
# Safety review item 4: recovery commands must be confirmed by telemetry.
RECOVERY_CONFIRM_S = 8.0
RECOVERY_RETRY_S = 5.0
RECOVERY_MAX_RETRIES = 12
GOTO_RESEND_S = 2.0


@dataclass
class MissionTarget:
    lat: float
    lon: float
    label: str
    camera: str
    event_id: str | None = None
    confidence: float = 0.0
    # "verify": fly there and watch (default). "pursue": autonomous intercept,
    # track and push out (needs autonomy.enabled). "patrol": fly
    # autonomy.patrol_points; a confirmed hog re-tasks the drone to pursue.
    mode: str = "verify"
    confirmed_by: str = ""      # "optical" | "thermal" | "drone"


@dataclass
class Mission:
    id: int
    target: MissionTarget
    state: str = "queued"
    reason: str = ""
    created_at: float = field(default_factory=time.time)
    launched_at: float | None = None
    arrived_at: float | None = None
    ended_at: float | None = None
    distance_m: float | None = None
    target_updates: int = 0
    mode: str = "verify"
    phases: list = field(default_factory=list)   # [[mission-time s, phase], ...] for pursue / patrol
    push_deg: float | None = None
    outcome: str = ""                            # pursue: pushed_out | lost | time | ...

    def to_dict(self) -> dict:
        return asdict(self)


class _Abort(Exception):
    """End the mission. go_home: bring the drone down with `mode` (RTL or LAND)."""

    def __init__(self, state: str, reason: str, go_home: bool, mode: str = GO_HOME_MODE):
        super().__init__(reason)
        self.state = state
        self.reason = reason
        self.go_home = go_home
        self.mode = mode


class MissionRunner:
    def __init__(
        self,
        vehicle: Vehicle,
        drone: DroneConfig,
        safety: SafetyConfig,
        on_change: Callable[[Mission], None] | None = None,
        time_scale: float = 1.0,
        autonomy: AutonomyConfig | None = None,
        resilience=None,
    ):
        self.v = vehicle
        self.cfg = drone
        self.safety = safety
        self.autonomy = autonomy or AutonomyConfig()
        self._pursuit: Pursuit | None = None
        self._tuning: dict = {}
        self._retask = threading.Event()
        self.on_change = on_change
        self.time_scale = time_scale  # tests run the simulator faster
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._current: Mission | None = None
        self._recall = threading.Event()
        self._stop = threading.Event()
        self._last_launch = 0.0
        self.history: deque[Mission] = deque(maxlen=50)
        self.drain = failsafe.DrainEstimator(safety.fallback_drain_pct_per_min, time_scale)
        # Tactical brain support: one explanation feed and one habituation record
        # for every engagement, and the deterrence payload (none fitted = no-op).
        self.explain = ExplainLog()
        self.habituation = HabituationStore(self.autonomy.texas.habituation_file or None)
        self.payload = Payload(vehicle, self.autonomy.payload)
        # Shared with the failsafe monitor (resilience.py): link quality, wind,
        # battery temperature, fence look-ahead. None = classic rules only.
        self.resilience = resilience
        # Onboard ArduPilot failsafe parameters (failsafe_params.py), re-read every 10 min.
        self._params_checked_at: float | None = None
        self._params_problems: list[str] = []

    # ── Public ────────────────────────────────────────────────────────────────

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._current is not None

    @property
    def current(self) -> Mission | None:
        with self._lock:
            return self._current

    def stop(self) -> None:
        self._stop.set()
        self._recall.set()

    def cooldown_remaining(self) -> float:
        return max(0.0, self.safety.cooldown_s - (time.monotonic() - self._last_launch)) if self._last_launch else 0.0

    def request(self, target: MissionTarget, *, manual: bool = False) -> tuple[bool, str, Mission | None]:
        """Start a mission unless one is running. `manual` skips the cooldown.
        A pursue request during a patrol re-tasks the airborne drone instead."""
        if target.mode in ("pursue", "patrol") and not self.autonomy.enabled:
            return False, "الوضع الذاتي (autonomy.enabled) غير مفعّل", None
        if target.mode == "patrol" and len(self.autonomy.patrol_points) < 1:
            return False, "لا توجد نقاط دورية (autonomy.patrol_points)", None
        with self._lock:
            cur = self._current
            if cur is not None and cur.mode == "patrol" and target.mode == "pursue" and cur.state == "patrol":
                fence = failsafe.target_violation(target.lat, target.lon, self.cfg.takeoff_alt_m,
                                                  self._home_or_none(), self.safety)
                if fence:
                    return False, fence, cur
                cur.target = target
                self._retask.set()
                return True, "أُعيد توجيه الدرون من الدورية إلى الهدف", cur
            if self._current is not None:
                return False, f"المهمة #{self._current.id} قيد التنفيذ", self._current
            if not manual and self.cooldown_remaining() > 0:
                return False, f"فترة انتظار بين الإرسالات: باقي {self.cooldown_remaining():.0f} ث", None
            ok, reason = self._preflight(target)
            mission = Mission(next(self._ids), target, mode=target.mode)
            if not ok:
                mission.state = "failed"
                mission.reason = reason
                mission.ended_at = time.time()
                self.history.appendleft(mission)
                self._notify(mission)
                return False, reason, mission
            self._current = mission
            self._last_launch = time.monotonic()
            self._recall.clear()
        threading.Thread(target=self._run, args=(mission,), name=f"mission-{mission.id}", daemon=True).start()
        return True, "تم الإرسال", mission

    def update_target(self, lat: float, lon: float, confidence: float = 0.0, source: str = "") -> None:
        """A newer position estimate for the object being investigated."""
        with self._lock:
            m = self._current
            p = self._pursuit
            if m is not None and p is not None and m.mode in ("pursue", "patrol"):
                # The pursuit keeps every sighting (time matters for "lost"); it
                # refuses unsafe waypoints itself, so a hog outside the fence is
                # still tracked (that is how it knows the herd is out).
                if p.observe(Observation(lat, lon, self._now(), confidence, source)):
                    m.target.lat, m.target.lon = lat, lon
                    m.target_updates += 1
                return
            if m is None or not self.cfg.follow_target:
                return
            if haversine_m(m.target.lat, m.target.lon, lat, lon) < 3.0:
                return
            if failsafe.target_violation(lat, lon, self.cfg.takeoff_alt_m, self._home_or_none(), self.safety):
                return  # never follow the object out of the geofence
            m.target.lat, m.target.lon = lat, lon
            m.target_updates += 1

    def observe_scene(self, sightings: list[Sighting]) -> None:
        """All located sightings of the moment (any class) for the tactical
        brain; mission time is stamped here so cameras need no clock."""
        with self._lock:
            p = self._pursuit
        if p is None:
            return
        now = self._now()
        for s in sightings:
            s.t = now
        p.observe_scene(sightings, now)

    def ai_status(self, since: int = 0) -> dict:
        with self._lock:
            p = self._pursuit
        brain = p.brain.status() if p is not None and p.brain is not None else None
        return {
            "enabled": self.autonomy.enabled,
            "brain_enabled": self.autonomy.texas.enabled,
            "active": brain is not None,
            "phase": p.state.phase if p is not None else None,
            "brain": brain,
            "habituation": self.habituation.summary(),
            "payload": self.payload.status(),
            "terrain_features": len(self.autonomy.texas.terrain),
            "last_seq": self.explain.last_seq,
            "explanations": self.explain.since(since, 60),
        }

    def recall(self) -> bool:
        if not self.busy:
            return False
        self._recall.set()
        return True

    def status(self) -> dict:
        m = self.current
        return {
            "busy": m is not None,
            "mission": m.to_dict() if m else None,
            "cooldown_s": round(self.cooldown_remaining()),
            "autonomy": self.autonomy.enabled,
            "pursuit": self.pursuit_status(),
            "ai": {"last_seq": self.explain.last_seq, "recent": self.explain.since(max(self.explain.last_seq - 15, 0))},
            "history": [h.to_dict() for h in list(self.history)[:20]],
        }

    # ── Checks ────────────────────────────────────────────────────────────────

    def _home_or_none(self) -> tuple[float, float] | None:
        hlat, hlon = self._home()
        return None if hlat is None else (hlat, hlon)

    def _home(self) -> tuple[float | None, float | None]:
        if self.safety.home_lat is not None and self.safety.home_lon is not None:
            return self.safety.home_lat, self.safety.home_lon
        t = self.v.telemetry()
        if t.home_lat is not None:
            return t.home_lat, t.home_lon
        if not t.armed and t.lat is not None:
            return t.lat, t.lon
        return None, None

    def _onboard_failsafe_problems(self) -> list[str]:
        """Production only, real autopilots only (a simulator has its failsafes built in)."""
        if not runtime_env.is_production():
            return []
        reader = getattr(self.v, "read_params", None)
        if reader is None:
            return []
        now = time.monotonic()
        if self._params_checked_at is not None and now - self._params_checked_at < 600 and not self._params_problems:
            return []
        values = reader(list(failsafe_params.REQUIRED), timeout_s=5.0)
        self._params_problems = failsafe_params.problems(values)
        self._params_checked_at = now
        if self._params_problems:
            log_event("decision", "onboard_failsafe_problems", problems=self._params_problems)
        return self._params_problems

    def _preflight(self, target: MissionTarget) -> tuple[bool, str]:
        t = self.v.telemetry()
        if not t.connected:
            return False, "لا يوجد اتصال مع الدرون"
        bad = telemetry_validity.problems(t, self.safety)
        if bad:
            return False, "بيانات القياس غير صالحة: " + telemetry_validity.summary(bad)
        if runtime_env.is_production():
            why = profiles.production_problem(self.cfg.profile)
            if why:   # safety review item 8 / decision 3
                return False, "ملف الطائرة والبطارية غير مقاس (profile): " + why
        if t.lat is None or t.gps_fix < 3:
            return False, "الدرون بدون إشارة GPS كاملة (3D fix)"
        if t.gps_sats and t.gps_sats < self.safety.min_gps_sats:
            return False, f"عدد أقمار GPS قليل ({t.gps_sats})"
        hlat, hlon = self._home()
        if hlat is None:
            return False, "نقطة الإقلاع (Home) غير معروفة"
        fence = failsafe.target_violation(target.lat, target.lon, self.cfg.takeoff_alt_m, (hlat, hlon), self.safety)
        if fence:
            return False, fence
        if t.battery_pct is not None and t.battery_pct < self.safety.min_battery_pct:
            return False, f"البطارية {t.battery_pct:.0f}% أقل من الحد الأدنى {self.safety.min_battery_pct:.0f}%"
        if t.battery_pct is not None:
            need = failsafe.trip_need_pct(
                t, (hlat, hlon), (target.lat, target.lon), self.cfg.loiter_s, self.cfg.takeoff_alt_m,
                self.safety, self.cfg.cruise_speed_ms, self.drain.rate(),
            )
            if t.battery_pct - need < self.safety.rtl_battery_pct:
                return False, (f"البطارية {t.battery_pct:.0f}% لا تكفي: الرحلة تحتاج نحو {need:.0f}% "
                               f"مع بقاء {self.safety.rtl_battery_pct:.0f}% للعودة")
        onboard = self._onboard_failsafe_problems()
        if onboard:
            return False, "إعدادات الحماية في الطيار الآلي غير صحيحة: " + "; ".join(onboard)
        airborne = t.armed and t.rel_alt_m > 2.0
        if airborne and t.mode in PILOT_MODES:
            return False, f"الطيار يتحكم بالدرون يدوياً ({t.mode})"
        if airborne and t.mode in RECOVERY_MODES:
            return False, f"الدرون في وضع {t.mode}"
        if self.resilience is not None:
            blockers = self.resilience.launch_blockers()
            if blockers and not airborne:
                return False, "لا إقلاع: " + "، ".join(blockers)
        if not airborne and not self.cfg.auto_takeoff:
            return False, "الدرون على الأرض والإقلاع التلقائي (auto_takeoff) معطّل"
        return True, ""

    def _guard(self, m: Mission, *, expect_guided: bool = True) -> None:
        if self._recall.is_set():
            # Also on software shutdown: never leave the drone hovering in GUIDED.
            reason = "تم إيقاف النظام، أُعيد الدرون إلى نقطة الإقلاع" if self._stop.is_set() else "أُرجع بأمر من المشغّل"
            raise _Abort("cancelled", reason, go_home=True)
        t = self.v.telemetry()
        if not t.connected:
            if not hasattr(m, "_lost_since"):
                m._lost_since = time.monotonic()  # type: ignore[attr-defined]
            elif (time.monotonic() - m._lost_since) * self.time_scale > self.safety.link_loss_s:  # type: ignore[attr-defined]
                # Nothing can be sent over a dead link: the autopilot GCS failsafe (FS_GCS_ENABLE) takes over,
                # and the failsafe monitor sends the drone home if it is still in GUIDED once the link returns.
                raise _Abort("failed", "انقطع الاتصال مع الدرون (يتولى نظام الأمان في الطيار الآلي)", go_home=False)
            return
        if hasattr(m, "_lost_since"):
            del m._lost_since  # type: ignore[attr-defined]
        if expect_guided and t.mode != "GUIDED":
            if t.mode in RECOVERY_MODES:
                # Onboard failsafe or the pilot's RTL switch: let the autopilot finish, follow it down.
                raise _Abort("failed", f"الطيار الآلي انتقل إلى {t.mode} (نظام أمان أو مفتاح الطيار)", go_home=True, mode=t.mode)
            raise _Abort("cancelled", f"الطيار غيّر الوضع إلى {t.mode}، أوقفت المهمة", go_home=False)
        if t.armed:
            self.drain.add(t.battery_pct)
            d = failsafe.check(t, self._home_or_none(), self.safety, self.cfg.cruise_speed_ms, self.drain.rate(),
                               resilience=self.resilience)
            if d is not None:
                raise _Abort("failed", d.reason, go_home=True, mode="LAND" if d.action == "land" else GO_HOME_MODE)
        if m.launched_at and (time.time() - m.launched_at) * self.time_scale > self.safety.max_mission_s:
            raise _Abort("completed", "انتهى الوقت الأقصى للمهمة، عودة إلى نقطة الإقلاع", go_home=True)

    # ── Mission ───────────────────────────────────────────────────────────────

    def _now(self) -> float:
        """Mission time in seconds (runs faster in accelerated simulation)."""
        return time.monotonic() * self.time_scale

    def _sleep(self, seconds: float) -> None:
        self._stop.wait(seconds / self.time_scale)

    def _set_state(self, m: Mission, state: str, reason: str = "") -> None:
        prev = m.state
        m.state = state
        if reason:
            m.reason = reason
        log.info("mission #%d: %s %s", m.id, state, reason)
        log_event("decision", "transition", mission=m.id, mode=m.mode, frm=prev, to=state, reason=reason,
                  target=[round(m.target.lat, 7), round(m.target.lon, 7)], confidence=m.target.confidence,
                  confirmed_by=m.target.confirmed_by, outcome=m.outcome or None)
        self._notify(m)

    def _notify(self, m: Mission) -> None:
        if self.on_change:
            try:
                self.on_change(m)
            except Exception:
                log.exception("mission callback failed")

    def _run(self, m: Mission) -> None:
        alt = self.cfg.takeoff_alt_m
        try:
            self._set_state(m, "launching", f"نحو {m.target.label}")
            m.launched_at = time.time()
            t = self.v.telemetry()
            airborne = t.armed and t.rel_alt_m > 2.0
            if not self.v.set_mode("GUIDED"):
                raise _Abort("failed", "الطيار الآلي رفض وضع GUIDED", go_home=airborne)
            if not airborne:
                if not self.v.arm():
                    why = self.v.telemetry().last_message
                    raise _Abort("failed", "رُفض التسليح (Arm): راجع رسائل pre-arm"
                                 + (f" ({why})" if why else ""), go_home=False)
                if not self.v.takeoff(alt):
                    raise _Abort("failed", "رُفض الإقلاع", go_home=True)
                deadline = time.monotonic() + 90 / self.time_scale
                while self.v.telemetry().rel_alt_m < alt * 0.9:
                    self._guard(m)
                    if time.monotonic() > deadline:
                        raise _Abort("failed", "لم يصل إلى ارتفاع الإقلاع", go_home=True)
                    self._sleep(0.5)
            self.v.set_speed(self.cfg.cruise_speed_ms)

            if m.mode == "patrol":
                self._patrol(m)
                if not self._retask.is_set():
                    self._go_home(m, "completed", "انتهت الدورية")
                    return
            if m.mode in ("pursue", "patrol"):
                self._pursue(m)
                return

            self._set_state(m, "transit")
            last_goto = 0.0
            while True:
                self._guard(m)
                t = self.v.telemetry()
                dist = haversine_m(t.lat, t.lon, m.target.lat, m.target.lon)
                m.distance_m = round(dist, 1)
                if dist <= self.cfg.arrive_radius_m:
                    break
                if time.monotonic() - last_goto >= GOTO_RESEND_S / self.time_scale:
                    self.v.goto(m.target.lat, m.target.lon, alt)
                    last_goto = time.monotonic()
                self._sleep(0.5)

            m.arrived_at = time.time()
            self.v.look_at(m.target.lat, m.target.lon)
            self._set_state(m, "on_station", f"يراقب لمدة {self.cfg.loiter_s:.0f} ث")
            station = (m.target.lat, m.target.lon)
            end = time.monotonic() + self.cfg.loiter_s / self.time_scale
            while time.monotonic() < end:
                self._guard(m)
                if haversine_m(station[0], station[1], m.target.lat, m.target.lon) > self.cfg.arrive_radius_m:
                    station = (m.target.lat, m.target.lon)
                    self.v.goto(station[0], station[1], alt)
                    self.v.look_at(station[0], station[1])
                t = self.v.telemetry()
                m.distance_m = round(haversine_m(t.lat, t.lon, m.target.lat, m.target.lon), 1)
                self._sleep(0.5)
            self._go_home(m, "completed", "انتهى التحري")
        except _Abort as a:
            if a.go_home:
                self._go_home(m, a.state, a.reason, a.mode)
            else:
                m.ended_at = time.time()
                self._set_state(m, a.state, a.reason)
        except Exception as exc:  # never leave a mission hanging
            log.exception("mission #%d crashed", m.id)
            self._go_home(m, "failed", f"خطأ داخلي: {exc}")
        finally:
            try:
                self.payload.off(self._now())
            except Exception:
                log.exception("payload off failed")
            with self._lock:
                self.history.appendleft(m)
                self._current = None
                self._pursuit = None
                self._tuning = {}
            self._retask.clear()

    # ── Autonomous patrol and pursuit ─────────────────────────────────────────

    def _phase(self, m: Mission, phase: str, note: str = "") -> None:
        m.phases.append([round(self._now(), 1), phase])
        self._set_state(m, phase, note)

    def _patrol(self, m: Mission) -> None:
        a = self.autonomy
        alt = a.clamp_alt(a.patrol_alt_m, self.safety.max_alt_m)
        self.v.set_speed(a.patrol_speed_ms)
        self._phase(m, "patrol", f"دورية على {len(a.patrol_points)} نقاط")
        for _lap in range(max(1, a.patrol_laps)):
            for lat, lon in a.patrol_points:
                if failsafe.target_violation(lat, lon, alt, self._home_or_none(), self.safety):
                    continue   # a patrol point outside the geofence is skipped, never flown
                last_goto = 0.0
                while True:
                    self._guard(m)
                    if self._retask.is_set():
                        return
                    t = self.v.telemetry()
                    m.distance_m = round(haversine_m(t.lat, t.lon, lat, lon), 1)
                    if m.distance_m <= self.cfg.arrive_radius_m:
                        break
                    if time.monotonic() - last_goto >= GOTO_RESEND_S / self.time_scale:
                        self.v.goto(lat, lon, alt)
                        self.v.look_at(lat, lon)
                        last_goto = time.monotonic()
                    self._sleep(0.5)

    def _pursue(self, m: Mission) -> None:
        a = self.autonomy
        t = self.v.telemetry()
        home = self._home_or_none() or (t.lat, t.lon)
        p = Pursuit(
            a, home=home, boundary=self.safety.boundary, max_alt_m=self.safety.max_alt_m,
            fence_violation=lambda la, lo, al: failsafe.target_violation(la, lo, al, self._home_or_none(), self.safety),
            now=self._now(), explain=self.explain, habituation=self.habituation,
            gate=max(a.engage_min_conf, self.safety.min_dispatch_conf),
        )
        p.observe(Observation(m.target.lat, m.target.lon, self._now(), m.target.confidence, m.target.camera))
        with self._lock:
            self._pursuit = p
            pending = self._tuning
        if pending:
            p.tune(**pending)
        m.mode = "pursue"
        sent: tuple[float, float, float] | None = None
        last_goto = 0.0
        while True:
            self._guard(m)
            t = self.v.telemetry()
            cmd = p.step(self._now(), (t.lat, t.lon) if t.lat is not None else None)
            env = getattr(self.v, "envelope", None)
            if env is not None:            # safety review item 2: brain buffers bind the guard too
                env.set_buffers(p.buffers_latlon(), now=self._now())
            m.push_deg = p.state.push_deg
            if p.state.last is not None:
                m.distance_m = round(haversine_m(t.lat, t.lon, p.state.last.lat, p.state.last.lon), 1)
            if cmd.phase != m.state:
                self._phase(m, cmd.phase, cmd.note)
            if p.brain is not None:
                p.brain.battery(self._engage_budget_s(t))
            if cmd.done:
                m.outcome = cmd.done
                self.payload.off(self._now())
                self.explain.add("phase", f"engagement over: {cmd.done} ({cmd.note})", None, mission=m.id)
                self._go_home(m, "completed", cmd.note)
                return
            if cmd.tactic or self.payload.light != "off" or self.payload.sound != "off":
                self.payload.apply(cmd.light, cmd.sound, self._now())
            self.payload.tick(self._now())
            if cmd.goto is not None:
                moved = sent is None or haversine_m(sent[0], sent[1], cmd.goto[0], cmd.goto[1]) > 3.0 \
                    or abs(sent[2] - cmd.goto[2]) > 1.0
                if moved or time.monotonic() - last_goto >= GOTO_RESEND_S / self.time_scale:
                    if cmd.speed_ms:
                        self.v.set_speed(cmd.speed_ms)
                    ok = self.v.goto(*cmd.goto)
                    if moved:
                        log_event("decision", "command", mission=m.id, phase=cmd.phase, cmd="goto", ok=ok,
                                  goto=[round(cmd.goto[0], 7), round(cmd.goto[1], 7), round(cmd.goto[2], 1)],
                                  speed=cmd.speed_ms, note=cmd.note, push_deg=p.state.push_deg)
                    sent, last_goto = cmd.goto, time.monotonic()
            elif sent is not None:
                # The next waypoint would break the geofence (or pass over protected
                # animals, brain): stop and keep watching.
                log_event("decision", "fence_hold", mission=m.id, phase=cmd.phase,
                          reason="next waypoint outside geofence or inside a protection buffer")
                self.v.goto(t.lat, t.lon, max(t.rel_alt_m, a.min_alt_m))
                sent = None
            if cmd.look_at is not None:
                self.v.look_at(*cmd.look_at)
            self._sleep(0.5)

    def _engage_budget_s(self, t) -> float | None:
        """Seconds of engagement left before the battery reaches the return threshold."""
        if t.battery_pct is None or t.lat is None:
            return None
        home = self._home_or_none()
        d = haversine_m(home[0], home[1], t.lat, t.lon) if home else 0.0
        rate = self.drain.rate()
        if rate <= 0:
            return None
        need = failsafe.return_need_pct(d, t.rel_alt_m, self.safety, self.cfg.cruise_speed_ms, rate,
                                        resilience=self.resilience)
        return (t.battery_pct - max(need, self.safety.rtl_battery_pct)) / rate

    def tune(self, **scales) -> dict | None:
        """Knowledge-base tuning for the running pursuit (bounded in Pursuit.tune)."""
        with self._lock:
            self._tuning = dict(scales)
            p = self._pursuit
        if p is None:
            return None
        applied = p.tune(**scales)
        log_event("decision", "tuning", source="knowledge", scales=scales, applied=applied)
        return applied

    def pursuit_status(self) -> dict | None:
        with self._lock:
            p = self._pursuit
        if p is None:
            return None
        last = p.state.last
        return {"phase": p.state.phase, "push_deg": p.state.push_deg, "fence_holds": p.state.fence_holds,
                "rejected_jumps": p.state.rejected_jumps,
                "target": None if last is None else {"lat": last.lat, "lon": last.lon, "confidence": last.confidence,
                                                     "age_s": round(self._now() - last.seen_at, 1),
                                                     "source": last.source}}

    def _confirmed_recovery(self, m: Mission, mode: str) -> str | None:
        """Safety review item 4: request `mode` and wait for telemetry to show
        it; a refused or unconfirmed request escalates to LAND, and LAND is
        retried while the drone is still armed. Returns the confirmed mode, or
        None only when the drone is armed and nothing was ever confirmed before
        the retry budget ran out (the operator must take manual control)."""
        confirm_s = max(0.5, RECOVERY_CONFIRM_S / self.time_scale)
        ladder = [mode] + (["LAND"] if mode != "LAND" else [])
        attempts = 0
        while not self._stop.is_set():
            step = ladder[0]
            out = CommandOutcome.request_mode(self.v, step, timeout_s=confirm_s, poll_s=min(0.1, confirm_s / 5))
            log_event("decision", "recovery_command", mission=m.id, mode=step, outcome=out.state, detail=out.detail)
            if out.ok:
                if step != mode:
                    self._set_state(m, "returning", f"{mode} لم يُنفَّذ ({out.detail})، تصعيد إلى {step}")
                return step
            log.error("mission #%d: %s %s (%s)", m.id, step, out.state, out.detail)
            t = self.v.telemetry()
            if not t.armed:
                return step
            if t.mode in PILOT_MODES:
                return t.mode
            if len(ladder) > 1:
                ladder = ladder[1:]
                continue
            attempts += 1
            if attempts >= RECOVERY_MAX_RETRIES:
                return None
            self._sleep(RECOVERY_RETRY_S)
        return None

    def _go_home(self, m: Mission, final_state: str, reason: str, mode: str = GO_HOME_MODE) -> None:
        t = self.v.telemetry()
        if not t.armed:
            m.ended_at = time.time()
            self._set_state(m, final_state, reason)
            return
        self._set_state(m, "returning", reason)
        if t.mode in PILOT_MODES:
            m.ended_at = time.time()
            self._set_state(m, final_state, reason + f" (الطيار يتحكم: {t.mode})")
            return
        # Never turn a LAND into an RTL, and don't re-command a recovery already under way.
        if t.mode == "LAND" or (t.mode in RECOVERY_MODES and mode != "LAND"):
            mode = t.mode
        else:
            mode = self._confirmed_recovery(m, mode)
            if mode is None:
                m.ended_at = time.time()
                self._set_state(m, "failed", "الطيار الآلي رفض RTL و LAND، تحكم يدوياً فوراً")
                return
        deadline = time.monotonic() + 900 / self.time_scale
        while self.v.telemetry().armed and time.monotonic() < deadline and not self._stop.is_set():
            if self.v.telemetry().mode in PILOT_MODES:
                break  # pilot took over on the way home: hands off
            if mode != "LAND" and self.v.telemetry().battery_pct is not None \
                    and self.v.telemetry().battery_pct <= self.safety.land_battery_pct \
                    and self.v.telemetry().mode != "LAND":
                mode = "LAND"  # too little left to make it home
                self.v.set_mode("LAND")
            self._sleep(1.0)
        m.ended_at = time.time()
        self._set_state(m, final_state, reason + ("" if not self.v.telemetry().armed else " (ما زال في الجو)"))
