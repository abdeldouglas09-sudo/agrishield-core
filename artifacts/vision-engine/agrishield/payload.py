"""Deterrence payload control (strobe light, IR illuminator, sound board).

The payload hangs off ArduPilot outputs, so commands go over the same MAVLink
link as everything else (MAV_CMD_DO_SET_RELAY / MAV_CMD_DO_SET_SERVO via
Vehicle.set_relay / Vehicle.set_servo). With no channel configured nothing is
sent: the F450 prototype has no payload fitted, and the brain then only uses
flight tactics.

`apply()` sets the wanted state; `tick()` is called every loop to run the
random strobe pattern (random intervals delay habituation, see tactics.py).
"""

from __future__ import annotations

import random

from .autonomy.config import PayloadConfig
from .jsonlog import log_event


class Payload:
    def __init__(self, vehicle, cfg: PayloadConfig, rng: random.Random | None = None):
        self.v = vehicle
        self.cfg = cfg
        self.rng = rng or random.Random()
        self.light = "off"
        self.sound = "off"
        self._light_on = False
        self._next_toggle = 0.0
        self.commands = 0

    @property
    def fitted(self) -> bool:
        return self.cfg.light_relay is not None or self.cfg.sound_servo is not None

    def _relay(self, n: int | None, on: bool) -> None:
        if n is None:
            return
        fn = getattr(self.v, "set_relay", None)
        ok = bool(fn(n, on)) if fn else False
        self.commands += 1
        log_event("mavlink", "payload", what="relay", relay=n, on=on, ok=ok)

    def _servo(self, ch: int | None, pwm: int) -> None:
        if ch is None:
            return
        fn = getattr(self.v, "set_servo", None)
        ok = bool(fn(ch, pwm)) if fn else False
        self.commands += 1
        log_event("mavlink", "payload", what="servo", servo=ch, pwm=pwm, ok=ok)

    def apply(self, light: str, sound: str, now: float) -> None:
        if light != self.light:
            self.light = light
            on = light != "off"
            self._light_on = on
            self._relay(self.cfg.light_relay, on)
            self._next_toggle = now + self.rng.uniform(0.3, 2.0)
        if sound != self.sound:
            self.sound = sound
            pwm = {"low": self.cfg.sound_pwm_low, "high": self.cfg.sound_pwm_high}.get(sound, self.cfg.sound_pwm_off)
            self._servo(self.cfg.sound_servo, pwm)

    def tick(self, now: float) -> None:
        if self.light == "random" and now >= self._next_toggle:
            self._light_on = not self._light_on
            self._relay(self.cfg.light_relay, self._light_on)
            self._next_toggle = now + self.rng.uniform(0.15, 1.5)

    def off(self, now: float = 0.0) -> None:
        self.apply("off", "off", now)

    def status(self) -> dict:
        return {"fitted": self.fitted, "light": self.light, "sound": self.sound, "commands": self.commands}
