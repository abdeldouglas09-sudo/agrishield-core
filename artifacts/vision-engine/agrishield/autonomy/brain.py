"""The tactical brain: one object per engagement that turns sightings into
decisions, and says why.

    sightings (any camera, any class) ──▶ SounderTracker ──▶ rank() ──▶ target (with hysteresis)
                    │                                                   │
                    └──▶ safety buffers (livestock, dogs, people)       ▼
                                                     predict_escape / intercept_time
                                                                        │
                                                     choose_push (terrain-aware)
                                                                        │
                                                     TacticSelector (anti-habituation)
                                                                        ▼
                                          Pursuit (pursuit.py) flies it under the same guard

The brain never relaxes a safety limit: the geofence, battery, link and
pilot rules in failsafe.py / vehicle_guard.py run before and after it. Its
outputs only *move* the drone's aim point, change the tactic, or make the
drone hold (when a waypoint would pass over protected animals).

Every decision goes to an ExplainLog: a ring buffer the dashboard streams
("why a sounder and not cattle", "predicted escape path", "chosen tactic"),
and to the structured decision log (data/logs/decision.jsonl, event "explain").
"""

from __future__ import annotations

import itertools
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from ..fleet.geometry import LocalFrame, dist, offset
from ..jsonlog import log_event
from .behavior_texas import (Motion, PushChoice, Sighting, Sounder, SounderTracker, Terrain, Threat, choose_push,
                             explain_classification, intercept_time, kind_of, predict_escape, rank)
from .config import AutonomyConfig
from .tactics import HabituationStore, Tactic, TacticSelector


@dataclass
class Explanation:
    seq: int
    at: float            # wall clock (epoch s)
    kind: str            # classify | target | predict | intercept | push | tactic | safety | phase | battery
    text: str
    confidence: float | None = None
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"seq": self.seq, "at": self.at, "kind": self.kind, "text": self.text,
                "confidence": self.confidence, "data": self.data}


class ExplainLog:
    """Shared across engagements (lives on the MissionRunner) so the dashboard
    feed keeps its history between missions."""

    def __init__(self, maxlen: int = 300):
        self._items: deque[Explanation] = deque(maxlen=maxlen)
        self._seq = itertools.count(1)
        self._lock = threading.Lock()
        self._last_text: dict[str, tuple[str, float]] = {}

    def add(self, kind: str, text: str, confidence: float | None = None, *, dedupe_s: float = 0.0, **data) -> Explanation | None:
        now = time.time()
        with self._lock:
            prev = self._last_text.get(kind)
            if dedupe_s and prev and prev[0] == text and now - prev[1] < dedupe_s:
                return None
            self._last_text[kind] = (text, now)
            e = Explanation(next(self._seq), now, kind, text,
                            None if confidence is None else round(float(confidence), 3), data)
            self._items.append(e)
        log_event("decision", "explain", kind=kind, text=text, confidence=e.confidence, **data)
        return e

    def since(self, seq: int = 0, limit: int = 100) -> list[dict]:
        with self._lock:
            items = [e.to_dict() for e in self._items if e.seq > seq]
        return items[-limit:]

    @property
    def last_seq(self) -> int:
        with self._lock:
            return self._items[-1].seq if self._items else 0


@dataclass
class Buffer:
    xy: tuple[float, float]
    radius_m: float
    what: str
    seen: float


