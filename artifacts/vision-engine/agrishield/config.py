"""Configuration loading for AgriShield.

Everything the system needs lives in one YAML file (see config.example.yaml).
Each section maps to a dataclass below; missing keys fall back to the defaults
here, unknown keys are rejected so typos are caught at startup.
"""

from __future__ import annotations

import dataclasses
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import yaml

from . import camera_sources


class ConfigError(ValueError):
    pass


@dataclass
class TapoConfig:
    """Shortcut for TP-Link Tapo cameras (C500, C510W, C520WS, C200, ...).

    In the Tapo app: Camera settings -> Advanced settings -> Camera account,
    create a username/password. That account (not your TP-Link cloud login)
    is what goes here.
    """

    ip: str
    username: str
    password: str
    # stream1 = full resolution, stream2 = 640x360 (lighter on CPU / Raspberry Pi)
    stream: str = "stream1"
    port: int = 554

    def rtsp_url(self) -> str:
        user = quote(self.username, safe="")
        pwd = quote(self.password, safe="")
        return f"rtsp://{user}:{pwd}@{self.ip}:{self.port}/{self.stream}"


@dataclass
class CameraConfig:
    name: str
    # How the camera is opened (camera_sources.py), brand-agnostic:
    #   auto (guess from source) | rtsp | http | usb | csi | gstreamer | file |
    #   onvif | tapo_test (bench test only). Usually "${CAMERA_BACKEND}" from .env.
    backend: str = "auto"
    # Depends on the backend: rtsp://... URL, http(s)://... MJPEG, a USB index
    # ("0", "/dev/video2"), a CSI camera ("" = first libcamera camera,
    # "nvargus:0" on Jetson), a GStreamer pipeline, a video / image path, or the
    # ONVIF camera's host:port. tapo_test: the camera IP (or empty: TAPO_IP).
    source: str = ""
    # Put into rtsp / http / onvif URLs that carry no user:password of their own.
    username: str = ""
    password: str = ""
    # rtsp / tapo_test: stream path for tapo_test (stream1 full, stream2 640x360).
    stream: str = ""
    # onvif: which media profile (0 = main stream, 1 = sub stream on most cameras).
    onvif_profile: int = 0
    # usb / csi: requested frame rate (0 = device default).
    fps: float = 0.0
    # Live sources: reconnect when the picture is bit-for-bit identical this
    # long (stuck encoder / decoder). 0 = off.
    freeze_timeout_s: float = 20.0
    # Old shortcut, same as backend: tapo_test with these values.
    tapo: TapoConfig | None = None
    enabled: bool = True

    # Where the camera is and where it looks. Used to turn a box in the image
    # into a GPS point for the drone. Without lat/lon the drone cannot be sent.
    lat: float | None = None
    lon: float | None = None
    height_m: float = 3.0          # mounting height above the ground
    heading_deg: float | None = None  # compass direction the image centre faces (0 = north)
    tilt_deg: float = 15.0         # how far the camera points below the horizon
    hfov_deg: float = 95.0         # horizontal field of view
    vfov_deg: float = 55.0         # vertical field of view
    max_range_m: float = 80.0      # cap on the distance estimate
    # Set false if the camera can move on its own (Tapo "Smart Tracking",
    # "Patrol", privacy mode, or someone panning it in the app). Ground
    # projection needs a fixed view, so a moving camera sends the drone to the
    # camera itself and the size check is skipped.
    fixed_orientation: bool = True
    # Safety review item 5: date (or note) of the last survey of this fixed
    # camera's lat/lon, height, heading and tilt. In production an
    # uncalibrated fixed camera is detection-only: it alerts but never gives
    # the drone or the brain a ground position.
    calibrated_at: str = ""
    # "rgb" (normal / IR-night security camera such as Tapo C500) or "thermal"
    # (a real thermal core: sees body heat, see thermal.py).
    kind: str = "rgb"
    # Model for this camera only (e.g. a thermal-trained .pt). Empty = detector.model,
    # or for a thermal camera the training-free heat-blob detector.
    model: str = ""
    # "fixed" (mast / pole) or "drone" (on the drone: position, height and heading
    # come from drone telemetry, tilt_deg is the gimbal pitch, 90 = straight down).
    mount: str = "fixed"
    # mount: drone with the fleet enabled: the fleet drone id this camera rides on.
    drone: str = ""
    # Simulation mode (SIMULATION_MODE=true): read this instead of the real
    # source: a test video / image file, or a webcam index such as "0" for the
    # laptop's own camera. Lets the optical and thermal feeds be faked.
    sim_source: str = ""
    # Optical -> thermal confirmation. On the optical camera: the name of a
    # thermal camera that looks at the same scene. When the optical detector is
    # not sure (low confidence, camouflage, brush, glare, night), the thermal
    # feed is checked for a warm body at the same spot before any alert or
    # MAVLink action. confirm_offset_x shifts the optical box centre into the
    # thermal image (fraction of the width) when the two cameras are not
    # perfectly aligned; confirm_tolerance is how far apart the centres may be.
    confirm_with: str = ""
    confirm_offset_x: float = 0.0
    confirm_tolerance: float = 0.15
    # On the thermal camera: only analysed when an optical camera asks
    # (saves CPU), and never raises alerts of its own.
    confirm_only: bool = False
    # USB / UVC devices only: ask for this capture size, e.g. [720, 480] for a
    # 5.8 GHz analog receiver. Empty = the device default.
    capture_size: list[int] = field(default_factory=list)

    @property
    def aim_known(self) -> bool:
        """True when a pixel can be projected to a GPS point on the ground
        (fixed cameras; drone cameras use live telemetry instead)."""
        return (self.mount == "fixed" and self.lat is not None and self.heading_deg is not None
                and self.fixed_orientation)

    def capture(self, simulation: bool = False) -> dict:
        """Keyword arguments for CameraReader: backend, source and credentials.

        In simulation the camera reads `sim_source` (a test video, image or
        webcam index) unless sim_source is "live": then the real camera is used
        with the simulated drone (bench test of a real stream)."""
        if simulation and self.sim_source.strip().lower() != "live":
            return {"backend": "auto", "source": self.resolved_source(True)}
        if self.tapo is not None:
            return {"backend": "tapo_test", "source": f"{self.tapo.ip}:{self.tapo.port}",
                    "username": self.tapo.username, "password": self.tapo.password, "stream": self.tapo.stream}
        return {"backend": self.backend or "auto", "source": self.source, "username": self.username,
                "password": self.password, "stream": self.stream, "onvif_profile": self.onvif_profile,
                "fps": self.fps}

    def resolved_source(self, simulation: bool = False) -> str:
        if simulation and self.sim_source.strip().lower() == "live":
            simulation = False
        if simulation:
            if not self.sim_source:
                raise ConfigError(f"camera '{self.name}': simulation mode needs `sim_source` (a test video, "
                                  f"an image, or a webcam index such as \"0\")")
            return self.sim_source
        if self.tapo is not None:
            return self.tapo.rtsp_url()
        if (self.backend or "auto").lower() == "tapo_test":
            try:
                return camera_sources.tapo_test_url(self.source, self.username, self.password, self.stream)
            except camera_sources.CameraSourceError:
                return self.source
        if (self.backend or "auto").lower() == "csi":
            return self.source
        if not self.source:
            raise ConfigError(f"camera '{self.name}': set `source` (or `backend: tapo_test` / `backend: csi`)")
        return self.source


