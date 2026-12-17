"""Anti-habituation deterrence: pick, measure and vary tactics.

Gilsdorf, Hygnstrom & VerCauteren (2002, "Use of frightening devices in
wildlife damage management", Integrated Pest Management Reviews 7:29-45):
animals habituate quickly to frightening stimuli; random or animal-activated
devices and combinations of sight and sound delay habituation. USDA APHIS
states frightening devices are ineffective against wild pigs over time
(knowledge id aphis-managing). So the selector:

  * measures the herd's reaction to the current tactic (displacement along the
    push direction, or a speed-up),
  * switches when there is no reaction for `no_response_s` (escalation),
  * never repeats a tactic that just failed, picks among the rest at random
    weighted by each tactic's record on this farm (persisted between nights),
  * rotates even a working tactic after a while so it does not wear out.

Light and sound tactics need a payload channel (PayloadConfig). The F450
prototype has none, so only the flight tactics are available on it today.
Low-altitude and loud tactics are disabled when livestock or people are near
the herd (stampede / disturbance risk).
"""

from __future__ import annotations

import json
import math
import random
import time
from dataclasses import dataclass
from pathlib import Path

from .config import PayloadConfig, TexasConfig


@dataclass(frozen=True)
class Tactic:
    name: str
    level: int                  # escalation ladder position
    lateral_deg: float = 0.0    # offset of the driver slot from straight behind the herd
    weave: bool = False         # alternate the lateral offset left / right
    low: bool = False           # fly at the altitude floor (min_alt_m)
    light: str = "off"          # "off" | "steady" | "random"
    sound: str = "off"          # "off" | "low" | "high"
    text: str = ""

    @property
    def needs_light(self) -> bool:
        return self.light != "off"

    @property
    def needs_sound(self) -> bool:
        return self.sound != "off"


TACTICS: dict[str, Tactic] = {t.name: t for t in [
    Tactic("approach_behind", 0, text="horizontal approach from behind the herd (Mulero-Pazmany 2017: "
                                      "studies in the review saw more impact from vertical than horizontal approaches)"),
    Tactic("strobe_random", 1, light="random", text="random-interval strobe (random stimuli delay habituation)"),
    Tactic("flank_weave", 2, lateral_deg=35.0, weave=True, text="weaving flank: driver slot swings left/right behind the herd"),
    Tactic("acoustic_sweep_low", 3, sound="low", text="low-frequency tone sweep"),
    Tactic("acoustic_sweep_high", 4, sound="high", text="high-frequency tone sweep"),
    Tactic("low_flank", 5, lateral_deg=30.0, low=True, text="low flanking approach at the altitude floor"),
    Tactic("strobe_acoustic", 6, light="random", sound="high", text="strobe + sound together (sight + sound combination)"),
]}


