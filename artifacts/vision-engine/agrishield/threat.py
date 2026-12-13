"""Turns raw per-frame detections into decisions.

A single frame can contain false positives, so an object only counts once the
tracker has followed it for `confirm_frames` analysed frames. For every
confirmed object we decide whether it is approaching (its box grows, i.e. it
gets closer to the camera) and whether it should launch the drone.
"""

from __future__ import annotations

from collections import deque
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


@dataclass
class ThreatEvent:
    kind: str                 # "sighting" | "approaching" | "dispatch"
    track_id: int
    label: str
    display: str
    confidence: float
    detection: Detection
    approaching: bool


class ThreatAnalyzer:
    def __init__(self, cfg: ThreatConfig, watch: dict[str, WatchClass], min_dispatch_conf: float):
        self.cfg = cfg
        self.watch = watch
        self.min_dispatch_conf = min_dispatch_conf
        self.tracks: dict[int, Track] = {}

    def update(self, detections: list[Detection], now: float) -> list[ThreatEvent]:
        events: list[ThreatEvent] = []
        for det in detections:
            if det.track_id is None:
                continue
            tr = self.tracks.get(det.track_id)
            if tr is None or tr.label != det.label:
                tr = Track(det.track_id, det.label, now, now)
                self.tracks[det.track_id] = tr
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

            if (
                tr.confirmed
                and not tr.dispatch_requested
                and wc is not None
                and wc.dispatch
                and tr.best_conf >= self.min_dispatch_conf
                and (tr.approaching or not self.cfg.require_approach)
            ):
                tr.dispatch_requested = True
                events.append(ThreatEvent("dispatch", tr.track_id, tr.label, display, tr.best_conf, det, tr.approaching))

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
