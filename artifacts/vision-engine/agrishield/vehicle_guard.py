"""The flight wrapper: hard safety limits on every command, for any vehicle.

Every command AgriShield sends to the drone goes through GuardedVehicle,
whether it comes from a verify mission, the autonomous pursuit, a patrol, the
dashboard or a future agent. It wraps the real MavlinkVehicle (H743 over the
915 MHz radio, SITL, mock autopilot) or the built-in SimVehicle the same way,
so the limits are identical in simulation and in the air:

  * pilot wins     : while the drone is armed and the RC (ELRS) mode switch
                     has it in a pilot mode that AgriShield did not set
                     (telemetry.rc_override), every command is refused. Nothing here can take the
                     sticks back from the pilot.
  * geofence       : a goto / takeoff / mission point outside max_distance_m
                     from home or the farm boundary (+ margin) is refused.
  * altitude       : goto and takeoff altitudes are clamped to
                     [safety.min_alt_m, safety.max_alt_m].
  * speed          : set_speed is clamped to safety.max_speed_ms.
  * logging        : every command, refusal and slow round trip goes to
                     data/logs/mavlink.jsonl (jsonlog.py), and link drops /
                     recoveries are logged as they are seen.

The battery and in-flight geofence failsafes (failsafe.py) and ArduPilot's
own onboard failsafes stay in force on top of this.
"""

from __future__ import annotations

import time

from . import failsafe
from .config import SafetyConfig
from .jsonlog import log_event
from .safety_envelope import SafetyEnvelope
from .vehicle import Telemetry, Vehicle

SLOW_COMMAND_S = 1.0


