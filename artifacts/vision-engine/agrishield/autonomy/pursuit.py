"""The autonomous pursuit state machine (pure logic, no I/O).

    PATROL ──hog confirmed──▶ AUTONOMOUS_INTERCEPT ──within track_radius──▶ TARGET_VERIFY
                                    ▲                                         │ track_confirm_s
                                    │                                         ▼
                                 SEARCH ◀──────no fresh position─────── DETERRENCE (push out)
                                    │                                         │
                       search_s over│                       herd outside farm │ / max_engage_s
                                    ▼                                         ▼
                                  RTL ("lost")                     RTL ("pushed_out" / "time")

(Phase names in code are the lower-case forms, see autonomy/states.py.)

`step()` is called every half second by the mission runner (mission.py) with
the drone position and the freshest target position, and returns where to
fly. It never decides anything about safety: the runner's guard (battery,
geofence, link loss, pilot override, mission time) runs before every step and
can end the pursuit at any moment. What `step()` adds on top:

  * altitude is always clamped to [min_alt_m, safety.max_alt_m];
  * a waypoint the geofence would refuse is never sent (the drone holds and
    keeps watching instead), so it never chases a hog off the farm;
  * a target position that jumps implausibly far is ignored (wrong track).

Deterrence uses the same push geometry as the multi-drone herding
(fleet/herding.py): one drone takes the driver slot, behind the herd on the
crop side, so the herd's natural flight direction is out of the farm.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Callable

from ..fleet.config import HerdingConfig
from ..fleet.geometry import LocalFrame, bearing, contains, dist, offset
from ..fleet.herding import herd_is_out, push_bearing
from ..geo import haversine_m
from .behavior_texas import Sighting, kind_of
from .brain import ExplainLog, TacticalBrain
from .config import AutonomyConfig

# A camera scene with hogs this recent (mission s) owns the brain's sounder membership.
SCENE_FRESH_S = 3.0

PHASES = ("patrol", "autonomous_intercept", "target_verify", "deterrence", "search")


@dataclass
class Observation:
    lat: float
    lon: float
    seen_at: float          # mission-time seconds
    confidence: float = 0.0
    source: str = ""        # camera name


@dataclass
class Command:
    phase: str
    goto: tuple[float, float, float] | None = None   # lat, lon, alt
    look_at: tuple[float, float] | None = None
    speed_ms: float | None = None
    done: str = ""          # non-empty: pursuit over, with this reason
    note: str = ""          # why (shown on the dashboard)
    tactic: str = ""        # deterrence tactic (tactics.py), "" outside deterrence
    light: str = "off"      # payload wanted by the tactic
    sound: str = "off"


@dataclass
class PursuitState:
    phase: str = "autonomous_intercept"
    phase_since: float = 0.0
    engaged_at: float = 0.0
    last: Observation | None = None
    push_deg: float | None = None
    rejected_jumps: int = 0
    fence_holds: int = 0
    history: list[tuple[float, str]] = field(default_factory=list)

    def enter(self, phase: str, now: float) -> None:
        if phase != self.phase:
            self.phase = phase
            self.phase_since = now
            self.history.append((now, phase))


class Pursuit:
    """One engagement against one herd."""

    def __init__(
        self,
        cfg: AutonomyConfig,
        *,
        home: tuple[float, float],
        boundary: list[list[float]],
        max_alt_m: float,
        fence_violation: Callable[[float, float, float], str],
        now: float,
        explain: ExplainLog | None = None,
        habituation=None,
        gate: float = 0.5,
    ):
        self.cfg = cfg
        self.base = cfg
        self.home = home
        self.max_alt_m = max_alt_m
        self.fence_violation = fence_violation
        pts = [tuple(p) for p in boundary] if len(boundary) >= 3 else [home]
        self.frame = LocalFrame.around(pts)  # type: ignore[arg-type]
        self.boundary_xy = [self.frame.to_xy(a, b) for a, b in boundary] if len(boundary) >= 3 else []
        self.protected_xy = [[self.frame.to_xy(a, b) for a, b in z] for z in cfg.protected_zones if len(z) >= 3]
        self.herding = HerdingConfig(standoff_m=cfg.standoff_m, herd_alt_m=cfg.deter_alt_m,
                                     max_push_deviation_deg=cfg.max_push_deviation_deg,
                                     exit_margin_m=cfg.exit_margin_m)
        self.state = PursuitState(phase="autonomous_intercept", phase_since=now, engaged_at=now)
        self.state.history.append((now, "autonomous_intercept"))
        self.brain: TacticalBrain | None = None
        if cfg.texas.enabled:
            self.brain = TacticalBrain(cfg, frame=self.frame, boundary_xy=self.boundary_xy,
                                       protected_xy=self.protected_xy, gate=gate, log=explain,
                                       habituation=habituation)
        self.drone_speed_ms = cfg.intercept_speed_ms
        self._scene_at: float | None = None   # mission time of the last scene with hogs in it

    # ── Inputs ────────────────────────────────────────────────────────────────

    def tune(self, *, track_confirm_scale: float = 1.0, search_radius_scale: float = 1.0) -> dict:
        """Knowledge-base advice may only make the drone more careful: watch
        longer before pushing, search a wider circle. Clamped to 1.0-2.0;
        altitudes, speeds, fence and battery are never tunable from here."""
        tc = min(max(float(track_confirm_scale), 1.0), 2.0)
        sr = min(max(float(search_radius_scale), 1.0), 2.0)
        self.cfg = dataclasses.replace(self.cfg, track_confirm_s=self.base.track_confirm_s * tc,
                                       search_radius_m=self.base.search_radius_m * sr)
        return {"track_confirm_s": self.cfg.track_confirm_s, "search_radius_m": self.cfg.search_radius_m}

    def observe(self, obs: Observation) -> bool:
        """A new position estimate. False if it was rejected as an implausible jump."""
        last = self.state.last
        if last is not None and haversine_m(last.lat, last.lon, obs.lat, obs.lon) > self.cfg.max_target_jump_m:
            # Accept the jump only once the old track has gone stale.
            if obs.seen_at - last.seen_at < self.cfg.lost_after_s:
                self.state.rejected_jumps += 1
                return False
        self.state.last = obs
        # A bare single-point fix only reaches the brain when no full scene came
        # in recently: otherwise it would replace the sounder's members (8 hogs
        # with sizes) by one point and break adults / piglets, cohesion and the
        # lead estimate. Found running tools/demo_texas_hog_mission.py on SITL.
        scene_fresh = self._scene_at is not None and obs.seen_at - self._scene_at <= SCENE_FRESH_S
        if self.brain is not None and not scene_fresh:
            self.brain.observe([Sighting("wild boar", obs.lat, obs.lon, obs.seen_at, obs.confidence, obs.source)],
                               obs.seen_at)
        return True

    def observe_scene(self, sightings: list[Sighting], now: float) -> None:
        """Every located sighting of the moment (hogs, livestock, dogs, people).
        The brain picks the target; its position becomes the pursuit's track."""
        if self.brain is None:
            hogs = [s for s in sightings if s.label.lower() in ("wild boar", "feral_hog", "hog")]
            if hogs:
                best = max(hogs, key=lambda s: s.confidence)
                self.observe(Observation(best.lat, best.lon, best.t, best.confidence, best.source))
            return
        if any(kind_of(x.label) == "hog" for x in sightings):
            self._scene_at = now
        switched = self.brain.observe(sightings, now)
        tgt = self.brain.target()
        if tgt is None or tgt.last_seen < now - 1e-6 and not switched:
            return
        lat, lon = self.frame.to_latlon(*tgt.pos)
        obs = Observation(lat, lon, tgt.last_seen, tgt.best_conf, "brain")
        if switched:
            self.state.last = obs            # a deliberate target switch is not a "jump"
        else:
            self.state.last = obs if self.state.last is None else self.state.last
            last = self.state.last
            if haversine_m(last.lat, last.lon, lat, lon) <= self.cfg.max_target_jump_m \
                    or obs.seen_at - last.seen_at >= self.cfg.lost_after_s:
                self.state.last = obs
            else:
                self.state.rejected_jumps += 1

    # ── Geometry ──────────────────────────────────────────────────────────────

    def _alt(self, alt: float) -> float:
        return self.cfg.clamp_alt(alt, self.max_alt_m)

    def _push(self, herd_xy) -> float:
        if self.boundary_xy:
            deg, _ = push_bearing(herd_xy, self.boundary_xy, self.protected_xy, self.herding)
        else:
            origin = self.frame.to_xy(*self.home)
            deg = bearing(origin, herd_xy) if dist(origin, herd_xy) > 1.0 else 0.0
        if self.brain is not None:
            deg = self.brain.choose_push(herd_xy, deg).bearing_deg
        return deg

    def herd_out(self, lat: float, lon: float) -> bool:
        if self.boundary_xy:
            return herd_is_out(self.frame.to_xy(lat, lon), self.boundary_xy, self.herding)
        return haversine_m(self.home[0], self.home[1], lat, lon) >= self.cfg.clear_distance_m

    def _behind(self, lat: float, lon: float, standoff: float, lateral_deg: float = 0.0
                ) -> tuple[float, float, float] | tuple[None, None, float]:
        """Driver slot: behind the herd, opposite the push direction (optionally
        swung sideways by a flanking tactic). With the brain, a slot inside a
        livestock / people buffer is moved, or (None, None) = hold."""
        h = self.frame.to_xy(lat, lon)
        push = self._push(h)
        self.state.push_deg = round(push, 1)
        p = offset(h, push + 180.0 + lateral_deg, standoff)
        if self.brain is not None:
            q = self.brain.safe_point(p, h, standoff, push)
            if q is None:
                return None, None, push
            p = q
        return (*self.frame.to_latlon(*p), push)

    def _in_buffer(self, xy) -> bool:
        if self.brain is None:
            return False
        return any(dist(xy, b.xy) <= b.radius_m for b in self.brain.buffers)

    def buffers_latlon(self) -> list[tuple[tuple[float, float], float, str]]:
        """The brain's live protection buffers, for the flight guard's envelope."""
        if self.brain is None:
            return []
        return [(self.frame.to_latlon(*b.xy), b.radius_m, b.what) for b in self.brain.buffers]

    def _goto(self, lat, lon, alt):
        return None if lat is None else self._safe_goto(lat, lon, alt)

    def _safe_goto(self, lat: float, lon: float, alt: float) -> tuple[float, float, float] | None:
        if self.fence_violation(lat, lon, alt):
            self.state.fence_holds += 1
            return None
        return lat, lon, alt

    # ── The machine ───────────────────────────────────────────────────────────

    def step(self, now: float, drone: tuple[float, float] | None) -> Command:
        c, st = self.cfg, self.state
        if now - st.engaged_at > c.max_engage_s:
            return Command(st.phase, done="time", note="انتهى الوقت الأقصى للمطاردة")
        obs = st.last
        fresh = obs is not None and now - obs.seen_at <= c.lost_after_s

        if obs is not None and self.herd_out(obs.lat, obs.lon):
            return Command(st.phase, look_at=(obs.lat, obs.lon), done="pushed_out",
                           note="القطيع خرج من حدود المزرعة")

        if not fresh:
            if obs is None:
                return Command(st.phase, done="lost", note="لا يوجد موقع للهدف")
            st.enter("search", now)
            if now - st.phase_since > c.search_s:
                return Command("search", done="lost", note="فُقد أثر القطيع")
            # Slow orbit around the last known position (4 points, one per ~quarter of search_s).
            # Safety review item 2: an orbit point inside a livestock / dog / people
            # buffer (or outside the fence) is skipped; if none is safe, hold.
            k = int((now - st.phase_since) / max(c.search_s / 4, 1.0)) % 4
            centre = self.frame.to_xy(obs.lat, obs.lon)
            alt = self._alt(c.track_alt_m)
            for i in range(4):
                q = offset(centre, ((k + i) % 4) * 90.0, c.search_radius_m)
                if not self._in_buffer(q):
                    lat, lon = self.frame.to_latlon(*q)
                    if not self.fence_violation(lat, lon, alt):
                        return Command("search", (lat, lon, alt), (obs.lat, obs.lon),
                                       c.track_speed_ms, note="يبحث حول آخر موقع")
            self.state.fence_holds += 1
            return Command("search", None, (obs.lat, obs.lon), c.track_speed_ms,
                           note="no safe search point (people / livestock buffers or fence): holding")

        d = haversine_m(drone[0], drone[1], obs.lat, obs.lon) if drone else float("inf")
        if st.phase == "search":
            st.enter("autonomous_intercept" if d > c.track_radius_m else "target_verify", now)

        if st.phase in ("autonomous_intercept", "patrol"):
            if d > c.track_radius_m:
                st.enter("autonomous_intercept", now)
                # Aim at the driver slot, not at the hogs: arriving from behind
                # pushes them the right way instead of scattering them inward.
                # The brain leads a moving herd: aim where it will be on arrival.
                alat, alon = obs.lat, obs.lon
                if self.brain is not None and drone is not None:
                    aim, _ = self.brain.intercept_aim(self.frame.to_xy(obs.lat, obs.lon),
                                                      self.frame.to_xy(*drone), c.intercept_speed_ms)
                    alat, alon = self.frame.to_latlon(*aim)
                    self.brain.predict(self.frame.to_xy(obs.lat, obs.lon), self.frame.to_xy(*drone), disturbed=False)
                lat, lon, _ = self._behind(alat, alon, c.standoff_m)
                return Command("autonomous_intercept", self._goto(lat, lon, self._alt(c.intercept_alt_m)),
                               (obs.lat, obs.lon), c.intercept_speed_ms, note=f"اعتراض: {d:.0f} م")
            st.enter("target_verify", now)

        if st.phase == "target_verify":
            lat, lon, _ = self._behind(obs.lat, obs.lon, c.standoff_m * 1.5)
            if now - st.phase_since >= c.track_confirm_s:
                st.enter("deterrence", now)
            else:
                if self.brain is not None and drone is not None:
                    self.brain.predict(self.frame.to_xy(obs.lat, obs.lon), self.frame.to_xy(*drone), disturbed=True)
                return Command("target_verify", self._goto(lat, lon, self._alt(c.track_alt_m)), (obs.lat, obs.lon),
                               c.track_speed_ms, note="يتتبع من الخلف")

        # deter
        if self.brain is None:
            lat, lon, push = self._behind(obs.lat, obs.lon, c.standoff_m)
            return Command("deterrence", self._safe_goto(lat, lon, self._alt(c.deter_alt_m)), (obs.lat, obs.lon),
                           c.deter_speed_ms, note=f"يدفع القطيع باتجاه {push:.0f}°")
        h = self.frame.to_xy(obs.lat, obs.lon)
        push = self._push(h)
        tactic = self.brain.deter(now, h, push)
        alt = c.min_alt_m if tactic.low else c.deter_alt_m
        if self.brain.sensitive_near(h):
            alt = max(alt, c.track_alt_m)   # livestock / people nearby: stay high, no stampede
        lat, lon, push = self._behind(obs.lat, obs.lon, c.standoff_m, self.brain.tactics.lateral())
        if drone is not None:
            self.brain.predict(h, self.frame.to_xy(*drone), disturbed=True)
        return Command("deterrence", self._goto(lat, lon, self._alt(alt)), (obs.lat, obs.lon),
                       c.deter_speed_ms, note=f"يدفع القطيع باتجاه {push:.0f}° ({tactic.name})",
                       tactic=tactic.name, light=tactic.light, sound=tactic.sound)
