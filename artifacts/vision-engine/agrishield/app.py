"""Wires everything together: cameras -> detection -> decisions -> drone."""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
import time
from typing import Callable

import cv2
import numpy as np

import dataclasses
import itertools
from collections import deque
from dataclasses import dataclass, field

from .camera import CameraReader, camera_reader_args
from .conditions import Scene, enhance
from .config import AppConfig, CameraConfig
from .dataset import DatasetRecorder
from .detector import Detection, Detector, hog_label
from .events import EventStore, Notifier
from .failsafe import FailsafeEvent, FailsafeMonitor
from . import jsonlog
from .autonomy.states import of_mission
from .geo import (LocationEstimate, haversine_m, invalid_location, metres_per_pixel_air, object_height_m,
                  project_from_air, project_to_ground)
from .runtime_env import is_production
from .telemetry_validity import problems as telemetry_problems
from .mission import Mission, MissionRunner, MissionTarget
from .resilience import Resilience
from .thermal import ThermalBlobDetector
from .threat import ThreatAnalyzer, ThreatEvent
from .vehicle import Vehicle
from .vehicle_guard import GuardedVehicle
from .wall import VirtualWall, WallEvent
from .weather import WeatherGate

log = logging.getLogger(__name__)

MISSION_STATE_AR = {
    "launching": "الدرون يقلع",
    "transit": "الدرون في الطريق إلى الهدف",
    "on_station": "الدرون فوق الهدف ويراقب",
    "patrol": "الدرون في دورية",
    "autonomous_intercept": "اعتراض ذاتي: الدرون متجه خلف القطيع",
    "target_verify": "الدرون يتحقق من الهدف ويتتبعه",
    "deterrence": "الدرون يدفع القطيع خارج المزرعة",
    "search": "الدرون يبحث عن القطيع حول آخر موقع",
    "returning": "الدرون يعود إلى نقطة الإقلاع",
    "completed": "انتهت المهمة",
    "cancelled": "أُلغيت المهمة",
    "failed": "فشلت المهمة",
}

SCENE_AR = {"day": "نهار", "lowlight": "إضاءة ضعيفة (فجر/غروب)", "night_ir": "ليل (رؤية ليلية IR)",
            "fog": "ضباب/غبار", "dark": "ظلام تام"}
RESPONSE_AR = {"herd": "تهجير بالدرونات", "intruder": "تنبيه دخيل", "alert": "تنبيه"}
VERIFY_RADIUS_M = 40.0   # a drone-camera sighting this close to the target confirms it. GUESS

DetectorFactory = Callable[[], "Detector"]


@dataclass
class Verification:
    """A camera saw something it could not confirm; a drone went to look."""
    id: int
    camera: str
    label: str
    display: str
    lat: float
    lon: float
    reason: str
    started: float = field(default_factory=time.time)
    mission_id: int | None = None
    fleet_vid: int | None = None     # the fleet's verify id when the fleet flies it
    state: str = "pending"          # pending | confirmed | not_confirmed | unverified | failed
    result_label: str | None = None
    image: np.ndarray | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d.pop("image", None)
        return d