@dataclass
class WatchClass:
    label: str                 # the class name the model uses (e.g. "person", "wild boar")
    name: str = ""             # display name (any language) for the dashboard / alerts
    dispatch: bool = False     # send the drone when this is detected
    min_conf: float | None = None  # per-class override of detector.min_conf
    # extra words that mean the same thing ("boar", "hog"); open-vocabulary models only
    aliases: list[str] = field(default_factory=list)
    # Detected but deliberately ignored: no alert, no drone, grey box on the
    # dashboard. Use for livestock ("cattle", "horse", "goat") so the model has
    # a better word than "wild boar" for them.
    exclude: bool = False
    # Real-world size check, using the camera aim to turn the box into metres.
    # A "wild boar" box taller than max_height_m is treated as not a hog
    # (cattle, horses and deer stand taller than hogs). Skipped when the camera
    # aim is unknown or the object is beyond max_range_m.
    min_height_m: float | None = None
    max_height_m: float | None = None
    # Not sure enough to act on alone: when one of these crosses the virtual
    # wall or comes closer, a drone is sent to look (see threat.py "verify").
    verify: bool = False
    # What a confirmed sighting leads to: "herd" (push it out with the drones),
    # "intruder" (owner alert with evidence and a call-the-police button),
    # "alert" (notify only) or "" (nothing beyond the normal sighting alert).
    response: str = ""

    @property
    def display(self) -> str:
        return self.name or self.label


# Adult feral hogs stand about 0.5-0.9 m at the shoulder; with the head up the
# box can reach ~1.1 m. Cattle, horses and white-tailed deer are 1.0-1.7 m.
HOG_MAX_HEIGHT_M = 1.2
HOG_MIN_HEIGHT_M = 0.2
# Label given to animals found by the broad first pass (detector.recall_words)
# that the species check could not put in a watch class.
ANIMAL_LABEL = "animal"


