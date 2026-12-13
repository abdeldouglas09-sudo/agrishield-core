"""Common interface for the drone, real (MAVLink) or simulated."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass


@dataclass
class Telemetry:
    connected: bool = False
    lat: float | None = None
    lon: float | None = None
    rel_alt_m: float = 0.0
    heading_deg: float = 0.0
    groundspeed_ms: float = 0.0
    battery_pct: float | None = None
    voltage_v: float | None = None
    gps_fix: int = 0          # 0-1 none, 2 = 2D, 3 = 3D, 4+ = DGPS/RTK
    gps_sats: int = 0
    armed: bool = False
    mode: str = "UNKNOWN"
    home_lat: float | None = None
    home_lon: float | None = None
    last_message: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


class Vehicle(ABC):
    """What the mission runner needs from a drone. All methods are blocking
    and return True on success; they must never raise on a link problem."""

    kind: str = "vehicle"

    @abstractmethod
    def start(self) -> None: ...

    @abstractmethod
    def stop(self) -> None: ...

    @abstractmethod
    def telemetry(self) -> Telemetry: ...

    @abstractmethod
    def set_mode(self, mode: str) -> bool: ...

    @abstractmethod
    def arm(self) -> bool: ...

    @abstractmethod
    def takeoff(self, alt_m: float) -> bool: ...

    @abstractmethod
    def goto(self, lat: float, lon: float, alt_m: float) -> bool: ...

    @abstractmethod
    def set_speed(self, speed_ms: float) -> bool: ...

    @abstractmethod
    def look_at(self, lat: float, lon: float) -> bool:
        """Point the nose / gimbal at a ground location (region of interest)."""
