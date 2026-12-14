"""`--check`: verify the setup before leaving the system to run on its own."""

from __future__ import annotations

import time

from .camera import CameraReader
from .config import AppConfig


def _line(ok: bool, text: str) -> None:
    print(("  [OK]   " if ok else "  [FAIL] ") + text)


def run_check(cfg: AppConfig) -> int:
    failures = 0
    print("Cameras:")
    for cam in cfg.cameras:
        if not cam.enabled:
            print(f"  [skip] {cam.name} (disabled)")
            continue
        reader = CameraReader(cam.name, cam.resolved_source(cfg.simulation))
        reader.start()
        deadline = time.monotonic() + 15
        while reader.latest() is None and time.monotonic() < deadline:
            time.sleep(0.2)
        frame = reader.latest()
        reader.stop()
        if frame is None:
            failures += 1
            _line(False, f"{cam.name}: no video ({reader.last_error or 'timeout'})")
        else:
            h, w = frame.image.shape[:2]
            _line(True, f"{cam.name}: receiving video {w}x{h}")
        if cam.lat is None:
            print(f"         ! {cam.name} has no lat/lon: alerts only, the drone cannot be sent")
        elif cam.heading_deg is None:
            print(f"         ! {cam.name} has no heading_deg: the drone flies to the camera itself, not to the object")
        elif not cam.fixed_orientation:
            print(f"         ! {cam.name} has fixed_orientation: false: the drone flies to the camera itself, "
                  "and hog size checks are off")
        if cam.tapo is not None and cam.fixed_orientation and cam.heading_deg is not None:
            print(f"         ! {cam.name}: in the Tapo app turn OFF Smart Tracking (Auto-Tracking) and Patrol, "
                  "or the GPS position of every detection will be wrong")

    print("Detector:")
    try:
        from .detector import Detector

        Detector(cfg.detector, cfg.watch, f"{cfg.storage.data_dir}/models")
        _line(True, f"model {cfg.detector.model} loaded")
    except Exception as exc:
        failures += 1
        _line(False, f"model {cfg.detector.model}: {exc}")

    print("Drone:")
    if cfg.drone.type == "off":
        print("  [skip] drone.type is off")
    elif cfg.drone.type == "sim":
        _line(True, "simulated drone (set drone.type: mavlink for a real one)")
    else:
        from .vehicle_mavlink import MavlinkVehicle

        v = MavlinkVehicle(cfg.drone.connection, cfg.drone.baud)
        v.start()
        deadline = time.monotonic() + 15
        while not v.telemetry().connected and time.monotonic() < deadline:
            time.sleep(0.2)
        time.sleep(2)
        t = v.telemetry()
        v.stop()
        if not t.connected:
            failures += 1
            _line(False, f"no heartbeat on {cfg.drone.connection}")
        else:
            _line(True, f"connected: mode {t.mode}, armed={t.armed}, battery={t.battery_pct}%, "
                        f"GPS fix {t.gps_fix} with {t.gps_sats} sats")
            if t.gps_fix < 3:
                print("         ! no 3D GPS fix yet: missions will be refused until it has one")

    print("\nAll checks passed." if failures == 0 else f"\n{failures} check(s) failed.")
    return 0 if failures == 0 else 1