def _default_watch() -> list[WatchClass]:
    # Livestock words (sheep, cow, goat) are left out of the default prompt on
    # purpose: open-vocabulary models then tend to label wild boar as livestock.
    # Cattle and horses are instead rejected by the size check on "wild boar".
    # On a livestock farm, add them as `exclude: true` classes (see config.example.yaml).
    return [
        WatchClass("wild boar", "خنزير بري", dispatch=True, aliases=["boar", "feral pig", "hog", "wild pig"],
                   min_height_m=HOG_MIN_HEIGHT_M, max_height_m=HOG_MAX_HEIGHT_M, response="herd",
                   min_conf=0.2),   # low-confidence hogs are not ignored: they go to the drone-verify path
        WatchClass("person", "شخص", dispatch=True, response="intruder"),
        # Any four-legged animal the detector could not name with confidence
        # (see detector.recall_words). Crossing the virtual wall sends a drone.
        WatchClass(ANIMAL_LABEL, "حيوان غير محدد", dispatch=False, verify=True, response="alert", min_conf=0.15),
        WatchClass("car", "سيارة", dispatch=False, aliases=["truck", "pickup truck"]),
        WatchClass("motorcycle", "دراجة نارية", dispatch=True),
        WatchClass("dog", "كلب", dispatch=False),
        WatchClass("coyote", "ذئب البراري (كايوتي)", dispatch=False, aliases=["fox"], response="alert"),
    ]


@dataclass
class DetectorConfig:
    # YOLOE ("yoloe-11m-seg.pt") understands any word you list under `watch`
    # (open vocabulary, no training needed). "yoloe-11s-seg.pt" is ~2x faster
    # (Raspberry Pi / weak PC). A plain COCO model such as "yolo11n.pt" only
    # knows the 80 COCO classes. A custom-trained .pt file also works.
    model: str = "yoloe-11m-seg.pt"
    device: str = "cpu"            # "cpu", "cuda", "cuda:0", "mps"
    imgsz: int = 640
    min_conf: float = 0.3
    analysis_fps: float = 3.0      # frames analysed per second per camera
    tracker: str = "bytetrack.yaml"
    # Two-stage detection. Measured on the sample videos (Dec 2026): with only
    # hog words, YOLOE found 12-18 % of the hogs in a daylight sounder; with
    # livestock words added it boxed ~97 % of them but called them "cow".
    # So stage 1 looks for any animal (watch words + these), and stage 2
    # re-checks each animal box on a close-up crop with hog vs livestock words,
    # which labelled 71-92 % of the hog boxes correctly on the samples.
    recall_words: list[str] = field(default_factory=lambda: ["cow", "horse", "deer", "goat", "sheep", "animal"])
    species_check: bool = True
    species_words: list[str] = field(default_factory=lambda: ["cow", "horse", "deer", "goat", "sheep", "dog"])
    species_imgsz: int = 320
    species_every_s: float = 2.0      # re-check a tracked animal at most this often
    species_max_checks: int = 6       # per track; the vote is kept afterwards
    # Night / dusk / fog preprocessing (conditions.py): "auto" or "off".
    enhance: str = "auto"


@dataclass
class ThreatConfig:
    confirm_frames: int = 3        # a track must be seen this many times before it counts
    track_timeout_s: float = 6.0   # forget a track not seen for this long
    require_approach: bool = False  # only dispatch when the object is moving closer
    approach_growth: float = 1.35  # box area growth that counts as "approaching"
    approach_window_s: float = 4.0
    # Camera -> drone handoff. A dispatch-class object seen with confidence in
    # [verify_min_conf, safety.min_dispatch_conf), or in a degraded scene
    # (night, fog, dusk) below degraded_confirm_conf, cannot be confirmed by the
    # camera: a drone goes to look instead of the camera guessing.
    verify_min_conf: float = 0.2
    degraded_confirm_conf: float = 0.6
    # Optical -> thermal check (cameras[].confirm_with): how long to watch the
    # thermal feed for a warm body before deciding.
    thermal_confirm_s: float = 3.0
    # A refused verify / fleet dispatch (no drone charged, weather) is asked
    # again after this many seconds while the object stays in view.
    verify_retry_s: float = 30.0
    # Votes kept per track for its label (stage-2 results flip between frames).
    label_votes: int = 9
    # at most one sighting / approaching alert per camera and class in this period
    alert_interval_s: float = 60.0


