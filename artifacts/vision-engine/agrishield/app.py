"""Wires everything together: cameras -> detection -> decisions -> drone."""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Callable

import cv2
import numpy as np

from .camera import CameraReader
from .config import AppConfig, CameraConfig
from .detector import Detection, Detector
from .events import EventStore, Notifier
from .failsafe import FailsafeEvent, FailsafeMonitor
from .geo import object_height_m, project_to_ground
from .mission import Mission, MissionRunner, MissionTarget
from .threat import ThreatAnalyzer, ThreatEvent
from .vehicle import Vehicle

log = logging.getLogger(__name__)

MISSION_STATE_AR = {
    "launching": "الدرون يقلع",
    "transit": "الدرون في الطريق إلى الهدف",
    "on_station": "الدرون فوق الهدف ويراقب",
    "returning": "الدرون يعود إلى نقطة الإقلاع",
    "completed": "انتهت المهمة",
    "cancelled": "أُلغيت المهمة",
    "failed": "فشلت المهمة",
}

DetectorFactory = Callable[[], "Detector"]


class CameraPipeline:
    def __init__(self, app: "AgriShield", cam: CameraConfig, detector_factory: DetectorFactory):
        self.app = app
        self.cfg = cam
        self.reader = CameraReader(cam.name, cam.resolved_source())
        self.detector_factory = detector_factory
        self.detector: Detector | None = None
        self.analyzer = ThreatAnalyzer(app.cfg.threat, app.watch, app.cfg.safety.min_dispatch_conf)
        self._jpeg: bytes | None = None
        self._jpeg_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_detections: list[Detection] = []
        self.last_rejected: list[Detection] = []
        self.rejected_total: dict[str, int] = {}
        self.analysis_fps = 0.0
        self.error: str | None = None
        self.frames_analysed = 0

    def start(self) -> None:
        self.reader.start()
        self._thread = threading.Thread(target=self._run, name=f"pipeline-{self.cfg.name}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self.reader.stop()
        if self._thread:
            self._thread.join(timeout=5)

    def jpeg(self) -> bytes | None:
        with self._jpeg_lock:
            return self._jpeg

    def status(self) -> dict:
        s = self.reader.status()
        s.update(
            {
                "analysis_fps": round(self.analysis_fps, 1),
                "frames_analysed": self.frames_analysed,
                "detector_error": self.error,
                "located": self.cfg.lat is not None,
                "aim_known": self.cfg.aim_known,
                "ignored": [
                    {"label": d.label, "reason": d.rejected, "confidence": round(d.confidence, 2),
                     "height_m": None if d.height_m is None else round(d.height_m, 2)}
                    for d in self.last_rejected
                ],
                "ignored_total": dict(self.rejected_total),
                "lat": self.cfg.lat,
                "lon": self.cfg.lon,
                "objects": [
                    {
                        "track_id": t.track_id,
                        "label": t.label,
                        "name": self.app.watch[t.label].display if t.label in self.app.watch else t.label,
                        "confidence": round(t.best_conf, 2),
                        "approaching": t.approaching,
                    }
                    for t in self.analyzer.active_tracks()
                ],
            }
        )
        return s

    def locate(self, det: Detection) -> tuple[float, float, float] | None:
        c = self.cfg
        if c.lat is None or c.lon is None:
            return None
        u, v = det.bottom_center
        # A camera that pans/auto-tracks has no known heading: target the camera itself.
        heading = c.heading_deg if c.fixed_orientation else None
        return project_to_ground(
            cam_lat=c.lat, cam_lon=c.lon, height_m=c.height_m, heading_deg=heading,
            tilt_deg=c.tilt_deg, hfov_deg=c.hfov_deg, vfov_deg=c.vfov_deg, max_range_m=c.max_range_m,
            u=u, v=v,
        )

    def screen(self, dets: list[Detection]) -> tuple[list[Detection], list[Detection]]:
        """Split detections into (kept, rejected). Livestock exclusion lives here:
        excluded classes (e.g. cattle) and boxes whose real-world height does not
        fit the class (e.g. a 1.5 m "wild boar") are rejected."""
        c = self.cfg
        kept: list[Detection] = []
        rejected: list[Detection] = []
        for d in dets:
            wc = self.app.watch.get(d.label)
            if c.aim_known and wc is not None and (wc.min_height_m is not None or wc.max_height_m is not None):
                d.height_m = object_height_m(
                    height_m=c.height_m, tilt_deg=c.tilt_deg, vfov_deg=c.vfov_deg,
                    max_range_m=c.max_range_m, v_top=d.y1, v_bottom=d.y2,
                )
            if wc is not None and wc.exclude:
                d.rejected = "excluded class"
            elif d.height_m is not None and wc is not None:
                if wc.max_height_m is not None and d.height_m > wc.max_height_m:
                    d.rejected = f"too tall for {wc.label} ({d.height_m:.1f} m > {wc.max_height_m:g} m)"
                elif wc.min_height_m is not None and d.height_m < wc.min_height_m:
                    d.rejected = f"too small for {wc.label} ({d.height_m:.2f} m < {wc.min_height_m:g} m)"
            if d.rejected:
                rejected.append(d)
                self.rejected_total[d.label] = self.rejected_total.get(d.label, 0) + 1
            else:
                kept.append(d)
        return kept, rejected

    def _run(self) -> None:
        period = 1.0 / self.app.cfg.detector.analysis_fps
        last_index = -1
        count, t0 = 0, time.monotonic()
        while not self._stop.is_set():
            if self.detector is None:
                try:
                    self.detector = self.detector_factory()
                    self.error = None
                except Exception as exc:
                    self.error = f"detector failed to load: {exc}"
                    log.exception("[%s] %s", self.cfg.name, self.error)
                    self._stop.wait(30)
                    continue
            started = time.monotonic()
            frame = self.reader.latest()
            if frame is None or frame.index == last_index:
                self._stop.wait(0.05)
                continue
            last_index = frame.index
            try:
                dets = self.detector.detect(frame.image)
            except Exception as exc:
                self.error = f"detection error: {exc}"
                log.exception("[%s] detection failed", self.cfg.name)
                self._stop.wait(5)
                continue
            self.error = None
            dets, rejected = self.screen(dets)
            self.last_detections = dets
            self.last_rejected = rejected
            self.frames_analysed += 1
            events = self.analyzer.update(dets, frame.timestamp)
            annotated = self._annotate(frame.image, dets, rejected)
            ok, buf = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 75])
            if ok:
                with self._jpeg_lock:
                    self._jpeg = buf.tobytes()
            self.app.on_detections(self, dets)
            for ev in events:
                self.app.on_threat(self, ev, annotated)

            count += 1
            if time.monotonic() - t0 >= 2.0:
                self.analysis_fps = count / (time.monotonic() - t0)
                count, t0 = 0, time.monotonic()
            remaining = period - (time.monotonic() - started)
            if remaining > 0:
                self._stop.wait(remaining)

    def _annotate(self, img: np.ndarray, dets: list[Detection], rejected: list[Detection] = ()) -> np.ndarray:
        out = img.copy()
        h, w = out.shape[:2]
        tracks = self.analyzer.tracks
        scale = max(0.5, w / 1280)
        for d in dets:
            wc = self.app.watch.get(d.label)
            tr = tracks.get(d.track_id) if d.track_id is not None else None
            color = (0, 0, 255) if wc and wc.dispatch else (0, 165, 255)
            if tr is None or not tr.confirmed:
                color = (180, 180, 180)
            p1 = (int(d.x1 * w), int(d.y1 * h))
            p2 = (int(d.x2 * w), int(d.y2 * h))
            cv2.rectangle(out, p1, p2, color, max(2, int(2 * scale)))
            text = f"{d.label} {d.confidence:.0%}"
            if d.track_id is not None:
                text += f" #{d.track_id}"
            if tr and tr.approaching:
                text += " APPROACHING"
            (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, 2)
            y = max(th + 6, p1[1])
            cv2.rectangle(out, (p1[0], y - th - 6), (p1[0] + tw + 6, y), color, -1)
            cv2.putText(out, text, (p1[0] + 3, y - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, (255, 255, 255), 2)
        for d in rejected:  # thin grey box: seen, deliberately ignored
            p1 = (int(d.x1 * w), int(d.y1 * h))
            p2 = (int(d.x2 * w), int(d.y2 * h))
            cv2.rectangle(out, p1, p2, (128, 128, 128), 1)
            text = f"{d.label} (ignored)" if d.rejected == "excluded class" else f"not {d.label}: {d.height_m:.1f} m"
            cv2.putText(out, text, (p1[0] + 3, max(14, p1[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.45 * scale,
                        (200, 200, 200), 1)
        stamp = time.strftime("%Y-%m-%d %H:%M:%S") + f"  {self.cfg.name}"
        cv2.putText(out, stamp, (10, h - 12), cv2.FONT_HERSHEY_SIMPLEX, 0.6 * scale, (255, 255, 255), 2)
        return out


class AgriShield:
    def __init__(
        self,
        cfg: AppConfig,
        *,
        vehicle: Vehicle | None = None,
        detector_factory: DetectorFactory | None = None,
        time_scale: float = 1.0,
    ):
        self.cfg = cfg
        self.watch = cfg.watch_map()
        self.started_at = time.time()
        self.store = EventStore(cfg.storage.data_dir, cfg.storage.keep_events)
        self.notifier = Notifier(cfg.notify, self.store)
        self.vehicle = vehicle if vehicle is not None else self._build_vehicle()
        self.missions: MissionRunner | None = None
        self.failsafe: FailsafeMonitor | None = None
        if self.vehicle is not None:
            self.missions = MissionRunner(self.vehicle, cfg.drone, cfg.safety, self._on_mission, time_scale)
            self.failsafe = FailsafeMonitor(
                self.vehicle, cfg.safety, cfg.drone.cruise_speed_ms, self._on_failsafe,
                mission_active=lambda: bool(self.missions and self.missions.busy), time_scale=time_scale,
            )
        cache_dir = f"{cfg.storage.data_dir}/models"
        factory = detector_factory or (lambda: Detector(cfg.detector, cfg.watch, cache_dir))
        self.pipelines = [CameraPipeline(self, c, factory) for c in cfg.cameras if c.enabled]
        self._mission_track: tuple[str, int] | None = None
        self._last_alert: dict[tuple, float] = {}
        self._lock = threading.Lock()

    # ── Setup ─────────────────────────────────────────────────────────────────

    def _build_vehicle(self) -> Vehicle | None:
        d = self.cfg.drone
        if d.type == "off":
            return None
        if d.type == "mavlink":
            from .vehicle_mavlink import MavlinkVehicle

            return MavlinkVehicle(d.connection, d.baud, target_sysid=d.target_sysid, source_system=d.source_system,
                                  signing_secret=d.signing_key, require_signing=d.require_signing)
        from .vehicle_sim import SimVehicle

        lat, lon = d.sim_home_lat, d.sim_home_lon
        if lat is None:
            lat, lon = self.cfg.safety.home_lat, self.cfg.safety.home_lon
        if lat is None:
            located = [c for c in self.cfg.cameras if c.lat is not None]
            if located:
                lat, lon = located[0].lat, located[0].lon
        if lat is None:
            log.warning("simulated drone has no home: set drone.sim_home_lat/lon or camera lat/lon")
            lat, lon = 0.0, 0.0
        return SimVehicle(lat, lon)

    def start(self) -> None:
        if self.vehicle is not None:
            self.vehicle.start()
        if self.failsafe is not None:
            self.failsafe.start()
        for p in self.pipelines:
            p.start()
        self.store.add("system", "تم تشغيل النظام", cameras=[p.cfg.name for p in self.pipelines],
                       drone=self.cfg.drone.type)
        log.info("AgriShield running with %d camera(s), drone: %s", len(self.pipelines), self.cfg.drone.type)

    def stop(self) -> None:
        if self.missions:
            self.missions.stop()
        if self.failsafe is not None:
            self.failsafe.stop()
        for p in self.pipelines:
            p.stop()
        if self.vehicle is not None:
            self.vehicle.stop()

    def pipeline(self, name: str) -> CameraPipeline | None:
        return next((p for p in self.pipelines if p.cfg.name == name), None)

    # ── Detection callbacks ───────────────────────────────────────────────────

    def on_detections(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        """Feed fresh positions of the object under investigation to the drone."""
        with self._lock:
            key = self._mission_track
        if key is None or key[0] != cam.cfg.name or self.missions is None:
            return
        for d in dets:
            if d.track_id == key[1]:
                loc = cam.locate(d)
                if loc:
                    self.missions.update_target(loc[0], loc[1])
                return

    def _throttled(self, key: tuple, interval: float) -> bool:
        """True if an alert with this key was sent less than `interval` seconds ago."""
        now = time.monotonic()
        with self._lock:
            last = self._last_alert.get(key)
            if last is not None and now - last < interval:
                return True
            self._last_alert[key] = now
            return False

    def on_threat(self, cam: CameraPipeline, ev: ThreatEvent, image: np.ndarray) -> None:
        base = dict(camera=cam.cfg.name, label=ev.label, name=ev.display, track_id=ev.track_id,
                    confidence=round(ev.confidence, 3), approaching=ev.approaching)
        loc = cam.locate(ev.detection)
        if loc:
            base.update(target_lat=round(loc[0], 7), target_lon=round(loc[1], 7), distance_m=round(loc[2], 1))
        dist_txt = f" على بعد ~{loc[2]:.0f} م" if loc and loc[2] > 0 else ""
        interval = self.cfg.threat.alert_interval_s

        if ev.kind in ("sighting", "approaching"):
            if self._throttled((cam.cfg.name, ev.kind, ev.label), interval):
                return
            count = sum(1 for t in cam.analyzer.active_tracks() if t.label == ev.label)
            what = f"{count} × {ev.display}" if count > 1 else ev.display
            if ev.kind == "sighting":
                msg = f"رصد {what} (ثقة {ev.confidence:.0%}){dist_txt} - {cam.cfg.name}"
            else:
                msg = f"⚠️ {what} يقترب{dist_txt} - {cam.cfg.name}"
            self.notifier.send(self.store.add(ev.kind, msg, image=image, count=count, **base))
            return

        # ev.kind == "dispatch"
        if self.missions is None:
            if not self._throttled((cam.cfg.name, "alert", ev.label), interval):
                msg = f"تنبيه: {ev.display} - الدرون غير مفعّل (drone.type: off)"
                self.notifier.send(self.store.add("alert", msg, image=image, **base))
            return
        if loc is None:
            if not self._throttled((cam.cfg.name, "no_location"), 3600):
                msg = f"لا يمكن إرسال الدرون: الكاميرا {cam.cfg.name} بدون إحداثيات (lat/lon)"
                self.notifier.send(self.store.add("dispatch_refused", msg, image=image, **base))
            return
        target = MissionTarget(loc[0], loc[1], f"{ev.display} #{ev.track_id}", cam.cfg.name,
                               confidence=ev.confidence)
        ok, reason, mission = self.missions.request(target)
        if ok:
            with self._lock:
                self._mission_track = (cam.cfg.name, ev.track_id)
            msg = f"🚁 تم إرسال الدرون للتحري عن {ev.display}{dist_txt} - {cam.cfg.name}"
            self.notifier.send(self.store.add("dispatch", msg, image=image, mission_id=mission.id, **base))
            return
        # Not launched: let this object ask again on a later frame (e.g. once
        # the cooldown ends or the battery is swapped) as long as it is in view.
        tr = cam.analyzer.tracks.get(ev.track_id)
        if tr is not None:
            tr.dispatch_requested = False
        if self.missions.busy or self.missions.cooldown_remaining() > 0:
            log.debug("dispatch deferred: %s", reason)
            return
        if not self._throttled(("refused", re.sub(r"\d+", "#", reason)), 300):
            msg = f"لم يُرسل الدرون: {reason}"
            self.notifier.send(self.store.add("dispatch_refused", msg, image=image, reason=reason, **base))

    def _on_mission(self, m: Mission) -> None:
        if m.state in ("completed", "cancelled", "failed"):
            with self._lock:
                self._mission_track = None
        text = MISSION_STATE_AR.get(m.state, m.state)
        msg = f"مهمة #{m.id}: {text}" + (f" ({m.reason})" if m.reason else "")
        ev = self.store.add("mission", msg, mission_id=m.id, state=m.state, reason=m.reason)
        if m.state in ("on_station", "completed", "cancelled", "failed"):
            self.notifier.send(ev)

    def _on_failsafe(self, e: FailsafeEvent) -> None:
        ev = self.store.add("failsafe", f"⚠️ {e.reason}", failsafe=e.kind, action=e.action)
        if e.kind != "link_restored":
            self.notifier.send(ev)

    # ── Manual control (dashboard) ────────────────────────────────────────────

    def manual_dispatch(self, camera: str) -> tuple[bool, str]:
        if self.missions is None:
            return False, "الدرون غير مفعّل"
        cam = self.pipeline(camera)
        if cam is None:
            return False, "كاميرا غير معروفة"
        if cam.cfg.lat is None:
            return False, "الكاميرا بدون إحداثيات (lat/lon)"
        # Aim at the most recent dispatch-worthy object if any, else the camera's view centre.
        tracks = sorted(cam.analyzer.active_tracks(), key=lambda t: t.last_seen, reverse=True)
        det = tracks[0].last if tracks else Detection("view", 0, 0.45, 0.45, 0.55, 0.75, None)
        loc = cam.locate(det)
        label = f"{tracks[0].label} #{tracks[0].track_id}" if tracks else f"منطقة رؤية {camera}"
        ok, reason, mission = self.missions.request(MissionTarget(loc[0], loc[1], label, camera), manual=True)
        if ok:
            with self._lock:
                self._mission_track = (camera, tracks[0].track_id) if tracks else None
            self.store.add("dispatch", f"🚁 إرسال يدوي للدرون - {camera}", camera=camera, mission_id=mission.id,
                           target_lat=loc[0], target_lon=loc[1])
        return ok, reason

    def recall(self) -> bool:
        return bool(self.missions and self.missions.recall())

    def status(self) -> dict:
        drone = None
        if self.vehicle is not None:
            drone = {"type": self.vehicle.kind, **self.vehicle.telemetry().to_dict()}
        return {
            "uptime_s": round(time.time() - self.started_at),
            "cameras": [p.status() for p in self.pipelines],
            "drone": drone,
            "missions": self.missions.status() if self.missions else None,
            "failsafe": self.failsafe.status() if self.failsafe else None,
            "notify": self.notifier.enabled,
        }
