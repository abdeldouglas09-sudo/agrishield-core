"""Versioned airframe + battery profiles (safety review item 8).

Every battery and endurance number AgriShield plans with comes from a profile
file in profiles/<name>.yaml with a version and a `measured` flag. A profile
is only `measured: true` once its numbers come from logged flights
(measured_on, source_log). Decision 3 (Abdel, 2026-12-17): production
(AGRISHIELD_ENV=production) refuses to launch on an unmeasured profile, or on
no profile at all, so guesses can never fly a real farm.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent.parent / "profiles"


def profile_dir() -> Path:
    """profiles/ next to the package, or AGRISHIELD_PROFILE_DIR."""
    return Path(os.environ.get("AGRISHIELD_PROFILE_DIR") or DEFAULT_PROFILE_DIR)


class ProfileError(ValueError):
    pass


@dataclass
class Profile:
    name: str
    version: int
    measured: bool
    measured_on: str = ""
    source_log: str = ""
    cells: int = 0
    capacity_mah: float = 0.0
    chemistry: str = ""
    min_cell_v: float | None = None
    max_cell_v: float | None = None
    discharge_curve: list[list[float]] = field(default_factory=list)
    cruise_speed_ms: float | None = None
    endurance_min: float | None = None
    reserve_pct: float | None = None
    charge_pct_per_min: float | None = None

    def summary(self) -> dict:
        return {"name": self.name, "version": self.version, "measured": self.measured,
                "measured_on": self.measured_on, "cells": self.cells, "capacity_mah": self.capacity_mah}


def load(name: str) -> Profile:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise ProfileError(f"invalid profile name {name!r}")
    path = profile_dir() / f"{name}.yaml"
    if not path.is_file():
        raise ProfileError(f"profile {name!r} not found in {profile_dir()}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    bat, perf = data.get("battery") or {}, data.get("performance") or {}
    try:
        p = Profile(
            name=str(data.get("name") or name), version=int(data["version"]), measured=bool(data.get("measured")),
            measured_on=str(data.get("measured_on") or ""), source_log=str(data.get("source_log") or ""),
            cells=int(bat.get("cells") or 0), capacity_mah=float(bat.get("capacity_mah") or 0),
            chemistry=str(bat.get("chemistry") or ""), min_cell_v=bat.get("min_cell_v"),
            max_cell_v=bat.get("max_cell_v"), discharge_curve=list(bat.get("discharge_curve") or []),
            cruise_speed_ms=perf.get("cruise_speed_ms"), endurance_min=perf.get("endurance_min"),
            reserve_pct=perf.get("reserve_pct"), charge_pct_per_min=perf.get("charge_pct_per_min"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProfileError(f"profile {name!r}: {exc}") from None
    if p.version < 1 or p.cells < 1 or p.capacity_mah <= 0:
        raise ProfileError(f"profile {name!r}: version, battery.cells and battery.capacity_mah are required")
    if p.measured and not (p.measured_on and p.source_log):
        raise ProfileError(f"profile {name!r}: measured: true needs measured_on and source_log")
    return p


def production_problem(name: str) -> str:
    """Why this profile may not launch in production, or "" when it may."""
    if not name:
        return "no airframe/battery profile set (drone.profile / fleet.profile); production needs a measured profile"
    try:
        p = load(name)
    except ProfileError as exc:
        return str(exc)
    if not p.measured:
        return f"profile {name} v{p.version} is not measured (estimates only): production launch blocked until measured"
    return ""
