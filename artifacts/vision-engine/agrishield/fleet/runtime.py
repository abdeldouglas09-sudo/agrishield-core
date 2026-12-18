"""The fleet inside the running system (python -m agrishield).

Builds one Vehicle per `fleet.drones` entry (simulated or MAVLink), runs the
FleetCoordinator on a real-time thread, and turns its events into dashboard
events and Telegram alerts. app.py uses it for camera -> drone handoffs:
herding confirmed hogs and verify looks.

Clock: the coordinator runs on time.monotonic(), so every call that takes a
`now` goes through here.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from ..geo import haversine_m
from ..vehicle import Telemetry, Vehicle
from .config import FleetConfig, FleetDrone, fleet_home
from .coordinator import FleetCoordinator

log = logging.getLogger(__name__)

# Event kinds worth a phone notification; the rest only go to the dashboard log.
NOTIFY_KINDS = {"launch_failed", "pilot", "lost", "failsafe", "fault", "herd_start", "herd_end", "patrol_late",
                "weather", "no_relief", "plan_warning", "fleet_paused"}

KIND_AR = {
    "fleet_start": "بدء الأسطول",
    "fleet_paused": "إيقاف الدوريات",
    "plan_warning": "تحذير في الخطة",
    "launch": "إقلاع",
    "launch_failed": "فشل الإقلاع",
    "patrol_launch": "انطلاق دورية",
    "patrol_late": "دورية متأخرة",
    "returning": "عودة",
    "recovering": "استعادة (بانتظار تأكيد الطيار الآلي)",
    "command_failed": "فشل أمر الاستعادة",
    "ground": "على الأرض",
    "pilot": "الطيار يتحكم",
    "lost": "انقطاع الاتصال",
    "fault": "عطل",
    "failsafe": "حماية",
    "herd_start": "بدء التهجير",
    "herd_end": "انتهاء التهجير",
    "handover_start": "تبديل درون",
    "handover_overlap": "تبديل درون",
    "handover_done": "تم التبديل",
    "verify_start": "تحقق",
    "verify_on_station": "الدرون فوق الهدف",
    "verify_result": "نتيجة التحقق",
    "verify_done": "انتهى التحقق",
    "verify_refused": "لم يُرسل للتحقق",
    "weather": "الطقس",
    "resector": "تقسيم القطاعات",
    "no_relief": "لا يوجد بديل",
}


def build_vehicles(cfg: FleetConfig, simulation: bool = False) -> dict[str, Vehicle]:
    """One Vehicle per fleet.drones entry; none listed = max_drones simulated drones.
    In simulation mode every drone is simulated."""
    drones = list(cfg.drones) or [FleetDrone(f"D{i + 1}") for i in range(cfg.max_drones)]
    home_lat, home_lon = fleet_home(cfg)
    out: dict[str, Vehicle] = {}
    for d in drones:
        if d.type == "mavlink" and not simulation:
            from ..vehicle_mavlink import MavlinkVehicle

            out[d.id] = MavlinkVehicle(d.connection, d.baud, target_sysid=d.target_sysid,
                                       source_system=d.source_system, signing_secret=d.signing_key,
                                       require_signing=d.require_signing)
        else:
            from ..vehicle_sim import SimVehicle

            out[d.id] = SimVehicle(home_lat, home_lon)
    # Safety review item 2: fleet drones get the same guard (pilot wins,
    # geofence, altitude / speed clamps, path and buffer envelope) as the
    # standalone drone, sized to the farm by the coordinator's rules.
    from ..vehicle_guard import GuardedVehicle
    from .coordinator import fleet_safety
    from .sectors import plan_fleet

    safety = fleet_safety(cfg, plan_fleet(cfg, available=len(out)))
    return {vid: GuardedVehicle(v, safety) for vid, v in out.items()}


class FleetRuntime:
    def __init__(self, cfg: FleetConfig, *, weather=None, vehicles: dict[str, Vehicle] | None = None,
                 on_event: Callable[[dict], None] | None = None, simulation: bool = False):
        self.cfg = cfg
        self.vehicles = vehicles if vehicles is not None else build_vehicles(cfg, simulation)
        self._on_event_cb = on_event
        self.coord = FleetCoordinator(dict(self.vehicles), cfg, on_event=self._on_event, weather=weather)
        self._thread: threading.Thread | None = None
        self.started = False

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def start(self) -> None:
        for v in self.vehicles.values():
            v.start()
        self._thread = self.coord.run_forever()
        self.started = True

    def stop(self) -> None:
        # Recall first (sends RTL while the links are still open), then close them.
        self.coord.stop()
        if self._thread is not None:
            self._thread.join(timeout=3)
        for v in self.vehicles.values():
            try:
                v.stop()
            except Exception:
                log.exception("closing a fleet vehicle failed")

    @staticmethod
    def now() -> float:
        return time.monotonic()

    # ── Camera -> fleet ───────────────────────────────────────────────────────

    def herd(self, lat: float, lon: float) -> tuple[bool, str]:
        return self.coord.engage_herd(lat, lon, self.now())

    def update_herd(self, lat: float, lon: float) -> None:
        self.coord.update_herd(lat, lon, self.now())

    def herd_position(self) -> tuple[float, float] | None:
        with self.coord._lock:
            h = self.coord.herd
            return None if h is None else self.coord.frame.to_latlon(*h.pos)

    def near_herd(self, lat: float, lon: float, radius_m: float = 250.0) -> bool:
        p = self.herd_position()
        return p is not None and haversine_m(p[0], p[1], lat, lon) <= radius_m

    def verify(self, lat: float, lon: float, label: str = "") -> tuple[bool, str, int | None]:
        return self.coord.verify(lat, lon, self.now(), label)

    def finish_verify(self, vid: int, result: str, label: str | None = None) -> None:
        self.coord.finish_verify(vid, result, label)

    def verify_state(self, vid: int) -> str | None:
        with self.coord._lock:
            v = self.coord.verifies.get(vid)
            return None if v is None else v.get("state")

    # ── Operator ──────────────────────────────────────────────────────────────

    def recall_all(self, reason: str = "operator recall") -> bool:
        self.coord.recall_all(reason)
        return True

    def resume(self) -> None:
        self.coord.resume(self.now())

    def command(self, command: str, drone: str | None = None) -> tuple[bool, str]:
        if command == "recall_all":
            self.recall_all()
            return True, "all drones recalled, patrols paused"
        if command == "resume":
            self.resume()
            return True, "patrols resumed"
        if command == "patrol_now":
            return self.coord.patrol_now()
        if command in ("rtl", "land", "hold", "clear_fault"):
            if not drone:
                return False, "drone id is required"
            return self.coord.command_drone(drone, command)
        return False, f"unknown fleet command {command}"

    # ── State ─────────────────────────────────────────────────────────────────

    def telemetry(self, drone_id: str) -> Telemetry | None:
        v = self.vehicles.get(drone_id)
        return None if v is None else v.telemetry()

    def status(self, events: int = 40) -> dict:
        s = self.coord.status()
        with self.coord._lock:
            ev = list(self.coord.events)[-events:]
        s["events"] = list(reversed(ev))
        for d in s["drones"]:
            v = self.vehicles.get(d["id"])
            if v is not None:
                try:
                    d["link"] = v.link_health()
                except Exception:
                    d["link"] = None
        return s

    def _on_event(self, e: dict) -> None:
        if self._on_event_cb is not None:
            self._on_event_cb(e)
