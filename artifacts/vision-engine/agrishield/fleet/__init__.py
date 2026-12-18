"""Multi-drone fleet: sectors, battery handover and directional herding.

Everything here works through the `Vehicle` interface (vehicle.py), so the
same coordinator drives simulated drones in tests and real ArduPilot drones
over MAVLink.

    geometry.py     local metric frame, polygon area/clip/inside tests
    sectors.py      fleet sizing (1 to fleet.max_fleet_size drones, default 4) and sector split from the farm boundary
    energy.py       battery model: return-home cost, wind, heat derating, charging
    handover.py     when to call a relief drone and when the active one must leave
    herding.py      push direction, driver/flank formation for 1-3 drones
    coordinator.py  ticks the fleet: launches, patrols, handovers, herding, failsafes
    sim.py          deterministic stepped simulator (implements Vehicle) for tests
    config.py       FleetConfig loaded from the `fleet:` YAML section
"""