@dataclass
class DroneConfig:
    # "sim"     : built-in simulated drone (no hardware; good for a first test)
    # "mavlink" : real ArduPilot (ArduCopter) drone or SITL over MAVLink
    # "off"     : detection and alerts only
    type: str = "sim"
    # pymavlink connection string, e.g.
    #   "udpin:0.0.0.0:14550"   telemetry forwarded over UDP (SITL, MAVProxy, Mission Planner)
    #   "tcp:127.0.0.1:5760"    SITL TCP
    #   "/dev/ttyUSB0"          USB telemetry radio (Linux), "COM5" on Windows
    connection: str = "udpin:0.0.0.0:14550"
    baud: int = 57600
    # Only talk to this MAVLink system id (SYSID_THISMAV). Empty = first drone heard.
    # Set it when several drones share one radio / mavlink-router.
    target_sysid: int | None = None
    # Our own system id on the link (255 = ground station convention).
    source_system: int = 255
    # MAVLink 2 signing: 64 hex chars, or a passphrase (same as Mission Planner).
    # Use ${MAVLINK_SIGNING_KEY} to keep it out of this file.
    signing_key: str = ""
    require_signing: bool = False   # drop unsigned packets (set once the drone signs too)
    takeoff_alt_m: float = 25.0
    cruise_speed_ms: float = 8.0
    arrive_radius_m: float = 6.0
    loiter_s: float = 60.0         # how long to stay over the target
    follow_target: bool = True     # keep moving to new position estimates while on station
    auto_takeoff: bool = True      # arm and take off from the ground when dispatched
    # sim only: where the simulated drone starts (defaults to the first camera)
    sim_home_lat: float | None = None
    sim_home_lon: float | None = None
    # Simulation mode: "" = the built-in simulated drone; or a MAVLink
    # connection to ArduPilot SITL ("tcp:127.0.0.1:5760") or to the mock
    # autopilot (python -m agrishield.mock_autopilot -> "udpin:0.0.0.0:14550").
    sim_connection: str = ""
    # Airframe + battery profile (profiles/<name>.yaml, safety review item 8):
    # f450-4s-prototype (Phase 1 F450) or 6s-standard. Production refuses to
    # launch with no profile or an unmeasured one (decision 3).
    profile: str = ""


@dataclass
class SafetyConfig:
    # Geofence centre. Defaults to the drone's home position.
    home_lat: float | None = None
    home_lon: float | None = None
    max_distance_m: float = 500.0      # never fly to targets further than this from home
    min_battery_pct: float = 50.0      # refuse to launch below this
    rtl_battery_pct: float = 30.0      # return home during a mission below this
    min_gps_sats: int = 6
    max_mission_s: float = 600.0       # return home after this long no matter what
    cooldown_s: float = 120.0          # minimum time between two automatic dispatches
    min_dispatch_conf: float = 0.5     # minimum detection confidence that may launch the drone
    # Failsafes (see failsafe.py). GUESS: defaults sized for a ~25 min quad; tune after test flights.
    land_battery_pct: float = 15.0     # land in place at or below this
    return_reserve_pct: float = 8.0    # battery kept on top of the computed need to fly home
    # Safety review item 8: the return threshold is never below this, whatever
    # the computed need and rtl_battery_pct say (provisional 20 %, until the
    # battery is measured).
    min_return_reserve_pct: float = 20.0
    wind_margin: float = 0.3           # +30% energy on the way home for headwind
    fallback_drain_pct_per_min: float = 4.0  # used until the real drain has been measured in flight
    max_alt_m: float = 120.0           # above home (120 m ~ 400 ft, FAA Part 107)
    # Altitude floor for every goto / takeoff AgriShield sends (vehicle_guard.py).
    # GUESS: clears most Texas mesquite / live oak; there is no obstacle avoidance.
    min_alt_m: float = 10.0
    max_speed_ms: float = 15.0         # cap on set_speed (F450 on 4S: keep well under its limit)
    fence_margin_m: float = 50.0       # in flight, RTL beyond max_distance_m + this
    # Farm boundary as [[lat, lon], ...] (3+ points). Targets / flight more than
    # boundary_margin_m outside it are refused / sent home. Empty = no boundary.
    boundary: list[list[float]] = field(default_factory=list)
    boundary_margin_m: float = 150.0   # hogs are pushed outward, so allow some flight past the fence
    link_loss_s: float = 10.0          # link counted as lost after this many seconds without heartbeat
    # Edge-case resilience (resilience.py). GUESS values for the F450 on 4S: tune after test flights.
    link_flap_count: int = 3           # this many dropouts ...
    link_flap_window_s: float = 60.0   # ... within this window = unstable link: no launch, RTL while it works
    link_degraded_loss_pct: float = 40.0   # packet loss over the last 20 s that blocks a new launch
    wind_launch_max_ms: float = 10.0   # refuse to launch above this (mean, or 80 % of the gust)
    wind_abort_ms: float = 12.0        # airborne: mean wind above this -> RTL
    gust_abort_ms: float = 15.0        # airborne: gust above this -> RTL
    battery_hot_c: float = 60.0        # common LiPo datasheet discharge limit; check your pack
    battery_cold_c: float = 10.0       # below this LiPo capacity drops: keep extra reserve
    cold_reserve_pct: float = 5.0
    fence_lookahead_s: float = 3.0     # predict the geofence this far ahead along the course (0 = off)
    camera_stale_s: float = 5.0        # a camera with no frame for this long is "stale"
    # Telemetry freshness (safety review item 3): a stream older than this is
    # treated as missing, even while heartbeats keep arriving. Preflight refuses
    # to launch on it; in the air it triggers RTL.
    max_position_age_s: float = 3.0
    max_battery_age_s: float = 5.0
    max_gps_age_s: float = 3.0
    # Static keep-out areas (safety review item 2): houses, roads, neighbours,
    # livestock pens. [[[lat, lon], ...], ...]; every goto, takeoff and mission
    # leg that enters or crosses one is refused by the flight wrapper.
    exclusion_zones: list[list[list[float]]] = field(default_factory=list)


