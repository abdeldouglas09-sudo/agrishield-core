# Fleet: 1-4 drones, sectors, battery handover, herding

First version. Pure Python on the shared `Vehicle` interface, so the same
`FleetCoordinator` drives the stepped simulator, the threaded `SimVehicle`
and real ArduPilot drones over MAVLink. In the running system set
`fleet.enabled: true` (see fleet.example.yaml): cameras hand confirmed hogs and
unsure sightings to the fleet, the local dashboard shows a fleet panel, and
`/api/fleet` serves status and operator commands.

```
python -m agrishield.fleet.demo                          # 5,000-acre sample ranch
python -m agrishield.fleet.demo fleet.example.yaml --drones 2 --hours 3
python -m pytest tests/test_fleet.py -q
```

## What it does

- **Sizing and sectors** (`sectors.py`). From the boundary polygon it tries 1-4
  sectors and picks the fewest that meet `target_response_s`. 2 drones split
  across the long axis, 3 into 120-degree wedges, 4 into NE/SE/SW/NW quadrants
  (or N/E/S/W wedges with `four_sector_layout: compass`; quadrants respond about
  30 % faster on square farms). Works on non-convex (L-shaped) farms.
- **Continuous vs fastest** (`coverage_mode`). `continuous` (default) only puts
  on duty as many drones as the rest can keep relieving, given endurance and
  charge rate, and says in `warnings` what the response target would need.
  `max_response` puts up to 4 up and accepts recharge gaps.
- **Battery handover** (`handover.py`, `energy.py`). Every tick, per drone:
  `must_leave` = return-leg cost with headwind, descent and hot-pack derating +
  reserve. `call_relief` = must_leave + drain during relief launch, climb, transit
  and `handover_overlap_s`. The relief launches at call_relief, both drones watch
  the sector for the overlap, then the old one RTLs. With no charged spare the
  remaining drones re-split the farm, and split back up when a drone is ready.
- **Herding** (`herding.py`). Push bearing = away from the nearest protected zone,
  bent up to +-60 degrees toward the shortest exit, never across a protected zone.
  Driver behind the herd; 1 flanker on the crop side (2 drones) or both sides (3).
  Charged spares launch to fill out the formation. Ends when the herd is
  `exit_margin_m` outside the fence, lost for `lost_after_s`, or after `max_herd_s`.
- **Failsafes** (`coordinator.py`). Pilot mode switch: never commanded again until
  landed. Autopilot RTL/LAND: accepted. Link loss > `link_loss_s`: marked lost and
  the autopilot's own failsafe trusted (set FS_GCS_ENABLE=1 for RTL). Hot pack: RTL.
  Launch refused: drone parked as `fault` until `clear_fault()`.

- **Perimeter "wall" patrols** (`perimeter.py`, `patrol.mode: perimeter`). Every
  `interval_min` (30 or less) a patrol launches: the fence line is cut into one arc
  per drone, each drone sweeps its arc `inset_m` inside the fence and RTLs to charge.
  `plan_perimeter()` says how many drones the interval really needs (sortie + charge).
  Sample: 200 acres, 4 drones: feasible. 5,000 acres: needs 8, or 4 with battery swaps.
- **Verify looks** (`verify()` / `finish_verify()`). A camera that cannot confirm
  something hands it to the fleet: the nearest airborne drone with battery diverts
  (and resumes its arc afterwards) or a charged drone launches. A confirmed hog
  group goes straight to herding.
- **Weather gate**. With `FleetCoordinator(..., weather=WeatherGate(...))` no drone
  launches in `no_launch`, and every airborne drone RTLs on `recall` (storm gusts,
  thunder). Wind estimates from each drone's telemetry feed the gate.

## Guesses to replace with field data

Everything marked GUESS in `config.py`: cruise speed, 30 min endurance,
2 %/min charge rate, heat derating, herding standoff 25 m / altitude 18 m /
flank angle, and the hog flee model in `sim.py` (flee within 45 m at 3 m/s).
There is no terrain or obstacle avoidance: low herding passes need a tree-height
check (or ArduPilot terrain following / rangefinder) before field use.

## Not done yet

- Per-sector charging pads (all drones currently share one home pad).
- Several drones on one radio link: needs `target_sysid` in vehicle_mavlink (other thread).
- Per-drone safety uses `agrishield.failsafe.check()` (critical LAND, geofence, RTL floor) as a backstop under the fleet handover thresholds.
