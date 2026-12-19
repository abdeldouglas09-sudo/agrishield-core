# Flight modes: standalone vs fleet

AgriShield flies drones in exactly one of two modes. `GET /api/drone` and the
engine status report which one is active (`controller`) and where the flight
data comes from (`data_origin`).

| | Standalone (v1 default) | Fleet |
|---|---|---|
| Config | `drone:` section, `fleet.enabled: false` | `fleet.enabled: true` with 2 or more drones |
| Who flies | `MissionRunner` (verify, pursue, patrol) | `FleetCoordinator` (sectors, handover, herding) |
| Always-on failsafe | `FailsafeMonitor` (battery, fence, link, engine restart) | coordinator safety tick per drone |
| Command guard | `GuardedVehicle` + `SafetyEnvelope` | `GuardedVehicle` + `SafetyEnvelope` (same rules) |
| Tactical brain / pursuit | yes | no (herding formation instead) |
| Operator commands | `POST /api/drone/command` | `POST /api/drone/fleet/command` (`/api/drone/command` answers 409) |
| `controller` | `standalone` | `fleet` |

`controller` is `off` when no drone is configured (`drone.type: off`):
detection and alerts only.

## v1 rule: one drone runs standalone

Decision (Abdel, 2026-12-17): v1 is one standalone drone. `fleet.enabled: true`
with a single drone (`fleet_size` / `max_drones` 1, or one entry under
`fleet.drones`) is refused at startup. A fleet of one would skip the
standalone safety stack (mission runner, failsafe monitor, tactical brain).
Use the `drone:` section instead.

## `data_origin`

| Value | Meaning |
|---|---|
| `simulation` | built-in simulator (`drone.type: sim`, fleet sim drones) |
| `sitl` | MAVLink vehicle while `SIMULATION_MODE` / `simulation: true` (ArduPilot SITL, mock autopilot) |
| `real` | MAVLink vehicle outside simulation mode |
| `none` | no drone |

Nothing verified only in `simulation` or `sitl` counts as hardware readiness.

## Engine restart with the drone in the air

If the engine starts and the drone is already armed, airborne, in GUIDED, and
no mission owns it (for example after a crash of the engine), the failsafe
monitor holds it in place (BRAKE, falling back to LOITER) and raises an
`engine_restart` alert. If a battery or geofence rule already applies, that
rule acts (RTL or LAND) and the alert says so. The battery and geofence rules
keep running while the drone holds.