@dataclass
class TelegramConfig:
    bot_token: str = ""
    chat_id: str = ""


@dataclass
class NotifyConfig:
    telegram: TelegramConfig = field(default_factory=TelegramConfig)
    # POST every event as JSON to this URL (optional)
    webhook_url: str = ""
    # Shown in intruder alerts so the owner can call with one tap. AgriShield
    # never calls the police by itself: a false alarm from software can bring
    # fines and an armed response to the farm, so a human decides. Put the
    # county sheriff's non-emergency number here if you prefer it to 911.
    police_phone: str = "911"


@dataclass
class WebConfig:
    host: str = "0.0.0.0"
    port: int = 8090
    # Set a password to protect the dashboard (username: admin)
    password: str = ""


@dataclass
class StorageConfig:
    data_dir: str = "data"
    keep_events: int = 500
    # Disk housekeeping for a system that runs for months: snapshot folders
    # older than this are deleted (0 = keep forever), and events.jsonl is
    # rotated to events.jsonl.1 when it grows past max_log_mb.
    keep_snapshot_days: int = 60
    max_log_mb: float = 20.0


@dataclass
class KnowledgeConfig:
    # Local feral-hog knowledge base (agrishield/knowledge). Built-in documents
    # are always loaded; `dirs` adds the farm's own articles / field notes
    # (default <data_dir>/knowledge, filled by `python -m agrishield.knowledge ingest`).
    enabled: bool = True
    dirs: list[str] = field(default_factory=list)
    top_k: int = 3
    drought: bool = False          # set during a drought: hogs concentrate at water
    max_advice_lines: int = 3      # knowledge lines added to an alert


@dataclass
class LogConfig:
    # Structured JSON-lines logs (jsonlog.py) under <data_dir>/logs:
    # vision, decision, mavlink, errors.
    structured: bool = True
    max_mb: float = 20.0
    folder: str = ""               # empty = <data_dir>/logs