class TacticalBrain:
    def __init__(
        self,
        cfg: AutonomyConfig,
        *,
        frame: LocalFrame,
        boundary_xy: list[tuple[float, float]],
        protected_xy: list[list[tuple[float, float]]],
        gate: float,
        log: ExplainLog | None = None,
        habituation: HabituationStore | None = None,
    ):
        self.cfg = cfg
        self.tx = cfg.texas
        self.frame = frame
        self.boundary = boundary_xy
        self.protected = protected_xy
        self.gate = gate
        self.log = log or ExplainLog()
        self.terrain = Terrain(frame, self.tx.terrain, boundary_xy)
        self.tracker = SounderTracker(self.tx, frame)
        self.tactics = TacticSelector(self.tx, cfg.payload, habituation or HabituationStore(self.tx.habituation_file or None))
        self.buffers: list[Buffer] = []
        self.target_id: int | None = None
        self.threats: list[Threat] = []
        self.motions: dict[int, Motion] = {}
        self.prediction: dict | None = None
        self.push: PushChoice | None = None
        self.intercept: dict | None = None
        self.engage_budget_s: float | None = None
        self.holds = 0
        self._explained: set[tuple] = set()
        self._lock = threading.RLock()

    # ── Inputs ────────────────────────────────────────────────────────────────

    def observe(self, sightings: list[Sighting], now: float) -> bool:
        """Feed located sightings of any class. Returns True when the target changed."""
        with self._lock:
            hogs = [s for s in sightings if kind_of(s.label) == "hog"]
            for s in sightings:
                k = kind_of(s.label)
                if k in ("livestock", "dog", "human"):
                    r = {"livestock": self.tx.cattle_buffer_m, "dog": self.tx.dog_buffer_m,
                         "human": self.tx.human_buffer_m}[k]
                    xy = self.frame.to_xy(s.lat, s.lon)
                    self.buffers = [b for b in self.buffers if not (b.what == s.label and dist(b.xy, xy) < 10.0)]
                    self.buffers.append(Buffer(xy, r, s.label, now))
                    key = ("buffer", s.label, round(xy[0] / 25), round(xy[1] / 25))
                    if key not in self._explained:
                        self._explained.add(key)
                        verdict, conf, why = explain_classification(s, gate=self.gate)
                        self.log.add("safety", f"{s.label} seen: {r:.0f} m protection buffer; " + "; ".join(why[1:]),
                                     conf, label=s.label, verdict=verdict, radius_m=r)
            self.buffers = [b for b in self.buffers if now - b.seen <= self.tx.buffer_ttl_s]
            # Item 6: prune before matching, so a long-gone group cannot absorb a new sighting.
            self.tracker.prune(now, max(self.cfg.lost_after_s * 3, 60.0))
            touched = self.tracker.update(hogs, now)
            for snd in touched:
                if ("classify", snd.id) not in self._explained:
                    self._explained.add(("classify", snd.id))
                    best = max(snd.members, key=lambda m: m.confidence)
                    if snd.size > 1 and not best.group:
                        best = Sighting(**{**best.__dict__, "group": snd.size})
                    verdict, conf, why = explain_classification(best, gate=self.gate)
                    self.log.add("classify", f"group {snd.id} classified {verdict}: " + "; ".join(why), conf,
                                 sounder=snd.id, verdict=verdict, size=snd.size)
            self.tracker.prune(now, max(self.cfg.lost_after_s * 3, 60.0))
            for snd in self.tracker.sounders.values():
                self.motions[snd.id] = self.tracker.motion(snd)
            self.threats = rank(list(self.tracker.sounders.values()), self.motions, self.terrain, self.protected)
            return self._retarget()

    def _retarget(self) -> bool:
        if not self.threats:
            return False
        top = self.threats[0]
        cur = next((t for t in self.threats if t.sounder_id == self.target_id), None)
        if cur is None:
            changed = self.target_id is not None
            self.target_id = top.sounder_id
            self.log.add("target", f"target: group {top.sounder_id} ({', '.join(top.reasons)})", min(top.score / 10, 1),
                         sounder=top.sounder_id, score=top.score)
            return changed
        if top.sounder_id != cur.sounder_id and top.score >= cur.score * self.tx.switch_ratio:
            self.log.add("target", f"switching to group {top.sounder_id}: threat {top.score:.1f} vs {cur.score:.1f} "
                                   f"({', '.join(top.reasons)})", min(top.score / 10, 1),
                         sounder=top.sounder_id, previous=cur.sounder_id)
            self.target_id = top.sounder_id
            return True
        return False

    def track_point(self, s: Sighting, max_jump_m: float, lost_after_s: float) -> bool | None:
        """Safety review item 6: a single-point fix is a position update of the
        current target (one target representation, owned here). None = no
        target yet (feed it with observe()); False = rejected as a jump."""
        with self._lock:
            tgt = self.target()
            if tgt is None:
                return None
            xy = self.frame.to_xy(s.lat, s.lon)
            if dist(xy, tgt.pos) > max_jump_m and s.t - tgt.last_seen < lost_after_s:
                self.log.add("target", f"ignored a fix {dist(xy, tgt.pos):.0f} m from group {tgt.id} "
                                       f"(more than {max_jump_m:.0f} m in {s.t - tgt.last_seen:.0f} s)",
                             None, dedupe_s=10.0, sounder=tgt.id)
                return False
            self.tracker.track_point(tgt, xy, s.t, s.confidence)
            self.motions[tgt.id] = self.tracker.motion(tgt)
            return True

    def target(self) -> Sounder | None:
        with self._lock:
            return self.tracker.sounders.get(self.target_id) if self.target_id is not None else None

    def target_motion(self) -> Motion:
        return self.motions.get(self.target_id, Motion()) if self.target_id is not None else Motion()

    # ── Decisions ─────────────────────────────────────────────────────────────

    def sensitive_near(self, herd_xy, radius_extra_m: float = 40.0) -> list[Buffer]:
        return [b for b in self.buffers if dist(b.xy, herd_xy) <= b.radius_m + radius_extra_m]

    def intercept_aim(self, herd_xy, drone_xy, drone_speed: float) -> tuple[tuple[float, float], dict]:
        """Where the herd will be when the drone gets there (constant velocity)."""
        m = self.target_motion()
        t = intercept_time(drone_xy, max(drone_speed, 1.0), herd_xy, (m.vx, m.vy)) if drone_xy else None
        if t is None or m.speed_ms < 0.2:
            aim, info = herd_xy, {"t_s": None, "lead_m": 0.0}
        else:
            t = min(t, self.tx.horizon_s)
            aim = (herd_xy[0] + m.vx * t, herd_xy[1] + m.vy * t)
            info = {"t_s": round(t, 1), "lead_m": round(dist(aim, herd_xy), 1)}
        info.update(speed_ms=round(m.speed_ms, 2), heading_deg=m.heading_deg, cohesion=m.cohesion)
        if info["lead_m"] > 3 and (self.intercept is None or abs(self.intercept.get("lead_m", 0) - info["lead_m"]) > 10):
            self.log.add("intercept", f"herd moving {m.speed_ms:.1f} m/s heading {m.heading_deg:.0f}°: aiming "
                                      f"{info['lead_m']:.0f} m ahead (intercept in {info['t_s']:.0f} s)", None, **info)
        self.intercept = info
        return aim, info

    def predict(self, herd_xy, drone_xy, *, disturbed: bool) -> list[tuple[float, float]]:
        m = self.target_motion()
        path, why = predict_escape(herd_xy, m, drone_xy, self.terrain, self.tx, disturbed=disturbed)
        crops = [z for z in self.protected] + [f.pts for f in self.terrain.of("crop")]
        from .behavior_texas import _path_hits
        into_crops = any(_path_hits(z, herd_xy, path[-1]) for z in crops) if path else False
        latlon = [list(map(lambda v: round(v, 7), self.frame.to_latlon(*p))) for p in path]
        self.prediction = {"path": latlon, "into_crops": into_crops, **why}
        text = {"flee_to_cover": f"if pushed, expected to run to {why.get('cover_kind')} '{why.get('cover')}'"
                                  + (" (inside the farm!)" if why.get("cover_inside_farm") else " (outside the farm)"),
                "flee_from_drone": "if pushed, expected to run straight away from the drone (no cover mapped nearby)",
                "constant_velocity": "undisturbed: predicted to keep its current course"}[why["model"]]
        if into_crops:
            text += "; predicted path crosses crops"
        self.log.add("predict", text, None, dedupe_s=30.0, **{k: v for k, v in self.prediction.items() if k != "path"})
        return path

    def choose_push(self, herd_xy, base_deg: float) -> PushChoice:
        bufs = [(b.xy, b.radius_m, b.what) for b in self.buffers]
        pc = choose_push(herd_xy, base_deg, self.terrain, self.protected, bufs, self.cfg.max_push_deviation_deg)
        if self.push is None or abs((pc.bearing_deg - self.push.bearing_deg + 540) % 360 - 180) >= 15:
            good = [r for r in pc.reasons if not r.startswith("warning: ")]
            bad = [r[len("warning: "):] for r in pc.reasons if r.startswith("warning: ")]
            why = "; ".join(good) if good else "shortest way out, away from the crops"
            if bad:
                why += " (least-bad option: " + "; ".join(bad) + ")"
            self.log.add("push", f"push direction {pc.bearing_deg:.0f}°: {why}", None,
                         push_deg=round(pc.bearing_deg, 1), base_deg=round(base_deg, 1))
        self.push = pc
        return pc

    def deter(self, mission_t: float, herd_xy, push_deg: float) -> Tactic:
        m = self.target_motion()
        sensitive = bool(self.sensitive_near(herd_xy))
        if self.tactics.cur is None:
            t, why = self.tactics.first(time.time(), herd_xy, sensitive_nearby=sensitive, mission_t=mission_t)
            self.log.add("tactic", f"deterrence: {t.name} ({why})", self.tactics.store.effectiveness(t.name),
                         tactic=t.name)
            return t
        t, why = self.tactics.update(mission_t, time.time(), herd_xy, m.speed_ms, push_deg, sensitive_nearby=sensitive)
        if why:
            self.log.add("tactic", why, self.tactics.store.effectiveness(t.name), tactic=t.name)
        return t

    def safe_point(self, p, herd_xy, standoff_m: float, push_deg: float):
        """Move a driver-slot point out of every protection buffer, or None (hold)."""
        def ok(q):
            return all(dist(q, b.xy) > b.radius_m for b in self.buffers)
        if ok(p):
            return p
        for d in (20, -20, 40, -40, 60, -60, 90, -90, 120, -120):
            q = offset(herd_xy, push_deg + 180.0 + d, standoff_m)
            if ok(q):
                self.log.add("safety", f"driver slot moved {d:+d}° to stay clear of protected animals", None,
                             dedupe_s=15.0, shift_deg=d)
                return q
        self.holds += 1
        self.log.add("safety", "no safe driver slot: holding position (protected animals around the herd)", None,
                     dedupe_s=15.0)
        return None

    def battery(self, budget_s: float | None) -> None:
        self.engage_budget_s = budget_s
        if budget_s is not None and budget_s < 90:
            self.log.add("battery", f"about {max(budget_s, 0):.0f} s of pushing left before the return-home "
                                    "threshold; the drone will return on its own (with a fleet, the next drone "
                                    "takes over the sector)", None, dedupe_s=60.0, budget_s=round(budget_s))

    # ── Status ────────────────────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            tgt = self.target()
            m = self.target_motion()
            return {
                "target": None if tgt is None else {
                    "id": tgt.id, "size": tgt.size, "lat": round(self.frame.to_latlon(*tgt.pos)[0], 7),
                    "lon": round(self.frame.to_latlon(*tgt.pos)[1], 7), "confidence": round(tgt.best_conf, 3),
                    "thermal": tgt.thermal, "speed_ms": round(m.speed_ms, 2), "heading_deg": m.heading_deg,
                    "cohesion": m.cohesion, "adults": m.adults, "piglets": m.piglets,
                    "lead": None if m.lead is None else [round(v, 7) for v in self.frame.to_latlon(*m.lead)],
                },
                "threats": [t.__dict__ for t in self.threats[:6]],
                "buffers": [{"lat": round(self.frame.to_latlon(*b.xy)[0], 7), "lon": round(self.frame.to_latlon(*b.xy)[1], 7),
                             "radius_m": b.radius_m, "what": b.what} for b in self.buffers],
                "prediction": self.prediction,
                "intercept": self.intercept,
                "push": None if self.push is None else {"bearing_deg": round(self.push.bearing_deg, 1),
                                                        "reasons": self.push.reasons},
                "tactic": self.tactics.status(),
                "habituation": self.tactics.store.summary(),
                "terrain_features": len(self.terrain.features),
                "engage_budget_s": None if self.engage_budget_s is None else round(self.engage_budget_s),
                "holds": self.holds,
            }


def angle_diff(a: float, b: float) -> float:
    return abs((a - b + 540.0) % 360.0 - 180.0)

