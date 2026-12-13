"""Plan a fleet and run it in the simulator.

    python -m agrishield.fleet.demo                      # built-in 5,000-acre sample ranch
    python -m agrishield.fleet.demo fleet.example.yaml --drones 3 --hours 2

Prints the sector plan, then the event log (launches, handovers, herding)
and how long each sector went unwatched.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import yaml

from .config import FleetConfig, load_fleet_config
from .geometry import LocalFrame
from .sim import FleetSim


def sample_ranch() -> FleetConfig:
    f = LocalFrame(31.46, -100.44)
    h = 2250  # ~4.5 km square, about 5,000 acres
    boundary = [list(f.to_latlon(x, y)) for x, y in [(-h, -h), (h, -h), (h, h), (-h, h)]]
    crops = [list(f.to_latlon(x, y)) for x, y in [(-600, -600), (600, -600), (600, 600), (-600, 600)]]
    return FleetConfig(boundary=boundary, protected_zones=[crops], max_drones=4, target_response_s=180)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("config", nargs="?", help="YAML file with a `fleet:` section")
    ap.add_argument("--drones", type=int, default=None)
    ap.add_argument("--hours", type=float, default=1.5)
    ap.add_argument("--herd-at-min", type=float, default=30.0, help="spawn a hog group at this time (0 = never)")
    a = ap.parse_args()

    cfg = sample_ranch()
    if a.config:
        data = yaml.safe_load(Path(a.config).read_text(encoding="utf-8")) or {}
        cfg = load_fleet_config(data.get("fleet", data))
    n = a.drones or cfg.max_drones
    sim = FleetSim(cfg, n)
    if sim.coord.perimeter is not None:
        print(json.dumps(sim.coord.perimeter.summary(), indent=2))
    else:
        print(json.dumps(sim.coord.plan.summary(), indent=2))

    if a.herd_at_min > 0:
        sim.run(a.herd_at_min * 60)
        b = sim.coord.plan.boundary
        xs = [p[0] for p in b]
        ys = [p[1] for p in b]
        # Three quarters of the way from the farm centre to its north-east corner.
        cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
        ok, msg = sim.spawn_herd((cx + (max(xs) - cx) * 0.75, cy + (max(ys) - cy) * 0.75))
        print(f"\nhog group spotted at {a.herd_at_min:.0f} min: {msg}")
    sim.run(max(0.0, a.hours * 3600 - sim.t))

    print("\nevents:")
    for e in sim.coord.events:
        if e["kind"] == "fleet_start":
            continue
        print(f"  {e['t'] / 60:7.1f} min  {e['kind']:<16} {e['drone'] or '':<4} {e['msg']}")
    if sim.coord.perimeter is not None:
        print("\npatrol rounds (late_s = seconds behind schedule):", sim.coord.patrols)
    print("\nunwatched seconds per sector:", {k: round(v) for k, v in sim.coord.uncovered_s.items()} or "none")


if __name__ == "__main__":
    main()