class GuardedVehicle(Vehicle):
    def __init__(self, inner: Vehicle, safety: SafetyConfig):
        self.inner = inner
        self.safety = safety
        self.kind = inner.kind
        self.rejected = 0
        self._link_up: bool | None = None
        self._last_rc: bool | None = None
        origin = (safety.home_lat, safety.home_lon) if safety.home_lat is not None and safety.home_lon is not None else None
        self.envelope = SafetyEnvelope(safety, origin)

    # Test / simulator helpers (simulate_link_loss, pilot_set_mode, ...) pass through.
    def __getattr__(self, name):
        return getattr(self.inner, name)

    # ── Pass-through ──────────────────────────────────────────────────────────

    def start(self) -> None:
        self.inner.start()

    def stop(self) -> None:
        self.inner.stop()

    def telemetry(self) -> Telemetry:
        t = self.inner.telemetry()
        if t.connected != self._link_up:
            if self._link_up is not None:
                log_event("mavlink", "link_restored" if t.connected else "link_lost",
                          heartbeat_age_s=t.heartbeat_age_s, mode=t.mode, armed=t.armed)
            self._link_up = t.connected
        if t.rc_override != self._last_rc:
            if self._last_rc is not None or t.rc_override:
                log_event("mavlink", "pilot_override" if t.rc_override else "pilot_released", mode=t.mode)
            self._last_rc = t.rc_override
        return t

    def link_health(self) -> dict:
        h = self.inner.link_health()
        h["guard_rejected"] = self.rejected
        return h

    # ── Guard ─────────────────────────────────────────────────────────────────

    def _refuse(self, cmd: str, why: str, **args) -> bool:
        self.rejected += 1
        log_event("mavlink", "rejected", cmd=cmd, reason=why, **args)
        return False

    def _pilot(self) -> bool:
        # Armed in a pilot mode we did not set: the pilot is flying. Disarmed on the
        # ground the RC mode switch position alone does not block a launch (same
        # rule as the mission preflight); ArduPilot itself refuses to arm or take
        # off if the pilot is not ready.
        t = self.inner.telemetry()
        return bool(t.rc_override and t.armed)

    def _home(self) -> tuple[float, float] | None:
        return failsafe.home_of(self.inner.telemetry(), self.safety)

    def _here(self) -> tuple[float, float] | None:
        t = self.inner.telemetry()
        return None if t.lat is None or t.lon is None else (t.lat, t.lon)

    def _alt(self, alt_m: float) -> float:
        return max(self.safety.min_alt_m, min(alt_m, self.safety.max_alt_m))

    def _send(self, cmd: str, fn, *args, **kw) -> bool:
        start = time.monotonic()
        try:
            ok = bool(fn(*args, **kw))
        except Exception as exc:   # a vehicle must never raise, but never let it reach the flight loop
            log_event("mavlink", "exception", cmd=cmd, error=repr(exc))
            ok = False
        dt = time.monotonic() - start
        rec = dict(cmd=cmd, ok=ok, ms=round(dt * 1000, 1))
        if args:
            rec["args"] = [round(a, 7) if isinstance(a, float) else a for a in args]
        log_event("mavlink", "command" if dt < SLOW_COMMAND_S else "slow_command", **rec)
        if not ok:
            log_event("mavlink", "refused_by_autopilot", cmd=cmd)
        return ok

    # ── Commands ──────────────────────────────────────────────────────────────

    def set_mode(self, mode: str) -> bool:
        if self._pilot():
            return self._refuse("set_mode", "pilot has the drone (RC override)", mode=mode)
        return self._send("set_mode", self.inner.set_mode, mode)

    def arm(self) -> bool:
        if self._pilot():
            return self._refuse("arm", "pilot has the drone (RC override)")
        return self._send("arm", self.inner.arm)

    def takeoff(self, alt_m: float) -> bool:
        if self._pilot():
            return self._refuse("takeoff", "pilot has the drone (RC override)")
        why = self.envelope.takeoff_problem(self._here())
        if why:
            return self._refuse("takeoff", why)
        return self._send("takeoff", self.inner.takeoff, self._alt(alt_m))

    def goto(self, lat: float, lon: float, alt_m: float) -> bool:
        if self._pilot():
            return self._refuse("goto", "pilot has the drone (RC override)", lat=lat, lon=lon)
        why = failsafe.target_violation(lat, lon, self._alt(alt_m), self._home(), self.safety) \
            or self.envelope.leg_problem(self._here(), (lat, lon))
        if why:
            return self._refuse("goto", why, lat=lat, lon=lon, alt=alt_m)
        return self._send("goto", self.inner.goto, lat, lon, self._alt(alt_m))

    def set_speed(self, speed_ms: float) -> bool:
        if self._pilot():
            return self._refuse("set_speed", "pilot has the drone (RC override)")
        return self._send("set_speed", self.inner.set_speed, min(max(speed_ms, 0.5), self.safety.max_speed_ms))

    def set_relay(self, relay: int, on: bool) -> bool:
        # Payload stays usable under RC override only to switch it OFF.
        if self._pilot() and on:
            return self._refuse("set_relay", "pilot has the drone (RC override)", relay=relay)
        return self._send("set_relay", self.inner.set_relay, relay, on)

    def set_servo(self, channel: int, pwm: int) -> bool:
        if self._pilot():
            return self._refuse("set_servo", "pilot has the drone (RC override)", servo=channel)
        return self._send("set_servo", self.inner.set_servo, channel, pwm)

    def look_at(self, lat: float, lon: float) -> bool:
        if self._pilot():
            return False   # not worth a log line per tick
        return self._send("look_at", self.inner.look_at, lat, lon)

    def rtl(self) -> bool:
        if self._pilot():
            return self._refuse("rtl", "pilot has the drone (RC override)")
        return self._send("rtl", self.inner.rtl)

    def land(self) -> bool:
        if self._pilot():
            return self._refuse("land", "pilot has the drone (RC override)")
        return self._send("land", self.inner.land)

    def hold(self) -> bool:
        if self._pilot():
            return self._refuse("hold", "pilot has the drone (RC override)")
        return self._send("hold", self.inner.hold)

    def abort(self, reason: str = "") -> bool:
        if self._pilot():
            return self._refuse("abort", "pilot has the drone (RC override)", why=reason)
        return self._send("abort", self.inner.abort, reason)

    def disarm(self, force: bool = False) -> bool:
        # Emergency motor stop stays available (it is the operator's call).
        return self._send("disarm", self.inner.disarm, force)

    def upload_mission(self, points, *, takeoff_alt_m: float | None = None, rtl_at_end: bool = True) -> bool:
        if self._pilot():
            return self._refuse("upload_mission", "pilot has the drone (RC override)")
        home = self._home()
        prev = self._here()
        for i, (lat, lon, alt) in enumerate(points):
            why = failsafe.target_violation(lat, lon, self._alt(alt), home, self.safety) \
                or self.envelope.leg_problem(prev, (lat, lon))
            if why:
                return self._refuse("upload_mission", f"point {i}: {why}")
            prev = (lat, lon)
        pts = [(lat, lon, self._alt(alt)) for lat, lon, alt in points]
        return self._send("upload_mission", self.inner.upload_mission, pts,
                          takeoff_alt_m=None if takeoff_alt_m is None else self._alt(takeoff_alt_m),
                          rtl_at_end=rtl_at_end)

    def start_mission(self) -> bool:
        if self._pilot():
            return self._refuse("start_mission", "pilot has the drone (RC override)")
        return self._send("start_mission", self.inner.start_mission)