class CameraPipeline:
    def __init__(self, app: "AgriShield", cam: CameraConfig, detector_factory: DetectorFactory):
        self.app = app
        self.cfg = cam
        self.reader = CameraReader(cam.name, **camera_reader_args(cam, getattr(app.cfg, "simulation", False)))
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
        self.scene: Scene | None = None
        # (frame time, detections incl. rejected) for the optical -> thermal check
        self.history: deque[tuple[float, list[Detection]]] = deque(maxlen=60)
        self.wake_until = 0.0     # confirm_only cameras analyse only until then

    def wake(self, seconds: float) -> None:
        self.wake_until = max(self.wake_until, time.time() + seconds)

    @property
    def standby(self) -> bool:
        return self.cfg.confirm_only and time.time() > self.wake_until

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
                "located": self.cfg.lat is not None or self.cfg.mount == "drone",
                "aim_known": self.cfg.aim_known,
                "kind": self.cfg.kind,
                "mount": self.cfg.mount,
                "confirm_with": self.cfg.confirm_with or None,
                "standby": self.standby,
                "scene": self.scene.to_dict() if self.scene else None,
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

    def metres_per_px(self, width_px: int) -> float | None:
        """Ground size of a pixel, for the thermal blob sizer (drone cameras only)."""
        if self.cfg.mount != "drone":
            return None
        t = self.app.carrier_telemetry(self.cfg)
        if t is None or not t.connected or t.rel_alt_m < 3.0:
            return None
        return metres_per_pixel_air(t.rel_alt_m, self.cfg.tilt_deg, self.cfg.hfov_deg, width_px)

    def locate(self, det: Detection) -> LocationEstimate | None:
        """A ground position that may be acted on (drone, brain, virtual wall),
        or None. Safety review item 5: an unknown orientation, a point at or
        above the horizon, an uncalibrated fixed camera in production, or a
        drone camera on stale / invalid telemetry is detection-only: the
        alert still goes out, but no location is invented for it."""
        est = self.locate_estimate(det)
        return est if est is not None and est.valid else None

    def locate_estimate(self, det: Detection) -> LocationEstimate | None:
        """The projection with its validity, reason and uncertainty (for the
        dashboard and logs). None = no camera position at all."""
        c = self.cfg
        if c.mount == "drone":
            t = self.app.carrier_telemetry(c)
            if t is None or not t.connected:
                return None
            bad = telemetry_problems(t, self.app.cfg.safety)
            pos_bad = [r for _, r in bad if r.startswith(("position", "altitude", "gps"))]
            if pos_bad:
                return invalid_location("drone position not usable: " + "; ".join(pos_bad))
            if t.heading_deg is None:
                return invalid_location("drone heading unknown", t.lat, t.lon)
            u, v = det.center if c.tilt_deg >= 60 else det.bottom_center
            loc = project_from_air(lat=t.lat, lon=t.lon, alt_m=t.rel_alt_m, heading_deg=t.heading_deg,
                                   pitch_down_deg=c.tilt_deg, hfov_deg=c.hfov_deg, vfov_deg=c.vfov_deg,
                                   u=u, v=v, max_range_m=max(c.max_range_m, 400.0))
            if loc is None:
                return invalid_location("point is at or above the horizon / out of range", t.lat, t.lon)
            # GPS (~2 m) plus gimbal / heading error growing with distance.
            return LocationEstimate(*loc, valid=True, uncertainty_m=round(2.0 + 0.05 * loc[2], 1))
        if c.lat is None or c.lon is None:
            return None
        u, v = det.bottom_center
        if not c.fixed_orientation:
            # A camera that pans / auto-tracks (PTZ) has no known heading: detection only.
            return invalid_location("camera orientation unknown (fixed_orientation: false, PTZ / auto-tracking)",
                                    c.lat, c.lon)
        est = project_to_ground(
            cam_lat=c.lat, cam_lon=c.lon, height_m=c.height_m, heading_deg=c.heading_deg,
            tilt_deg=c.tilt_deg, hfov_deg=c.hfov_deg, vfov_deg=c.vfov_deg, max_range_m=c.max_range_m,
            u=u, v=v,
        )
        if est.valid and is_production() and not c.calibrated_at:
            return LocationEstimate(*est, valid=False, uncertainty_m=est.uncertainty_m,
                                    reason="camera not calibrated (set calibrated_at after surveying "
                                           "position, height, heading and tilt)")
        return est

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
            image = frame.image
            if self.standby:
                # Thermal confirm-only camera: show the live picture, skip the detector.
                if frame.index % 10 == 0:
                    ok, buf = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 70])
                    if ok:
                        with self._jpeg_lock:
                            self._jpeg = buf.tobytes()
                self._stop.wait(0.1)
                continue
            if self.cfg.kind == "rgb" and self.app.cfg.detector.enhance == "auto":
                # Night IR / dusk / fog: clean the frame up before the detector sees it.
                image, self.scene = enhance(image)
            try:
                dets = self.detector.detect(image)
            except Exception as exc:
                self.error = f"detection error: {exc}"
                log.exception("[%s] detection failed", self.cfg.name)
                self._stop.wait(5)
                continue
            self.error = None
            for d in dets:
                d.scene = self.scene.kind if self.scene else None
            self.analyzer.resolve_labels(dets)
            dets, rejected = self.screen(dets)
            self.last_detections = dets
            self.last_rejected = rejected
            self.history.append((frame.timestamp, list(dets) + list(rejected)))
            self.frames_analysed += 1
            if dets or rejected:
                jsonlog.log_event(
                    "vision", "frame", camera=self.cfg.name, source=self.cfg.kind, mount=self.cfg.mount,
                    frame=frame.index, frame_ts=round(frame.timestamp, 3),
                    infer_ms=round((time.monotonic() - started) * 1000, 1),
                    scene=self.scene.kind if self.scene else None,
                    dets=[{"label": d.label, "conf": round(d.confidence, 3), "track": d.track_id,
                           "box": [round(d.x1, 3), round(d.y1, 3), round(d.x2, 3), round(d.y2, 3)]} for d in dets],
                    rejected=len(rejected))
            events = self.analyzer.update(dets, frame.timestamp, degraded=bool(self.scene and self.scene.degraded))
            annotated = self._annotate(image, dets, rejected)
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
        if self.scene is not None and self.scene.degraded:
            stamp += f"  [{self.scene.kind}]"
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
        fleet_vehicles: dict[str, Vehicle] | None = None,
    ):
        self.cfg = cfg
        self.watch = cfg.watch_map()
        self.started_at = time.time()
        if cfg.logging.structured:
            jsonlog.configure(cfg.logging.folder or f"{cfg.storage.data_dir}/logs", cfg.logging.max_mb)
        self.store = EventStore(cfg.storage.data_dir, cfg.storage.keep_events,
                                keep_snapshot_days=cfg.storage.keep_snapshot_days,
                                max_log_mb=cfg.storage.max_log_mb)
        self.notifier = Notifier(cfg.notify, self.store)
        self.weather = WeatherGate(cfg.weather)
        # Multi-drone fleet: when enabled it flies every drone and the single
        # `drone:` section is not used (two programs must never command one drone).
        self.fleet = None
        fleet_cfg = cfg.fleet_config()
        if fleet_cfg is not None:
            from .fleet.runtime import FleetRuntime

            if vehicle is None and cfg.drone.type != "off":
                log.info("fleet enabled: the single `drone:` section is ignored")
            vehicle = None
            self.fleet = FleetRuntime(fleet_cfg, weather=self.weather, vehicles=fleet_vehicles,
                                      on_event=self._on_fleet_event, simulation=cfg.simulation)
            self.vehicle = None
        else:
            self.vehicle = vehicle if vehicle is not None else self._build_vehicle()
            # Every command to the drone goes through the flight wrapper's hard limits.
            if self.vehicle is not None and not isinstance(self.vehicle, GuardedVehicle):
                self.vehicle = GuardedVehicle(self.vehicle, cfg.safety)
        self.missions: MissionRunner | None = None
        self.failsafe: FailsafeMonitor | None = None
        # Link quality, wind, battery heat, fence look-ahead and camera health,
        # shared by the failsafe monitor and the missions (resilience.py).
        self.resilience = Resilience(cfg.safety, time_scale)
        if not cfg.autonomy.texas.habituation_file:
            cfg.autonomy.texas.habituation_file = f"{cfg.storage.data_dir}/ai/habituation.json"
        if self.vehicle is not None:
            self.missions = MissionRunner(self.vehicle, cfg.drone, cfg.safety, self._on_mission, time_scale,
                                          autonomy=cfg.autonomy, resilience=self.resilience)
            self.failsafe = FailsafeMonitor(
                self.vehicle, cfg.safety, cfg.drone.cruise_speed_ms, self._on_failsafe,
                mission_active=lambda: bool(self.missions and self.missions.busy), time_scale=time_scale,
                resilience=self.resilience, startup_check=True,
            )
        cache_dir = f"{cfg.storage.data_dir}/models"
        factory = detector_factory or (lambda: Detector(cfg.detector, cfg.watch, cache_dir))
        self.pipelines = []
        for c in cfg.cameras:
            if not c.enabled:
                continue
            p = CameraPipeline(self, c, factory)
            p.detector_factory = self._factory_for(p, factory, cache_dir, custom=detector_factory is not None)
            self.pipelines.append(p)
        self._mission_track: tuple[str, int] | None = None
        self._last_alert: dict[tuple, float] = {}
        self._lock = threading.Lock()
        boundary = cfg.safety.boundary or (fleet_cfg.boundary if fleet_cfg is not None else [])
        self.wall = VirtualWall(cfg.wall, boundary)
        self.dataset = DatasetRecorder(f"{cfg.storage.data_dir}/dataset")
        self.verifications: list[Verification] = []
        self._verify_ids = itertools.count(1)
        self._stop = threading.Event()
        self.advisor = None
        if cfg.knowledge.enabled:
            try:
                from .knowledge import Advisor, KnowledgeBase

                kb = KnowledgeBase(list(cfg.knowledge.dirs) + [f"{cfg.storage.data_dir}/knowledge"])
                for err in kb.errors:
                    log.warning("knowledge base: %s", err)
                self.advisor = Advisor(kb, top_k=cfg.knowledge.top_k)
            except Exception:
                log.exception("knowledge base failed to load: alerts go out without it")
        self.last_advice: dict | None = None

    def _factory_for(self, p: "CameraPipeline", default: DetectorFactory, cache_dir: str, custom: bool):
        c = p.cfg
        if c.model:
            det_cfg = dataclasses.replace(self.cfg.detector, model=c.model)
            return lambda: Detector(det_cfg, self.cfg.watch, cache_dir)
        if c.kind == "thermal" and not custom:
            hog = hog_label(self.cfg.watch) or "wild boar"
            return lambda: ThermalBlobDetector(self.cfg.thermal, hog, metres_per_px=p.metres_per_px)
        return default

    # ── Setup ─────────────────────────────────────────────────────────────────

    def _build_vehicle(self) -> Vehicle | None:
        d = self.cfg.drone
        if d.type == "off":
            return None
        if self.cfg.simulation and d.sim_connection:
            from .vehicle_mavlink import MavlinkVehicle

            log.info("simulation mode: drone over MAVLink at %s (SITL / mock autopilot)", d.sim_connection)
            return MavlinkVehicle(d.sim_connection, d.baud, target_sysid=d.target_sysid,
                                  source_system=d.source_system)
        if d.type == "mavlink" and not self.cfg.simulation:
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
        if self.fleet is not None:
            self.fleet.start()
            threading.Thread(target=self._fleet_loop, name="fleet-sync", daemon=True).start()
        for p in self.pipelines:
            p.start()
        self.weather.start()
        threading.Thread(target=self._weather_loop, name="weather-gate", daemon=True).start()
        drone = f"fleet ({len(self.fleet.vehicles)})" if self.fleet is not None else self.cfg.drone.type
        self.store.add("system", "تم تشغيل النظام", cameras=[p.cfg.name for p in self.pipelines], drone=drone)
        log.info("AgriShield running with %d camera(s), drone: %s", len(self.pipelines), drone)
        for p in self.pipelines:
            log.info("  camera %-20s %-9s %s", p.cfg.name, p.reader.backend, p.reader.status()["source"])
        root = Path(self.cfg.storage.data_dir).resolve()
        logs = Path(self.cfg.logging.folder).resolve() if self.cfg.logging.folder else root / "logs"
        log.info("  data: alerts %s | snapshots %s | logs %s", root / "events.jsonl", root / "snapshots",
                 logs if self.cfg.logging.structured else "off")

    def stop(self) -> None:
        self._stop.set()
        self.weather.stop()
        if self.fleet is not None:
            self.fleet.stop()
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

    def carrier_telemetry(self, cam: CameraConfig):
        """Telemetry of the drone a drone-mounted camera rides on."""
        if self.fleet is not None:
            return self.fleet.telemetry(cam.drone) if cam.drone else None
        return None if self.vehicle is None else self.vehicle.telemetry()

    @property
    def can_fly(self) -> bool:
        return self.missions is not None or self.fleet is not None

    # ── Detection callbacks ───────────────────────────────────────────────────

    def on_detections(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        """Virtual wall, drone-camera verification, and fresh positions of the
        object under investigation for the drone."""
        now = time.time()
        if cam.cfg.mount == "drone":
            self._check_verifications(cam, dets)
            self._pursuit_from_drone(cam, dets)
        elif self.wall.active:
            for d in dets:
                tr = cam.analyzer.tracks.get(d.track_id) if d.track_id is not None else None
                if tr is None or not tr.confirmed:
                    continue
                loc = cam.locate(d)
                if loc is None or loc[2] <= 0:
                    continue
                for ev in self.wall.update((cam.cfg.name, d.track_id), d.label, loc[0], loc[1], now):
                    self._on_wall(cam, d, ev)
        if self.fleet is not None and cam.cfg.mount != "drone":
            self._update_herd(cam, dets)
        self._feed_brain(cam, dets)
        with self._lock:
            key = self._mission_track
        if key is None or key[0] != cam.cfg.name or self.missions is None:
            return
        for d in dets:
            if d.track_id == key[1]:
                loc = cam.locate(d)
                if loc:
                    self.missions.update_target(loc[0], loc[1], d.confidence, cam.cfg.name)
                return

    def _feed_brain(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        """During a pursuit, every located hog, livestock, dog and person goes
        to the tactical brain (multi-target ranking, protection buffers)."""
        cur = self.missions.current if self.missions else None
        if cur is None or cur.mode != "pursue":
            return
        from .autonomy.behavior_texas import Sighting, kind_of

        out = []
        for d in dets:
            if getattr(d, "rejected", None) or kind_of(d.label) == "other":
                continue
            loc = cam.locate(d)
            if loc is None:
                continue
            out.append(Sighting(d.label, loc[0], loc[1], 0.0, d.confidence, cam.cfg.name,
                                size_m=getattr(d, "height_m", None), thermal=cam.cfg.kind == "thermal" or None))
        if out:
            self.missions.observe_scene(out)

    def refresh_sensors(self) -> dict:
        """Camera / thermal health into the resilience monitor (frame drops, stale feeds)."""
        cams = {}
        for p in self.pipelines:
            try:
                st = p.reader.status()
            except Exception:
                st = {}
            cams[p.cfg.name] = {"kind": p.cfg.kind, "connected": st.get("connected", False),
                                "frame_age_s": st.get("frame_age_s"), "fps": st.get("fps")}
        self.resilience.update_sensors(cams)
        return self.resilience.sensors

    def _pursuit_from_drone(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        """While pursuing, the drone's own camera keeps the herd position fresh."""
        cur = self.missions.current if self.missions else None
        if cur is None or cur.mode != "pursue":
            return
        best = None
        for d in dets:
            wc = self.watch.get(d.label)
            if wc is None or wc.response != "herd" or d.confidence < self.cfg.threat.verify_min_conf:
                continue
            if best is None or d.confidence > best.confidence:
                best = d
        if best is not None:
            loc = cam.locate(best)
            if loc is not None:
                self.missions.update_target(loc[0], loc[1], best.confidence, cam.cfg.name)

    def _update_herd(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        """Fresh hog positions keep the fleet's herding formation on the herd."""
        if self.fleet.herd_position() is None:
            return
        for d in dets:
            wc = self.watch.get(d.label)
            if wc is None or wc.response != "herd":
                continue
            tr = cam.analyzer.tracks.get(d.track_id) if d.track_id is not None else None
            if tr is None or not tr.confirmed:
                continue
            loc = cam.locate(d)
            if loc is not None and self.fleet.near_herd(loc[0], loc[1]):
                self.fleet.update_herd(loc[0], loc[1])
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
                    confidence=round(ev.confidence, 3), approaching=ev.approaching,
                    scene=cam.scene.kind if cam.scene else None)
        if cam.cfg.confirm_only:
            return   # a thermal camera that only answers optical cameras' questions
        if cam.cfg.mount == "drone" and ev.kind == "dispatch" and self._autonomous_hog(ev.label):
            cur = self.missions.current if self.missions else None
            if cur is not None and cur.state == "patrol":
                # The patrolling drone saw it itself: go straight to intercept.
                loc = cam.locate(ev.detection)
                if loc is not None:
                    self._engage(cam, ev, loc, image, dict(camera=cam.cfg.name, label=ev.label, name=ev.display,
                                                           track_id=ev.track_id), "")
                return
        if cam.cfg.mount == "drone" and ev.kind in ("dispatch", "verify") and not cam.cfg.confirm_with:
            return   # the drone camera is already there: its sightings confirm (see _check_verifications)
        if ev.kind == "verify" and cam.cfg.confirm_with:
            partner = self.pipeline(cam.cfg.confirm_with)
            if partner is not None:
                threading.Thread(target=self._thermal_check, args=(cam, partner, ev, image),
                                 name=f"thermal-check-{cam.cfg.name}", daemon=True).start()
                return
        if ev.kind == "sighting":
            raw = cam.reader.latest()   # un-annotated frame for training
            if raw is not None:
                self.dataset.save(raw.image, cam.last_detections, tag="sighting",
                                  scene=cam.scene.kind if cam.scene else "day", camera=cam.cfg.name)
        loc = cam.locate(ev.detection)
        if loc:
            base.update(target_lat=round(loc[0], 7), target_lon=round(loc[1], 7), distance_m=round(loc[2], 1))
        dist_txt = f" على بعد ~{loc[2]:.0f} م" if loc and loc[2] > 0 else ""
        interval = self.cfg.threat.alert_interval_s

        if ev.kind == "verify":
            if loc is None:
                return
            if not self._verify(cam, ev.label, ev.display, loc, ev.reason, image):
                self._retry_later(cam, ev.track_id, "verify")
            return
        wc = self.watch.get(ev.label)
        if ev.kind == "dispatch" and wc is not None and wc.response == "intruder":
            self._intruder_alert(cam, ev.display, loc, image, base)
        if ev.kind in ("sighting", "approaching"):
            if self._throttled((cam.cfg.name, ev.kind, ev.label), interval):
                return
            count = sum(1 for t in cam.analyzer.active_tracks() if t.label == ev.label)
            what = f"{count} × {ev.display}" if count > 1 else ev.display
            if ev.kind == "sighting":
                msg = f"رصد {what} (ثقة {ev.confidence:.0%}){dist_txt} - {cam.cfg.name}"
                if cam.scene is not None and cam.scene.degraded:
                    msg += f" [{SCENE_AR.get(cam.scene.kind, cam.scene.kind)}]"
            else:
                msg = f"⚠️ {what} يقترب{dist_txt} - {cam.cfg.name}"
            self.notifier.send(self.store.add(ev.kind, msg, image=image, count=count, **base))
            return

        # ev.kind == "dispatch"
        if self.fleet is not None:
            self._fleet_dispatch(cam, ev, wc, loc, image, base, dist_txt)
            return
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
        if self._autonomous_hog(ev.label):
            self._engage(cam, ev, loc, image, base, dist_txt)
            return
        target = MissionTarget(loc[0], loc[1], f"{ev.display} #{ev.track_id}", cam.cfg.name,
                               confidence=ev.confidence)
        verdict = self._weather_verdict()
        if not verdict.can_launch:
            if not self._throttled(("weather", cam.cfg.name), 900):
                msg = f"⛈️ الدرون لم يُرسل بسبب الطقس ({'; '.join(verdict.reasons)}). الكاميرات تواصل المراقبة - {ev.display}"
                self.notifier.send(self.store.add("dispatch_refused", msg, image=image, reason="weather", **base))
            return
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

    # ── Autonomous engagement (single drone) ──────────────────────────────────

    def _autonomous_hog(self, label: str) -> bool:
        wc = self.watch.get(label)
        return (self.cfg.autonomy.enabled and self.missions is not None and wc is not None
                and wc.response == "herd")

    def _engage(self, cam: CameraPipeline, ev: ThreatEvent, loc, image, base: dict, dist_txt: str) -> None:
        """A confirmed hog: launch (or re-task) the drone into the pursuit loop
        straight away. Nobody has to press anything; the owner is told, and the
        knowledge-base advice follows on a worker thread so it never delays the
        flight."""
        thermal = ev.reason == "thermal confirmed"
        gate = max(self.cfg.autonomy.engage_min_conf, self.cfg.safety.min_dispatch_conf)
        jsonlog.log_event("decision", "engage_gate", camera=cam.cfg.name, track=ev.track_id, label=ev.label,
                          confidence=round(ev.confidence, 3), thermal_confirmed=thermal, gate=gate,
                          passed=thermal or ev.confidence >= gate)
        if not thermal and ev.confidence < gate:
            return   # not sure enough to fly on our own: the verify / thermal path handles it
        if not thermal and cam.scene is not None and cam.scene.kind != "day" and cam.cfg.confirm_with:
            # Night / fog and the thermal camera that should double-check is dropping
            # frames: an optical-only hog needs a much higher confidence to launch.
            self.refresh_sensors()
            partner = self.resilience.sensors.get(cam.cfg.confirm_with)
            stale_gate = max(gate, 0.75)
            if partner is not None and partner["stale"] and ev.confidence < stale_gate:
                jsonlog.log_event("decision", "engage_gate", camera=cam.cfg.name, track=ev.track_id,
                                  reason="thermal_stale", confidence=round(ev.confidence, 3), gate=stale_gate)
                if self.missions is not None:
                    self.missions.explain.add("safety", f"not launching on {ev.display}: thermal camera "
                                              f"'{cam.cfg.confirm_with}' is not delivering frames and optical "
                                              f"confidence {ev.confidence:.2f} < {stale_gate:.2f} at night",
                                              ev.confidence, dedupe_s=120.0)
                return
        verdict = self._weather_verdict()
        if not verdict.can_launch:
            if not self._throttled(("weather", cam.cfg.name), 900):
                msg = f"⛈️ الدرون لم يُرسل بسبب الطقس ({'; '.join(verdict.reasons)}). الكاميرات تواصل المراقبة - {ev.display}"
                self.notifier.send(self.store.add("dispatch_refused", msg, image=image, reason="weather", **base))
            return
        target = MissionTarget(loc[0], loc[1], f"{ev.display} #{ev.track_id}", cam.cfg.name,
                               confidence=ev.confidence, mode="pursue",
                               confirmed_by="thermal" if thermal else ("drone" if cam.cfg.mount == "drone" else "optical"))
        ok, reason, mission = self.missions.request(target)
        if not ok:
            tr = cam.analyzer.tracks.get(ev.track_id)
            if tr is not None:
                tr.dispatch_requested = False
            if not (self.missions.busy or self.missions.cooldown_remaining() > 0) \
                    and not self._throttled(("refused", re.sub(r"\d+", "#", reason)), 300):
                self.notifier.send(self.store.add("dispatch_refused", f"لم يُرسل الدرون: {reason}", image=image,
                                                  reason=reason, **base))
            return
        with self._lock:
            self._mission_track = (cam.cfg.name, ev.track_id) if cam.cfg.mount != "drone" else None
        group = sum(1 for t in cam.analyzer.active_tracks() if t.label == ev.label) or 1
        how = {"thermal": "تأكيد حراري", "drone": "كاميرا الدرون"}.get(target.confirmed_by, "تأكيد بصري")
        msg = (f"🚁 مطاردة ذاتية: الدرون انطلق نحو {ev.display}{dist_txt} ({how}، ثقة {ev.confidence:.0%}) - "
               f"{cam.cfg.name}. الريموت يستطيع استلام التحكم في أي لحظة")
        self.notifier.send(self.store.add("dispatch", msg, image=image, mission_id=mission.id, autonomous=True,
                                          confirmed_by=target.confirmed_by, group=group, **base))
        if self.advisor is not None:
            threading.Thread(target=self._advise, args=(mission.id, ev, loc, group, thermal),
                             name="knowledge-advice", daemon=True).start()

    def _advise(self, mission_id: int, ev: ThreatEvent, loc, group: int, thermal: bool) -> None:
        """Knowledge-base context for the alert (runs off the flight loop)."""
        try:
            from .knowledge import Context

            temps = [o.get("temp_c") for o in self.weather.status().get("observations", []) if o.get("temp_c") is not None]
            week = time.time() - 7 * 86400
            # Earlier hog dispatches near here this week (this one excluded).
            visits = sum(1 for e in self.store.recent(500)
                         if e.get("kind") == "dispatch" and e.get("time", 0) >= week
                         and e.get("mission_id") != mission_id and e.get("target_lat") is not None
                         and haversine_m(e["target_lat"], e["target_lon"], loc[0], loc[1]) < 200)
            ctx = Context.now(label=ev.label, group_size=group, temp_c=max(temps) if temps else None,
                              thermal_confirmed=thermal, drought=self.cfg.knowledge.drought,
                              visits_7d=visits, confidence=ev.confidence)
            adv = self.advisor.advise(ctx)
            applied = self.missions.tune(**adv.tuning) if adv.tuning and self.missions else None
            self.last_advice = {"mission_id": mission_id, **adv.to_dict(), "applied": applied}
            jsonlog.log_event("decision", "rag_advice", mission=mission_id, context=dataclasses.asdict(ctx),
                              rules=adv.rules, priority=adv.priority, tuning=adv.tuning, applied=applied,
                              citations=[c["id"] for c in adv.citations],
                              passages=[f"{x['doc']}#{x['heading']}" for x in adv.passages])
            text = adv.message(self.cfg.knowledge.max_advice_lines)
            if text:
                self.notifier.send(self.store.add("knowledge", f"📖 {ev.display}:\n{text}", mission_id=mission_id,
                                                  priority=adv.priority, rules=adv.rules,
                                                  citations=adv.citations))
        except Exception:
            log.exception("knowledge advice failed (the drone is unaffected)")

    def start_patrol(self) -> tuple[bool, str]:
        if self.missions is None:
            return False, "الدرون غير مفعّل"
        pts = self.cfg.autonomy.patrol_points
        if not pts:
            return False, "لا توجد نقاط دورية (autonomy.patrol_points)"
        ok, reason, mission = self.missions.request(
            MissionTarget(pts[0][0], pts[0][1], "دورية", "patrol", mode="patrol"), manual=True)
        if ok:
            self.store.add("dispatch", "🛰️ بدأت الدورية الذاتية", mission_id=mission.id)
        return ok, reason

    # ── Optical -> thermal confirmation ───────────────────────────────────────

    def _thermal_check(self, cam: CameraPipeline, thermal: CameraPipeline, ev: ThreatEvent, image) -> None:
        """The optical camera is not sure: watch the thermal feed for a warm
        body at the same spot. Confirmed -> act as a confirmed sighting
        (alerts + drone). Thermal sees nothing there -> no alert, no flight.
        Thermal not working -> the normal verify path (send the drone to look)."""
        try:
            verdict, why = self.thermal_verdict(cam, thermal, ev.detection)
        except Exception:
            log.exception("thermal check failed")
            verdict, why = "unavailable", "thermal check error"
        base = dict(camera=cam.cfg.name, thermal=thermal.cfg.name, label=ev.label, name=ev.display,
                    track_id=ev.track_id, confidence=round(ev.confidence, 3), result=verdict, reason=why)
        jsonlog.log_event("vision", "source_switch", frm=cam.cfg.name, to=thermal.cfg.name, why=ev.reason,
                          optical_conf=round(ev.confidence, 3), track=ev.track_id, verdict=verdict, detail=why)
        tr = cam.analyzer.tracks.get(ev.track_id)
        if verdict == "confirmed":
            # One alert (+ snapshot, + Telegram) per camera and class per alert
            # interval: a sounder gives many track ids, each asking the thermal
            # camera. The confirmation itself still goes on to dispatch below.
            if not self._throttled(("thermal_confirmed", cam.cfg.name, ev.label), self.cfg.threat.alert_interval_s):
                self.notifier.send(self.store.add(
                    "thermal_confirmed", f"🌡️ الكاميرا الحرارية أكّدت {ev.display} ({why}) - {cam.cfg.name}",
                    image=image, **base))
            if tr is not None:
                tr.dispatch_requested = True
            raw = cam.reader.latest()
            if raw is not None:
                self.dataset.save(raw.image, [ev.detection], tag="thermal_confirmed",
                                  scene=cam.scene.kind if cam.scene else "day", camera=cam.cfg.name)
            conf = max(ev.confidence, self.cfg.safety.min_dispatch_conf)
            confirmed = dataclasses.replace(ev, kind="dispatch", confidence=conf, reason="thermal confirmed")
            wc = self.watch.get(ev.label)
            if wc is not None and wc.dispatch:
                self.on_threat(cam, confirmed, image)
            return
        if verdict == "rejected":
            if not self._throttled(("thermal_rejected", cam.cfg.name, ev.label), 120):
                self.store.add("thermal_rejected",
                               f"🌡️ الحرارية لم تجد جسماً دافئاً مكان {ev.display} ({why}): لا تنبيه ولا طيران"
                               f" - {cam.cfg.name}", image=image, **base)
            raw = cam.reader.latest()
            if raw is not None:   # the most useful training example: what fooled the optical model
                self.dataset.save(raw.image, [], tag="thermal_rejected",
                                  scene=cam.scene.kind if cam.scene else "day", camera=cam.cfg.name)
            if tr is not None:
                tr.retry_after = time.time() + self.cfg.threat.verify_retry_s
                tr.verify_requested = False    # look again later if it is still there
            return
        # Thermal unavailable: fall back to the drone.
        self.store.add("thermal_unavailable", f"🌡️ الكاميرا الحرارية غير متاحة ({why}): التحقق بالدرون - "
                       f"{cam.cfg.name}", **base)
        loc = cam.locate(ev.detection)
        if loc is not None and not self._verify(cam, ev.label, ev.display, loc, ev.reason or "low confidence", image):
            self._retry_later(cam, ev.track_id, "verify")

    def thermal_verdict(self, cam: CameraPipeline, thermal: CameraPipeline, det: Detection,
                        window_s: float | None = None) -> tuple[str, str]:
        """'confirmed' | 'rejected' | 'unavailable', with a short reason."""
        window = self.cfg.threat.thermal_confirm_s if window_s is None else window_s
        start = time.time()
        thermal.wake(window + 2.0)
        if not thermal.reader.status().get("connected"):
            return "unavailable", "thermal camera not connected"
        cx = (det.x1 + det.x2) / 2 + cam.cfg.confirm_offset_x
        tol = cam.cfg.confirm_tolerance + (det.x2 - det.x1) / 2
        analysed = 0
        while time.time() - start < window and not self._stop.is_set():
            time.sleep(0.1)
        for ts, dets in list(thermal.history):
            if ts < start - 0.5:
                continue
            analysed += 1
            for t in dets:
                tcx = (t.x1 + t.x2) / 2
                if abs(tcx - cx) > tol:
                    continue
                kind = (t.species or t.label or "").lower()
                if kind == "livestock" or (t.rejected and "too tall" in t.rejected):
                    return "rejected", "warm body there is livestock-sized"
                return "confirmed", f"warm body at the same spot ({t.label} {t.confidence:.0%})"
        if analysed == 0:
            return "unavailable", "no thermal frames analysed"
        return "rejected", f"no warm body at that spot in {analysed} thermal frames"

    def _fleet_dispatch(self, cam: CameraPipeline, ev: ThreatEvent, wc, loc, image, base: dict,
                        dist_txt: str) -> None:
        """Fleet mode: a confirmed hog is herded by the fleet; any other
        dispatch class (person, vehicle) gets a drone sent to look."""
        interval = self.cfg.threat.alert_interval_s
        if loc is None:
            if not self._throttled((cam.cfg.name, "no_location"), 3600):
                msg = f"لا يمكن إرسال الدرون: الكاميرا {cam.cfg.name} بدون إحداثيات (lat/lon)"
                self.notifier.send(self.store.add("dispatch_refused", msg, image=image, **base))
            return
        tr = cam.analyzer.tracks.get(ev.track_id)
        if wc is None or wc.response != "herd":
            if not self._verify(cam, ev.label, ev.display, loc, "dispatch class seen by camera", image):
                self._retry_later(cam, ev.track_id, "dispatch")
            return
        verdict = self._weather_verdict()
        if not verdict.can_launch:
            if tr is not None:
                tr.dispatch_requested = False
            if not self._throttled(("weather", cam.cfg.name), 900):
                msg = f"⛈️ الدرونات لم تُرسل بسبب الطقس ({'; '.join(verdict.reasons)}). الكاميرات تواصل المراقبة - {ev.display}"
                self.notifier.send(self.store.add("dispatch_refused", msg, image=image, reason="weather", **base))
            return
        ok, why = self.fleet.herd(loc[0], loc[1])
        if ok and why == "herding":
            msg = f"🚁🚁 بدأ تهجير {ev.display}{dist_txt} بالدرونات - {cam.cfg.name}"
            self.notifier.send(self.store.add("dispatch", msg, image=image, fleet=True, **base))
            return
        if ok:
            return   # herding already running: position updated
        if tr is not None:
            tr.dispatch_requested = False    # ask again on a later frame
        if not self._throttled(("refused", why), max(300, interval)):
            self.notifier.send(self.store.add("dispatch_refused", f"لم يبدأ التهجير: {why}", image=image,
                                              reason=why, **base))

    def _on_fleet_event(self, e: dict) -> None:
        from .fleet.runtime import KIND_AR, NOTIFY_KINDS

        kind = e.get("kind", "")
        who = f"{e['drone']}: " if e.get("drone") else ""
        msg = f"🛸 {who}{KIND_AR.get(kind, kind)} - {e.get('msg', '')}"
        ev = self.store.add("fleet", msg, fleet_kind=kind, drone=e.get("drone"))
        if kind in NOTIFY_KINDS:
            self.notifier.send(ev)

    def _fleet_loop(self) -> None:
        """Close camera verifications once the fleet drone has looked."""
        while not self._stop.wait(1.0):
            try:
                self._sync_fleet_verifications()
            except Exception:
                log.exception("fleet verification sync failed")

    def _sync_fleet_verifications(self) -> None:
        with self._lock:
            pending = [v for v in self.verifications if v.state == "pending" and v.fleet_vid is not None]
        for v in pending:
            st = self.fleet.verify_state(v.fleet_vid)
            if st in (None, "flying", "on_station", "confirmed"):
                continue
            if st == "looked" and any(p.cfg.drone for p in self._drone_cameras()):
                v.state = "not_confirmed"
                msg = f"❎ الدرون لم يجد {v.display} عند الموقع: إنذار كاذب على الأغلب - {v.camera}"
                self.fleet.finish_verify(v.fleet_vid, "not_found")
                if v.image is not None:
                    self.dataset.save(v.image, [], tag="false_alarm", scene="unknown", camera=v.camera)
            elif st == "looked":
                v.state = "unverified"
                msg = (f"الدرون وصل إلى موقع {v.display} ونظر. لا توجد كاميرا درون مربوطة بالنظام"
                       f" (cameras[].mount: drone)، راجع فيديو الدرون - {v.camera}")
            else:
                v.state = "failed"
                msg = f"لم يكتمل التحقق من {v.display}: {st}"
            self.notifier.send(self.store.add("verify_result", msg, verification=v.id, result=v.state))

    def _on_mission(self, m: Mission) -> None:
        if m.state in ("completed", "cancelled", "failed"):
            with self._lock:
                self._mission_track = None
            self._close_verification(m)
        text = MISSION_STATE_AR.get(m.state, m.state)
        msg = f"مهمة #{m.id}: {text}" + (f" ({m.reason})" if m.reason else "")
        ev = self.store.add("mission", msg, mission_id=m.id, state=m.state, reason=m.reason)
        if m.state in ("on_station", "completed", "cancelled", "failed"):
            self.notifier.send(ev)

    def _on_failsafe(self, e: FailsafeEvent) -> None:
        ev = self.store.add("failsafe", f"⚠️ {e.reason}", failsafe=e.kind, action=e.action)
        if e.kind != "link_restored":
            self.notifier.send(ev)

    # ── Virtual wall, verification, intruders, weather ────────────────────────

    def _on_wall(self, cam: CameraPipeline, d: Detection, ev: WallEvent) -> None:
        wc = self.watch.get(ev.label)
        display = wc.display if wc else ev.label
        tr = cam.analyzer.tracks.get(d.track_id)
        image = cam.reader.latest().image if cam.reader.latest() else None
        base = dict(camera=cam.cfg.name, label=ev.label, name=display, track_id=d.track_id,
                    target_lat=round(ev.lat, 7), target_lon=round(ev.lon, 7), edge_m=round(ev.edge_m, 1))
        if ev.kind == "at_wall":
            if wc is not None and (wc.dispatch or wc.verify) and not self._throttled(("at_wall", ev.label), 300):
                self.store.add("at_wall", f"{display} عند الجدار الافتراضي - {cam.cfg.name}", **base)
            return
        # breach
        msg = f"🚧 {display} عبر الجدار الافتراضي ودخل المزرعة ({ev.edge_m:.0f} م للداخل) - {cam.cfg.name}"
        self.notifier.send(self.store.add("breach", msg, image=image, **base))
        if wc is None or wc.exclude:
            return
        if wc.response == "intruder":
            self._intruder_alert(cam, display, (ev.lat, ev.lon, 0.0), image, base)
        # Anything uncertain that got in, or a dispatch class not yet sent for: a drone goes to look.
        uncertain = wc.verify or (tr is not None and not tr.dispatch_requested)
        if uncertain and (tr is None or not tr.verify_requested):
            if tr is not None:
                tr.verify_requested = True
            self._verify(cam, ev.label, display, (ev.lat, ev.lon, 0.0), "crossed the virtual wall", image)

    def _retry_later(self, cam: CameraPipeline, track_id, what: str) -> None:
        """No drone could go: let the same object ask again in a while."""
        tr = cam.analyzer.tracks.get(track_id)
        if tr is None:
            return
        if what == "verify":
            tr.verify_requested = False
        else:
            tr.dispatch_requested = False
        tr.retry_after = time.time() + self.cfg.threat.verify_retry_s

    def _intruder_alert(self, cam: CameraPipeline, display: str, loc, image, base: dict) -> None:
        if self._throttled(("intruder", cam.cfg.name), 300):
            return
        where = f" عند {loc[0]:.5f}, {loc[1]:.5f}" if loc else ""
        phone = self.cfg.notify.police_phone
        msg = (f"🚨 دخيل محتمل: {display}{where} - {cam.cfg.name}. الصورة محفوظة كدليل."
               f" للاتصال بالشرطة: {phone} (النظام لا يتصل بالشرطة تلقائياً)")
        self.notifier.send(self.store.add("intruder", msg, image=image, police_phone=phone, **base))

    def _verify(self, cam: CameraPipeline, label: str, display: str, loc, reason: str, image) -> bool:
        """Camera -> drone handoff: send the drone to look at something the camera could not confirm."""
        base = dict(camera=cam.cfg.name, label=label, name=display, target_lat=round(loc[0], 7),
                    target_lon=round(loc[1], 7), reason=reason)
        if self.fleet is not None:
            return self._fleet_verify(cam, label, display, loc, reason, image, base)
        if self.missions is None:
            if not self._throttled(("verify_nodrone", cam.cfg.name), 600):
                self.notifier.send(self.store.add(
                    "verify_refused", f"❓ {display} غير مؤكد ({reason}) - لا يوجد درون للتحقق - {cam.cfg.name}",
                    image=image, **base))
            return False
        verdict = self._weather_verdict()
        if not verdict.can_launch:
            if not self._throttled(("verify_weather", cam.cfg.name), 900):
                self.notifier.send(self.store.add(
                    "verify_refused", f"❓ {display} غير مؤكد ({reason}) - الدرون لا يطير بسبب الطقس:"
                    f" {'; '.join(verdict.reasons)} - {cam.cfg.name}", image=image, **base))
            return False
        v = Verification(next(self._verify_ids), cam.cfg.name, label, display, loc[0], loc[1], reason,
                         image=None if image is None else image.copy())
        ok, why, mission = self.missions.request(
            MissionTarget(loc[0], loc[1], f"تحقق: {display}", cam.cfg.name, event_id=f"verify:{v.id}"))
        if not ok:
            v.state = "failed"
            if not self._throttled(("verify_refused", re.sub(r"\d+", "#", why)), 300):
                self.store.add("verify_refused", f"لم يُرسل الدرون للتحقق من {display}: {why}", **base)
            return False
        v.mission_id = mission.id
        with self._lock:
            self.verifications.append(v)
            self.verifications = self.verifications[-50:]
        msg = f"📷➜🚁 الكاميرا رأت {display} ولم تتأكد ({reason}): أُرسل الدرون للتحقق - {cam.cfg.name}"
        self.notifier.send(self.store.add("verify", msg, image=image, verification=v.id, mission_id=mission.id, **base))
        return True

    def _fleet_verify(self, cam: CameraPipeline, label: str, display: str, loc, reason: str, image,
                      base: dict) -> bool:
        verdict = self._weather_verdict()
        if not verdict.can_launch:
            if not self._throttled(("verify_weather", cam.cfg.name), 900):
                self.notifier.send(self.store.add(
                    "verify_refused", f"❓ {display} غير مؤكد ({reason}) - الدرونات لا تطير بسبب الطقس:"
                    f" {'; '.join(verdict.reasons)} - {cam.cfg.name}", image=image, **base))
            return False
        ok, why, vid = self.fleet.verify(loc[0], loc[1], label)
        if not ok:
            if not self._throttled(("verify_refused", why), 300):
                self.store.add("verify_refused", f"لم يُرسل درون للتحقق من {display}: {why}", **base)
            return False
        with self._lock:
            if any(x.fleet_vid == vid and x.state == "pending" for x in self.verifications):
                return True   # a drone is already on its way to this spot
            v = Verification(next(self._verify_ids), cam.cfg.name, label, display, loc[0], loc[1], reason,
                             fleet_vid=vid, image=None if image is None else image.copy())
            self.verifications.append(v)
            self.verifications = self.verifications[-50:]
        msg = f"📷➜🚁 الكاميرا رأت {display} ولم تتأكد ({reason}): {why} - {cam.cfg.name}"
        self.notifier.send(self.store.add("verify", msg, image=image, verification=v.id, fleet_verify=vid, **base))
        return True

    def _drone_cameras(self) -> list[CameraPipeline]:
        return [p for p in self.pipelines if p.cfg.mount == "drone"]

    def _check_verifications(self, cam: CameraPipeline, dets: list[Detection]) -> None:
        with self._lock:
            pending = [v for v in self.verifications if v.state == "pending"]
        if not pending:
            return
        for d in dets:
            wc = self.watch.get(d.label)
            if wc is None or wc.exclude or not (wc.dispatch or wc.response):
                continue
            if wc.dispatch and d.confidence < self.cfg.safety.min_dispatch_conf:
                continue
            if not wc.dispatch and d.label == "animal":
                continue   # the drone also cannot name it: keep looking
            loc = cam.locate(d)
            if loc is None:
                continue
            for v in pending:
                if haversine_m(v.lat, v.lon, loc[0], loc[1]) <= VERIFY_RADIUS_M:
                    self._confirm(v, cam, d, loc)
                    return

    def _confirm(self, v: Verification, cam: CameraPipeline, d: Detection, loc) -> None:
        wc = self.watch.get(d.label)
        display = wc.display if wc else d.label
        v.state, v.result_label = "confirmed", d.label
        latest = cam.reader.latest()
        image = latest.image if latest else None
        response = wc.response if wc else ""
        msg = f"✅ الدرون أكّد: {display} ({d.confidence:.0%}) - الإجراء: {RESPONSE_AR.get(response, 'تنبيه')}"
        self.notifier.send(self.store.add("verify_result", msg, image=image, verification=v.id, result="confirmed",
                                          label=d.label, target_lat=round(loc[0], 7), target_lon=round(loc[1], 7)))
        if image is not None:
            self.dataset.save(image, [d], tag="drone_confirmed", scene=d.scene or "day", camera=cam.cfg.name)
        if response == "intruder":
            self._intruder_alert(cam, display, loc, image, dict(camera=cam.cfg.name, label=d.label, name=display))
        if self.missions is not None:
            self.missions.update_target(loc[0], loc[1])   # keep watching / pushing from overhead
        if self.fleet is not None and v.fleet_vid is not None:
            # A confirmed hog goes straight to herding (the fleet decides who flies).
            self.fleet.finish_verify(v.fleet_vid, "confirmed", d.label)

    def _close_verification(self, m: Mission) -> None:
        eid = m.target.event_id or ""
        if not eid.startswith("verify:"):
            return
        vid = int(eid.split(":", 1)[1])
        with self._lock:
            v = next((x for x in self.verifications if x.id == vid), None)
        if v is None or v.state != "pending":
            return
        if m.state == "completed" and self._drone_cameras():
            v.state = "not_confirmed"
            msg = f"❎ الدرون لم يجد {v.display} عند الموقع: إنذار كاذب على الأغلب - {v.camera}"
            if v.image is not None:
                # A false alarm is the most useful training example there is.
                self.dataset.save(v.image, [], tag="false_alarm", scene="unknown", camera=v.camera)
        elif m.state == "completed":
            v.state = "unverified"
            msg = (f"الدرون وصل إلى موقع {v.display} وعاد. لا توجد كاميرا درون مربوطة بالنظام"
                   f" (cameras[].mount: drone)، راجع فيديو الدرون - {v.camera}")
        else:
            v.state = "failed"
            msg = f"لم يكتمل التحقق من {v.display}: {m.reason}"
        self.notifier.send(self.store.add("verify_result", msg, verification=v.id, result=v.state))

    def _weather_verdict(self):
        if self.vehicle is not None:
            self.weather.report_telemetry("drone", self.vehicle.telemetry())
        return self.weather.evaluate()

    def _weather_loop(self) -> None:
        last = None
        while not self._stop.wait(5.0):
            try:
                v = self._weather_verdict()
            except Exception:
                log.exception("weather gate failed")
                continue
            if v.state != last and last is not None:
                kind = "weather"
                msg = {"ok": "☀️ الطقس مناسب للطيران من جديد", "caution": "الطقس: حذر - " + "; ".join(v.reasons)}.get(
                    v.state, "⛈️ منع الطيران بسبب الطقس: " + "; ".join(v.reasons))
                self.notifier.send(self.store.add(kind, msg, state=v.state, reasons=v.reasons))
            last = v.state
            if v.must_recall and self.missions is not None and self.missions.busy:
                if self.missions.recall():
                    self.notifier.send(self.store.add("failsafe", "⛈️ إرجاع الدرون فوراً بسبب الطقس: "
                                                      + "; ".join(v.reasons), failsafe="weather", action="rtl"))

    # ── Manual control (dashboard) ────────────────────────────────────────────

    def manual_dispatch(self, camera: str) -> tuple[bool, str]:
        if not self.can_fly:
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
        if loc is None:
            return False, "تعذّر تحديد موقع الهدف على الأرض من هذه الكاميرا"
        label = f"{tracks[0].label} #{tracks[0].track_id}" if tracks else f"منطقة رؤية {camera}"
        if self.fleet is not None:
            ok, why, vid = self.fleet.verify(loc[0], loc[1], tracks[0].label if tracks else "")
            if ok:
                self.store.add("dispatch", f"🚁 إرسال يدوي لدرون من الأسطول - {camera}: {why}", camera=camera,
                               fleet_verify=vid, target_lat=loc[0], target_lon=loc[1])
            return ok, why
        ok, reason, mission = self.missions.request(MissionTarget(loc[0], loc[1], label, camera), manual=True)
        if ok:
            with self._lock:
                self._mission_track = (camera, tracks[0].track_id) if tracks else None
            self.store.add("dispatch", f"🚁 إرسال يدوي للدرون - {camera}", camera=camera, mission_id=mission.id,
                           target_lat=loc[0], target_lon=loc[1])
        return ok, reason

    def recall(self) -> bool:
        if self.fleet is not None:
            return self.fleet.recall_all("operator recall from the dashboard")
        return bool(self.missions and self.missions.recall())

    def behaviour_state(self) -> str:
        cur = self.missions.current if self.missions else None
        t = self.vehicle.telemetry() if self.vehicle is not None else None
        fs = bool(cur and cur.state == "returning" and self.failsafe and self.failsafe.events
                  and self.failsafe.events[0].action != "none")
        return of_mission(cur.state if cur else None, rc_override=bool(t and t.rc_override and t.armed),
                          failsafe_active=fs).name

    # Event kinds that are not detections / alerts (shown elsewhere on the dashboard).
    NOT_ALERTS = ("system", "knowledge", "mission", "fleet", "failsafe")

    def perception(self, alerts: int = 12, max_dets: int = 8) -> dict:
        """What the cameras see right now and the latest alerts, for AI Command.

        Per camera: link state (backend, fps, frozen / stale, reconnects) and the
        live detections with confidence; ignored boxes (livestock, wrong size)
        are listed separately so it is clear why they do not count."""
        stale_s = self.cfg.safety.camera_stale_s
        cams = []
        for p in self.pipelines:
            r = p.reader
            age = r.frame_age_s()
            stale = age is None or age > stale_s
            watch = self.watch
            # An old picture (stale) or a thermal camera on standby (last woken
            # minutes ago) has nothing to say about "now".
            live = not stale and not p.standby
            dets = sorted(p.last_detections if live else [], key=lambda d: -d.confidence)
            cams.append({
                "name": p.cfg.name,
                "kind": p.cfg.kind,
                "mount": p.cfg.mount,
                "backend": r.backend,
                "source": r.status()["source"],
                "connected": r.connected,
                "fps": round(r.fps, 1),
                "analysis_fps": round(p.analysis_fps, 1),
                "frame_age_s": None if age is None else round(age, 1),
                "stale": stale,
                "frozen_s": round(r.frozen_s, 1),
                "reconnects": r.reconnects,
                "freezes": r.freezes,
                "error": r.last_error or p.error,
                "standby": p.standby,
                "scene": p.scene.kind if p.scene else None,
                "frames_analysed": p.frames_analysed,
                "detections": [
                    {"label": d.label, "name": watch[d.label].display if d.label in watch else d.label,
                     "confidence": round(d.confidence, 3), "track_id": d.track_id,
                     "dispatch": bool(watch[d.label].dispatch) if d.label in watch else False}
                    for d in dets[:max_dets]
                ],
                "detections_total": len(dets),
                "ignored": [{"label": d.label, "confidence": round(d.confidence, 3), "reason": d.rejected}
                            for d in (p.last_rejected if live else [])][:max_dets],
            })
        recent = [e for e in self.store.recent(200) if e.get("kind") not in self.NOT_ALERTS][:alerts]
        return {
            "cameras": cams,
            "alerts": [
                {k: e.get(k) for k in ("id", "time", "kind", "message", "camera", "label", "name", "confidence",
                                       "snapshot", "mission_id", "reason")}
                for e in recent
            ],
        }

    @property
    def controller(self) -> str:
        """Who flies the drone(s): "standalone" (MissionRunner + FailsafeMonitor +
        brain, v1), "fleet" (FleetCoordinator) or "off" (detection only)."""
        if self.fleet is not None:
            return "fleet"
        return "standalone" if self.vehicle is not None else "off"

    @property
    def data_origin(self) -> str:
        """Where flight data comes from: "simulation" (built-in simulator),
        "sitl" (MAVLink in simulation mode), "real" (MAVLink drone) or "none"."""
        kinds = [self.vehicle.kind] if self.vehicle is not None else []
        if self.fleet is not None:
            kinds = [getattr(v, "kind", "sim") for v in self.fleet.vehicles.values()]
        if not kinds:
            return "none"
        if all(k in ("sim", "stepped-sim") for k in kinds):
            return "simulation"
        return "sitl" if self.cfg.simulation else "real"

    def status(self) -> dict:
        drone = None
        if self.vehicle is not None:
            drone = {"type": self.vehicle.kind, **self.vehicle.telemetry().to_dict()}
        return {
            "controller": self.controller,
            "data_origin": self.data_origin,
            "simulation": self.cfg.simulation,
            "uptime_s": round(time.time() - self.started_at),
            "cameras": [p.status() for p in self.pipelines],
            "drone": drone,
            "missions": self.missions.status() if self.missions else None,
            "state": self.behaviour_state(),
            "failsafe": self.failsafe.status() if self.failsafe else None,
            "knowledge": {"enabled": self.advisor is not None,
                          **(self.advisor.kb.stats() if self.advisor else {}), "last_advice": self.last_advice},
            "logs": jsonlog.stats(),
            "notify": self.notifier.enabled,
            "wall": self.wall.status(),
            "weather": self.weather.status(),
            "verifications": [v.to_dict() for v in self.verifications[-10:]],
            "fleet": self.fleet.status() if self.fleet is not None else None,
        }
