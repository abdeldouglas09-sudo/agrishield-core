"""Run the autonomous hog pursuit end to end in simulation.

    python -m agrishield.autonomy.demo                 # night: optical unsure -> thermal confirms
    python -m agrishield.autonomy.demo --day
    python -m agrishield.autonomy.demo --takeover 20   # pilot flips the ELRS mode switch after 20 s
    python -m agrishield.autonomy.demo --mavlink       # over real MAVLink to the mock ArduCopter

Structured logs are written to data/sim-logs/ (vision / decision / mavlink / errors .jsonl).
"""

from __future__ import annotations

import argparse
import json
import socket
import sys

from .. import jsonlog


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m agrishield.autonomy.demo")
    ap.add_argument("--day", action="store_true", help="daylight: optical is confident on its own")
    ap.add_argument("--mavlink", action="store_true", help="fly the mock ArduCopter over MAVLink (UDP)")
    ap.add_argument("--takeover", type=float, default=None, help="pilot takes over after N sim seconds")
    ap.add_argument("--speed", type=float, default=25.0, help="simulation speed-up")
    ap.add_argument("--hour", type=int, default=None, help="local hour for the knowledge rules")
    ap.add_argument("--logs", default="data/sim-logs")
    args = ap.parse_args(argv)

    jsonlog.configure(args.logs)
    from ..knowledge import Advisor
    from .sim import run_scenario

    vehicle, autopilot = None, None
    home = (31.46, -100.44)
    if args.mavlink:
        from ..mock_autopilot import FakeAutopilot
        from ..vehicle_mavlink import MavlinkVehicle

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        vehicle = MavlinkVehicle(f"udpin:127.0.0.1:{port}", 57600)
        autopilot = FakeAutopilot(port, home=home, speed_factor=args.speed, battery=95)
        vehicle.start()
        autopilot.start()
    try:
        res = run_scenario(vehicle=vehicle, home=home, night=not args.day, time_scale=args.speed,
                           takeover_after_s=args.takeover, advisor=Advisor(), hour=args.hour,
                           timeout_s=120, on_alert=lambda t: print("  alert:", t))
    finally:
        if autopilot is not None:
            autopilot.stop()
            vehicle.stop()
    print()
    print(res.summary())
    if res.advice:
        print("knowledge rules:", ", ".join(res.advice["rules"]))
        print("citations:", ", ".join(c["id"] for c in res.advice["citations"]))
    jsonlog.flush()
    print(f"logs: {json.dumps(jsonlog.stats())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