class HabituationStore:
    """Per-tactic record on this farm: trials and successes, decayed with age
    so old nights count less (hogs re-sensitise; a new sounder knows nothing)."""

    HALF_LIFE_DAYS = 14.0

    def __init__(self, path: str | Path | None):
        self.path = Path(path) if path else None
        self.data: dict[str, dict] = {}
        if self.path and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
            except Exception:
                self.data = {}

    def _decayed(self, name: str, now: float) -> tuple[float, float]:
        r = self.data.get(name)
        if not r:
            return 0.0, 0.0
        age_d = max(0.0, (now - r.get("updated", now)) / 86400.0)
        k = 0.5 ** (age_d / self.HALF_LIFE_DAYS)
        return r.get("trials", 0.0) * k, r.get("successes", 0.0) * k

    def effectiveness(self, name: str, now: float | None = None) -> float:
        """Beta(1,1) prior: an untried tactic scores 0.5."""
        tr, su = self._decayed(name, time.time() if now is None else now)
        return (su + 1.0) / (tr + 2.0)

    def trials(self, name: str, now: float | None = None) -> float:
        return self._decayed(name, time.time() if now is None else now)[0]

    def record(self, name: str, success: bool, now: float | None = None) -> None:
        now = time.time() if now is None else now
        tr, su = self._decayed(name, now)
        self.data[name] = {"trials": tr + 1.0, "successes": su + (1.0 if success else 0.0), "updated": now}
        self.save()

    def save(self) -> None:
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
            tmp.replace(self.path)
        except OSError:
            pass

    def summary(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        return {n: {"effectiveness": round(self.effectiveness(n, now), 2), "trials": round(self.trials(n, now), 1)}
                for n in TACTICS}


@dataclass
class TacticState:
    tactic: Tactic
    started: float
    start_xy: tuple[float, float]
    responded: bool = False
    responded_at: float | None = None
    weave_sign: int = 1


class TacticSelector:
    MAX_SAME_S = 75.0   # rotate a working tactic after this long (keeps it from wearing out)

    def __init__(self, cfg: TexasConfig, payload: PayloadConfig, store: HabituationStore,
                 rng: random.Random | None = None):
        self.cfg = cfg
        self.payload = payload
        self.store = store
        self.rng = rng or random.Random(cfg.seed)
        self.cur: TacticState | None = None
        self.failed_recent: list[str] = []
        self.switches = 0

    def available(self, *, sensitive_nearby: bool) -> list[Tactic]:
        out = []
        for t in TACTICS.values():
            if t.needs_light and self.payload.light_relay is None:
                continue
            if t.needs_sound and self.payload.sound_servo is None:
                continue
            if sensitive_nearby and (t.low or t.needs_sound):
                continue
            out.append(t)
        return out

    def _pick(self, pool: list[Tactic], min_level: int, now: float) -> Tactic:
        higher = [t for t in pool if t.level >= min_level] or pool
        weights = [self.store.effectiveness(t.name, now) ** 2 for t in higher]
        return self.rng.choices(higher, weights=weights, k=1)[0]

    def first(self, now_wall: float, herd_xy, *, sensitive_nearby: bool, mission_t: float) -> tuple[Tactic, str]:
        pool = self.available(sensitive_nearby=sensitive_nearby)
        base = TACTICS["approach_behind"]
        if self.store.trials(base.name, now_wall) >= 3 and self.store.effectiveness(base.name, now_wall) < 0.35:
            t = self._pick([p for p in pool if p.name != base.name] or pool, 1, now_wall)
            why = (f"approach_behind has failed here before (effectiveness "
                   f"{self.store.effectiveness(base.name, now_wall):.2f}); starting with {t.name}")
        else:
            t = base
            why = "starting with the least disturbing tactic: approach from behind"
        self.cur = TacticState(t, mission_t, herd_xy)
        return t, why

    def update(self, mission_t: float, now_wall: float, herd_xy, herd_speed: float, push_deg: float,
               *, sensitive_nearby: bool) -> tuple[Tactic, str]:
        """Measure the reaction and maybe switch. Returns (tactic, why-if-switched or "")."""
        st = self.cur
        if st is None:
            return self.first(now_wall, herd_xy, sensitive_nearby=sensitive_nearby, mission_t=mission_t)
        ux, uy = math.sin(math.radians(push_deg)), math.cos(math.radians(push_deg))
        moved = (herd_xy[0] - st.start_xy[0]) * ux + (herd_xy[1] - st.start_xy[1]) * uy
        elapsed = mission_t - st.started
        pool = self.available(sensitive_nearby=sensitive_nearby)
        if not st.responded and (moved >= self.cfg.response_push_m or herd_speed >= self.cfg.response_speed_ms):
            st.responded, st.responded_at = True, mission_t
            self.store.record(st.tactic.name, True, now_wall)
            self.failed_recent.clear()
        why = ""
        nxt: Tactic | None = None
        if st.tactic not in pool:
            nxt = self._pick(pool, 0, now_wall)
            why = f"{st.tactic.name} not allowed now (livestock / people near the herd); using {nxt.name}"
        elif not st.responded and elapsed >= self.cfg.no_response_s:
            self.store.record(st.tactic.name, False, now_wall)
            self.failed_recent = (self.failed_recent + [st.tactic.name])[-3:]
            rest = [t for t in pool if t.name not in self.failed_recent] or [t for t in pool if t.name != st.tactic.name] or pool
            nxt = self._pick(rest, st.tactic.level + 1, now_wall)
            why = (f"no reaction to {st.tactic.name} for {elapsed:.0f} s (moved {moved:.0f} m along the push): "
                   f"escalating to {nxt.name}")
        elif st.responded and elapsed >= self.MAX_SAME_S and len(pool) > 1:
            rest = [t for t in pool if t.name != st.tactic.name]
            nxt = self._pick(rest, 0, now_wall)
            why = f"{st.tactic.name} worked; rotating to {nxt.name} before the herd gets used to it"
        if nxt is not None:
            self.switches += 1
            self.cur = TacticState(nxt, mission_t, herd_xy)
            return nxt, why
        # Weaving tactics swing every 8 s.
        if st.tactic.weave and int(elapsed / 8.0) % 2 == 1:
            st.weave_sign = -1
        elif st.tactic.weave:
            st.weave_sign = 1
        return st.tactic, ""

    def lateral(self) -> float:
        st = self.cur
        if st is None:
            return 0.0
        return st.tactic.lateral_deg * (st.weave_sign if st.tactic.weave else 1)

    def status(self) -> dict:
        st = self.cur
        return {
            "tactic": st.tactic.name if st else None,
            "text": st.tactic.text if st else "",
            "responded": st.responded if st else None,
            "switches": self.switches,
            "failed_recent": list(self.failed_recent),
            "payload_fitted": {"light": self.payload.light_relay is not None,
                               "sound": self.payload.sound_servo is not None},
        }
