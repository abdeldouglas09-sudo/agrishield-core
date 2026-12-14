"""Turns raw per-frame detections into decisions.

A single frame can contain false positives, so an object only counts once the
tracker has followed it for `confirm_frames` analysed frames. For every
confirmed object we decide whether it is approaching (its box grows, i.e. it
gets closer to the camera) and whether it should launch the drone.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field

from .config import ThreatConfig, WatchClass
from .detector import Detection


@dataclass
class Track:
    track_id: int
    label: str
    first_seen: float
    last_seen: float
    hits: int = 0
    best_conf: float = 0.0
    last: Detection | None = None
    history: deque = field(default_factory=lambda: deque(maxlen=120))  # (t, area)
    confirmed: bool = False
    approaching: bool = False
    dispatch_requested: bool = False
    verify_requested: bool = False
    # A refused dispatch / verify (no drone ready, weather) may ask again after this time.
    retry_after: float = 0.0
    # Species votes from the close-up check (detector.SpeciesCheck).
    votes: deque = field(default_factory=lambda: deque(maxlen=9))
    stage1_label: str = ""
    degraded_frames: int = 0           # frames seen at night / in fog / at dusk


@dataclass
class ThreatEvent:
    # "sighting" | "approaching" | "dispatch" | "verify" (camera cannot
    # confirm: ask a drone to look)
    kind: str
    track_id: int
    label: str
    display: str
    confidence: float
    detection: Detection
    approaching: bool
    reason: str = ""


class ThreatAnalyzer:
    def __init__(self, cfg: ThreatConfig, watch: dict[str, WatchClass], min_dispatch_conf: float):
        self.cfg = cfg
        self.watch = watch
        self.min_dispatch_conf = min_dispatch_conf
        self.tracks: dict[int, Track] = {}

    def resolve_labels(self, detections: list[Detection]) -> None:
        """Give each detection its track's voted label. The species check runs
        on some frames only and its answer can flip between frames; the vote
        over the last few checks is steadier. Ties go to the dispatch class,
        whose verify path then settles it with a drone."""
        for det in detections:
            if det.track_id is None:
                continue
            tr = self.tracks.get(det.track_id)
            if det.species is not None:
                if tr is None:
                    tr = self._new_track(det, det.label)
                tr.votes.append(det.label)
            if tr is None or not tr.votes:
                continue
            counts = Counter(tr.votes).most_common()
            best = counts[0][1]
            tied = [lab for lab, n in counts if n == best]
            dispatchers = [lab for lab in tied if (wc := self.watch.get(lab)) is not None and wc.dispatch]
            det.label = dispatchers[0] if dispatchers else tied[0]

    def _new_track(self, det: Detection, label: str, now: float = 0.0) -> Track:
        tr = Track(det.track_id, label, now, now)
        tr.votes = deque(maxlen=self.cfg.label_votes)
        self.tracks[det.track_id] = tr
        return tr

    def update(self, detections: list[Detection], now: float, degraded: bool = False) -> list[ThreatEvent]:
        events: list[ThreatEvent] = []
        for det in detections:
            if det.track_id is None:
                continue
            tr = self.tracks.get(det.track_id)
            if tr is None:
                tr = self._new_track(det, det.label, now)
            elif tr.label != det.label:
                # The vote changed its mind (e.g. "animal" -> "wild boar"):
                # same object, new class, so its alerts start over.
                tr.label = det.label
                tr.hits, tr.best_conf, tr.confirmed, tr.approaching = 0, 0.0, False, False
                tr.dispatch_requested = tr.verify_requested = False
                tr.history.clear()
            if tr.hits == 0:
                tr.first_seen = now
            if degraded:
                tr.degraded_frames += 1
            tr.hits += 1
            tr.last_seen = now
            tr.last = det
            tr.best_conf = max(tr.best_conf, det.confidence)
            tr.history.append((now, det.area))

            wc = self.watch.get(det.label)
            display = wc.display if wc else det.label

            if not tr.confirmed and tr.hits >= self.cfg.confirm_frames:
                tr.confirmed = True
                events.append(ThreatEvent("sighting", tr.track_id, tr.label, display, tr.best_conf, det, tr.approaching))

            if tr.confirmed and not tr.approaching and self._is_approaching(tr, now):
                tr.approaching = True
                events.append(ThreatEvent("approaching", tr.track_id, tr.label, display, tr.best_conf, det, True))

            sure = tr.best_conf >= self.min_dispatch_conf and not (
                tr.degraded_frames * 2 > tr.hits and tr.best_conf < self.cfg.degraded_confirm_conf)
            if (
                tr.confirmed
                and not tr.dispatch_requested
                and now >= tr.retry_after
                and wc is not None
                and wc.dispatch
                and sure
                and (tr.approaching or not self.cfg.require_approach)
            ):
                tr.dispatch_requested = True
                events.append(ThreatEvent("dispatch", tr.track_id, tr.label, display, tr.best_conf, det, tr.approaching))
            elif (
                tr.confirmed
                and not tr.dispatch_requested
                and not tr.verify_requested
                and now >= tr.retry_after
                and wc is not None
                and not wc.exclude
                and ((wc.dispatch and not sure and tr.best_conf >= self.cfg.verify_min_conf)
                     or (wc.verify and tr.approaching))
            ):
                # The camera sees something it cannot confirm: hand it to a drone.
                tr.verify_requested = True
                if wc.dispatch and not sure:
                    why = (f"low confidence {tr.best_conf:.0%}" if tr.best_conf < self.min_dispatch_conf
                           else f"{tr.best_conf:.0%} in poor light / fog")
                else:
                    why = "unidentified animal approaching"
                events.append(ThreatEvent("verify", tr.track_id, tr.label, display, tr.best_conf, det,
                                          tr.approaching, reason=why))

        # Forget tracks that left the picture.
        stale = [tid for tid, tr in self.tracks.items() if now - tr.last_seen > self.cfg.track_timeout_s]
        for tid in stale:
            del self.tracks[tid]
        return events

    def active_tracks(self) -> list[Track]:
        return [t for t in self.tracks.values() if t.confirmed]

    def _is_approaching(self, tr: Track, now: float) -> bool:
        window = [(t, a) for t, a in tr.history if now - t <= self.cfg.approach_window_s]
        if len(window) < 3:
            return False
        n = max(1, len(window) // 3)
        early = sum(a for _, a in window[:n]) / n
        late = sum(a for _, a in window[-n:]) / n
        return early > 0 and late / early >= self.cfg.approach_growth