@dataclass
class AppConfig:
    # true = no hardware: cameras read their sim_source, the drone is the
    # built-in simulator (or drone.sim_connection: SITL / mock autopilot).
    # The SIMULATION_MODE environment variable (or .env line) overrides it,
    # so the same config.yaml runs both on the bench and on the real F450.
    simulation: bool = False
    cameras: list[CameraConfig] = field(default_factory=list)
    watch: list[WatchClass] = field(default_factory=_default_watch)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    threat: ThreatConfig = field(default_factory=ThreatConfig)
    drone: DroneConfig = field(default_factory=DroneConfig)
    safety: SafetyConfig = field(default_factory=SafetyConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)
    web: WebConfig = field(default_factory=WebConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    wall: "WallConfig" = field(default_factory=lambda: _wall_cfg())
    weather: "WeatherConfig" = field(default_factory=lambda: _weather_cfg())
    thermal: "ThermalConfig" = field(default_factory=lambda: _thermal_cfg())
    # Autonomous patrol / intercept / deterrence for the single drone
    # (agrishield/autonomy, off by default).
    autonomy: "AutonomyConfig" = field(default_factory=lambda: _autonomy_cfg())
    knowledge: KnowledgeConfig = field(default_factory=KnowledgeConfig)
    logging: LogConfig = field(default_factory=LogConfig)
    # Multi-drone fleet (agrishield/fleet). Kept as the raw mapping here and
    # parsed by agrishield.fleet.config (see fleet.example.yaml).
    fleet: dict = field(default_factory=dict)

    def watch_map(self) -> dict[str, WatchClass]:
        return {w.label.lower(): w for w in self.watch}

    def fleet_config(self):
        """The parsed `fleet:` section (agrishield.fleet.config.FleetConfig), or None when off."""
        if not self.fleet:
            return None
        from .fleet.config import FleetConfigError, load_fleet_config
        try:
            fc = load_fleet_config(self.fleet)
        except (FleetConfigError, TypeError) as exc:
            raise ConfigError(str(exc)) from None
        if fc.enabled and max(len(fc.drones), 0 if fc.drones else fc.max_drones) <= 1:
            # Safety review item 7 / decision 2 (Abdel, 2026-12-17): v1 is one
            # standalone drone. A fleet of one would skip the standalone safety
            # stack (mission runner, failsafe monitor, tactical brain).
            raise ConfigError("fleet.enabled with one drone is refused in v1: the single drone runs standalone "
                              "(set fleet.enabled: false and use the drone: section)")
        return fc if fc.enabled else None


def _wall_cfg():
    from .wall import WallConfig
    return WallConfig()


def _weather_cfg():
    from .weather import WeatherConfig
    return WeatherConfig()


def _autonomy_cfg():
    from .autonomy.config import AutonomyConfig
    return AutonomyConfig()


def _thermal_cfg():
    from .thermal import ThermalConfig
    return ThermalConfig()


# ─── Loading ──────────────────────────────────────────────────────────────────


def _build(cls: type, data: Any, path: str) -> Any:
    """Recursively build dataclass `cls` from plain YAML data."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path}: expected a mapping, got {type(data).__name__}")
    fields = {f.name: f for f in dataclasses.fields(cls)}
    unknown = set(data) - set(fields)
    if unknown:
        raise ConfigError(f"{path}: unknown key(s): {', '.join(sorted(unknown))}")
    kwargs: dict[str, Any] = {}
    hints = {f.name: f.type for f in dataclasses.fields(cls)}
    for name, value in data.items():
        kwargs[name] = _convert(hints[name], value, f"{path}.{name}")
    try:
        return cls(**kwargs)
    except TypeError as exc:
        raise ConfigError(f"{path}: {exc}") from None


_NESTED = {
    "TapoConfig": TapoConfig,
    "CameraConfig": CameraConfig,
    "WatchClass": WatchClass,
    "DetectorConfig": DetectorConfig,
    "ThreatConfig": ThreatConfig,
    "DroneConfig": DroneConfig,
    "SafetyConfig": SafetyConfig,
    "TelegramConfig": TelegramConfig,
    "NotifyConfig": NotifyConfig,
    "WebConfig": WebConfig,
    "StorageConfig": StorageConfig,
    "KnowledgeConfig": KnowledgeConfig,
    "LogConfig": LogConfig,
}


def _nested(name: str):
    if name in _NESTED:
        return _NESTED[name]
    if name == "WallConfig":
        from .wall import WallConfig
        return WallConfig
    if name in ("WeatherConfig", "WeatherLimits"):
        from . import weather
        return getattr(weather, name)
    if name in ("AutonomyConfig", "TexasConfig", "PayloadConfig"):
        from .autonomy import config as autonomy_config
        return getattr(autonomy_config, name)
    if name == "ThermalConfig":
        from .thermal import ThermalConfig
        return ThermalConfig
    return None


def _convert(hint: Any, value: Any, path: str) -> Any:
    hint_s = hint if isinstance(hint, str) else getattr(hint, "__name__", str(hint))
    if value is None:
        return None
    hint_s = hint_s.replace(" | None", "")
    if hint_s.startswith("list["):
        inner = hint_s[5:-1]
        if not isinstance(value, list):
            raise ConfigError(f"{path}: expected a list")
        return [_convert(inner, v, f"{path}[{i}]") for i, v in enumerate(value)]
    base = hint_s.replace(" | None", "").strip("'\"")
    if _nested(base) is not None:
        return _build(_nested(base), value, path)
    try:
        if base == "float":
            return float(value)
        if base == "int":
            return int(value)
        if base == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if base == "str":
            return str(value)
    except (TypeError, ValueError):
        raise ConfigError(f"{path}: invalid value {value!r} (expected {base})") from None
    return value


_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _expand_str(s: str, i: int = 0, in_default: bool = False) -> tuple[str, int]:
    """Expand ${VAR} and ${VAR:-default} (the default may itself hold ${...}).
    Returns (text, index where scanning stopped). Values are inserted as-is and
    never scanned again, so a password containing "${" or "}" stays intact."""
    out: list[str] = []
    n = len(s)
    while i < n:
        if in_default and s[i] == "}":
            return "".join(out), i
        if s.startswith("${", i):
            m = _ENV_NAME.match(s, i + 2)
            if m:
                j = m.end()
                if j < n and s[j] == "}":
                    out.append(os.environ.get(m.group(0), ""))
                    i = j + 1
                    continue
                if s.startswith(":-", j):
                    default, k = _expand_str(s, j + 2, True)
                    if k < n and s[k] == "}":
                        out.append(os.environ.get(m.group(0), "") or default)
                        i = k + 1
                        continue
        out.append(s[i])
        i += 1
    return "".join(out), i


def _expand_env(obj: Any) -> Any:
    """Allow ${VAR} and ${VAR:-default} in string values so passwords and
    per-machine choices (CAMERA_BACKEND, CAMERA_SOURCE) stay out of the file.

    An unset (or empty) variable takes its default, or becomes "" (an empty
    camera source or password is then reported by validate()). os.path.expandvars
    would also rewrite $word and, on Windows, %word%, which corrupts passwords
    that contain $ or %.
    """
    if isinstance(obj, str):
        return _expand_str(obj)[0]
    if isinstance(obj, list):
        return [_expand_env(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _expand_env(v) for k, v in obj.items()}
    return obj


def load_dotenv(path: str | Path) -> None:
    """Load KEY=VALUE lines from a .env file into os.environ (existing vars win).

    Lets camera passwords live in a local, git-ignored .env next to config.yaml
    and be referenced as ${TAPO_PASSWORD}.
    """
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.lower().startswith("export "):
            key = key[7:].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def load_config(path: str | Path) -> AppConfig:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config file not found: {p}")
    load_dotenv(p.parent / ".env")
    with p.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    cfg: AppConfig = _build(AppConfig, _expand_env(raw), "config")
    env = os.environ.get("SIMULATION_MODE", "").strip().lower()
    if env:
        cfg.simulation = env in ("1", "true", "yes", "on")
    validate(cfg, base_dir=p.parent)
    return cfg


def _check_range(cam: str, key: str, value: float | None, lo: float, hi: float) -> None:
    if value is not None and not (lo <= value <= hi):
        raise ConfigError(f"camera '{cam}': {key} must be between {lo} and {hi} (got {value})")


def validate(cfg: AppConfig, base_dir: Path | None = None) -> None:
    if not cfg.cameras:
        raise ConfigError("config: add at least one camera under `cameras`")
    names = set()
    for cam in cfg.cameras:
        if cam.name in names:
            raise ConfigError(f"camera names must be unique: '{cam.name}'")
        names.add(cam.name)
        if cam.tapo is not None and (not cfg.simulation or cam.sim_source.strip().lower() == "live"):
            for key in ("ip", "username", "password"):
                val = str(getattr(cam.tapo, key, "") or "").strip()
                if not val or "${" in val:
                    raise ConfigError(
                        f"camera '{cam.name}': tapo.{key} is empty. Fill it in config.yaml, or in the "
                        f".env file next to it (TAPO_IP / TAPO_USER / TAPO_PASSWORD)")
        src = cam.resolved_source(cfg.simulation)
        live_in_sim = cfg.simulation and cam.sim_source.strip().lower() == "live"
        sim_file = cfg.simulation and not live_in_sim
        cap = cam.capture(cfg.simulation)
        try:
            backend = camera_sources.normalise_backend(cap["backend"], cap["source"])
        except camera_sources.CameraSourceError as exc:
            raise ConfigError(f"camera '{cam.name}': {exc}") from None
        # Resolve relative video paths against the config file's folder.
        if base_dir is not None and backend == "file" and src:
            candidate = (base_dir / src).resolve()
            if candidate.exists():
                if sim_file:
                    cam.sim_source = str(candidate)
                else:
                    cam.source = str(candidate)
        if not sim_file and cam.tapo is None and cam.enabled:
            if backend == "onvif":
                if not cap["source"].strip():
                    raise ConfigError(f"camera '{cam.name}': backend onvif needs source: the camera's "
                                      f"host:port (e.g. 192.168.1.50:2020), or CAMERA_SOURCE in .env")
            else:
                # Catches a wrong backend / source pair now, not at the first frame.
                # (onvif is skipped: resolving it talks to the camera.)
                try:
                    camera_sources.resolve(cap["backend"], cap["source"], username=cap.get("username", ""),
                                           password=cap.get("password", ""), stream=cap.get("stream", ""))
                except camera_sources.CameraSourceError as exc:
                    raise ConfigError(f"camera '{cam.name}': {exc}") from None
        if cam.freeze_timeout_s < 0:
            raise ConfigError(f"camera '{cam.name}': freeze_timeout_s must be >= 0 (0 = off)")
        if (cam.lat is None) != (cam.lon is None):
            raise ConfigError(f"camera '{cam.name}': set both lat and lon, or neither")
        _check_range(cam.name, "heading_deg", cam.heading_deg, 0, 360)
        _check_range(cam.name, "tilt_deg", cam.tilt_deg, -30, 90)
        _check_range(cam.name, "hfov_deg", cam.hfov_deg, 1, 179)
        _check_range(cam.name, "vfov_deg", cam.vfov_deg, 1, 179)
        _check_range(cam.name, "height_m", cam.height_m, 0.1, 100)
        _check_range(cam.name, "max_range_m", cam.max_range_m, 1, 2000)
        if cam.kind not in ("rgb", "thermal"):
            raise ConfigError(f"camera '{cam.name}': kind must be 'rgb' or 'thermal'")
        if cam.mount not in ("fixed", "drone"):
            raise ConfigError(f"camera '{cam.name}': mount must be 'fixed' or 'drone'")
    for cam in cfg.cameras:
        if cam.confirm_with:
            partner = next((c for c in cfg.cameras if c.name == cam.confirm_with), None)
            if partner is None or partner is cam:
                raise ConfigError(f"camera '{cam.name}': confirm_with '{cam.confirm_with}' is not another camera")
            if partner.kind != "thermal":
                raise ConfigError(f"camera '{cam.name}': confirm_with must name a thermal camera (kind: thermal)")
        if cam.capture_size and (len(cam.capture_size) != 2 or min(cam.capture_size) <= 0):
            raise ConfigError(f"camera '{cam.name}': capture_size must be [width, height]")
        if not 0 < cam.confirm_tolerance <= 1:
            raise ConfigError(f"camera '{cam.name}': confirm_tolerance must be in (0, 1]")
    if cfg.drone.type not in ("sim", "mavlink", "off"):
        raise ConfigError("drone.type must be 'sim', 'mavlink' or 'off'")
    if not cfg.watch:
        raise ConfigError("watch: list at least one class to look for")
    labels: set[str] = set()
    for w in cfg.watch:
        lab = w.label.strip().lower()
        if lab in labels:
            raise ConfigError(f"watch: label '{w.label}' is listed twice")
        labels.add(lab)
        if w.exclude and w.dispatch:
            raise ConfigError(f"watch '{w.label}': exclude and dispatch cannot both be true")
        if w.min_height_m is not None and w.max_height_m is not None and w.min_height_m >= w.max_height_m:
            raise ConfigError(f"watch '{w.label}': min_height_m must be below max_height_m")
        if w.response not in ("", "herd", "intruder", "alert"):
            raise ConfigError(f"watch '{w.label}': response must be herd, intruder, alert or empty")
    if all(w.exclude for w in cfg.watch):
        raise ConfigError("watch: every class is `exclude: true`, nothing would ever alert")
    if cfg.safety.rtl_battery_pct >= cfg.safety.min_battery_pct:
        raise ConfigError("safety.rtl_battery_pct must be lower than safety.min_battery_pct")
    if not cfg.safety.land_battery_pct < cfg.safety.rtl_battery_pct:
        raise ConfigError("safety.land_battery_pct must be lower than safety.rtl_battery_pct")
    if not 0 < cfg.safety.min_return_reserve_pct < cfg.safety.min_battery_pct:
        raise ConfigError("safety.min_return_reserve_pct must be above 0 and below min_battery_pct")
    if any(len(z) < 3 or any(len(pt) != 2 for pt in z) for z in cfg.safety.exclusion_zones):
        raise ConfigError("safety.exclusion_zones: each zone needs 3+ [lat, lon] points")
    for k in ("max_position_age_s", "max_battery_age_s", "max_gps_age_s"):
        if not 0 < getattr(cfg.safety, k) <= 60:
            raise ConfigError(f"safety.{k} must be between 0 and 60 s")
    if cfg.safety.boundary:
        if len(cfg.safety.boundary) < 3 or any(len(p) != 2 for p in cfg.safety.boundary):
            raise ConfigError("safety.boundary: give at least 3 points, each [lat, lon]")
    a, sf = cfg.autonomy, cfg.safety
    if not sf.min_alt_m < sf.max_alt_m:
        raise ConfigError("safety.min_alt_m must be below safety.max_alt_m")
    if a.enabled:
        if not sf.min_alt_m <= a.min_alt_m <= sf.max_alt_m:
            raise ConfigError("autonomy.min_alt_m must be between safety.min_alt_m and safety.max_alt_m")
        for key in ("intercept_alt_m", "track_alt_m", "deter_alt_m", "patrol_alt_m"):
            if getattr(a, key) < a.min_alt_m:
                raise ConfigError(f"autonomy.{key} is below autonomy.min_alt_m")
        if a.engage_min_conf < sf.min_dispatch_conf:
            raise ConfigError("autonomy.engage_min_conf cannot be below safety.min_dispatch_conf")
        if any(len(pt) != 2 for pt in a.patrol_points):
            raise ConfigError("autonomy.patrol_points: each point is [lat, lon]")
        if any(len(z) < 3 or any(len(pt) != 2 for pt in z) for z in a.protected_zones):
            raise ConfigError("autonomy.protected_zones: each zone needs 3+ [lat, lon] points")
        if cfg.fleet_config() is not None:
            raise ConfigError("autonomy is the single-drone loop; with fleet.enabled the fleet herds instead")
    if cfg.detector.enhance not in ("auto", "off"):
        raise ConfigError("detector.enhance must be 'auto' or 'off'")
    if cfg.detector.analysis_fps <= 0:
        raise ConfigError("detector.analysis_fps must be > 0")
    if cfg.fleet is None:
        cfg.fleet = {}
    if not isinstance(cfg.fleet, dict):
        raise ConfigError("fleet: expected a mapping")
    fleet = cfg.fleet_config()
    drone_ids = {d.id for d in fleet.drones} if fleet else set()
    if fleet is not None and not drone_ids:
        drone_ids = {f"D{i + 1}" for i in range(fleet.max_drones)}
    for cam in cfg.cameras:
        if cam.drone and fleet is None:
            raise ConfigError(f"camera '{cam.name}': drone '{cam.drone}' needs fleet.enabled: true")
        if cam.drone and cam.drone not in drone_ids:
            raise ConfigError(f"camera '{cam.name}': drone '{cam.drone}' is not in fleet.drones ({sorted(drone_ids)})")
        if fleet is not None and cam.mount == "drone" and not cam.drone:
            raise ConfigError(f"camera '{cam.name}': with the fleet on, say which drone carries it (drone: D1)")
