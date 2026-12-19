"""Failsafe rules shared by missions and the always-on failsafe monitor.

The ArduPilot onboard failsafes (BATT_FS_*, FS_GCS_ENABLE, FENCE_*) stay the
primary protection and must be configured on every airframe. This layer adds
farm-aware limits on top of them, for sim and real drones alike:

  * low battery   : return home (RTL) once the battery is at the level needed
                    to fly home from where the drone is now (distance, return
                    speed, measured drain, wind margin, landing time, reserve),
                    or at safety.rtl_battery_pct, whichever is higher.
  * critical      : land where it is at safety.land_battery_pct.
  * geofence      : RTL when farther than max_distance_m (+ fence_margin_m)
                    from home, above max_alt_m, or more than
                    boundary_margin_m outside the farm boundary polygon.
  * link loss     : nothing can be sent over a dead link, so the autopilot's
                    own GCS failsafe handles it. When the link comes back and
                    the drone is still parked in GUIDED, it is sent home.
  * pilot wins    : in a pilot flight mode (RC takeover) nothing is commanded;
                    the monitor only reports.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Callable

from .config import SafetyConfig
from .geo import bearing_deg, haversine_m
from .vehicle import CONFIRMS, Telemetry, Vehicle

log = logging.getLogger(__name__)

# Flight modes in which a human pilot has the sticks. AgriShield never commands
# the drone in these. (Imported by mission.py and the fleet runner.)
PILOT_MODES = {"STABILIZE", "ACRO", "ALT_HOLD", "LOITER", "POSHOLD", "SPORT", "DRIFT", "MANUAL"}
# Modes the autopilot (or the pilot's RTL switch) uses to bring the drone down.
RECOVERY_MODES = {"RTL", "SMART_RTL", "LAND"}

LAND_SPEED_MS = 1.5  # ArduCopter LAND_SPEED default is 0.5 m/s near the ground, ~1.5 m/s average


@dataclass
class Decision:
    action: str      # "rtl" or "land"
    kind: str        # "low_battery", "critical_battery", "geofence"
    reason: str      # operator-facing (Arabic, like the rest of the dashboard)


# ── Battery ───────────────────────────────────────────────────────────────────


class DrainEstimator:
    """Measured battery drain in % per (mission-time) second over the last two minutes."""

    WINDOW_S = 120.0
    MIN_SPAN_S = 30.0

    def __init__(self, fallback_pct_per_min: float, time_scale: float = 1.0):
        self.fallback = fallback_pct_per_min / 60.0
        self.time_scale = time_scale
        self._samples: deque[tuple[float, float]] = deque()

    def add(self, pct: float | None, now: float | None = None) -> None:
        if pct is None:
            return
        now = (time.monotonic() if now is None else now) * self.time_scale
        if self._samples and pct > self._samples[-1][1] + 1.0:
            self._samples.clear()  # battery swapped or charged
        if not self._samples or now - self._samples[-1][0] >= 1.0:
            self._samples.append((now, pct))
        while len(self._samples) > 2 and now - self._samples[0][0] > self.WINDOW_S:
            self._samples.popleft()

    def rate(self) -> float:
        if len(self._samples) >= 2:
            (t0, p0), (t1, p1) = self._samples[0], self._samples[-1]
            if t1 - t0 >= self.MIN_SPAN_S and p0 > p1:
                # Never trust a measurement far below the fallback (e.g. a stuck gauge).
                return max((p0 - p1) / (t1 - t0), self.fallback / 4)
        return self.fallback

    def reset(self) -> None:
        self._samples.clear()


def return_need_pct(distance_m: float, alt_m: float, safety: SafetyConfig, speed_ms: float, drain_pct_s: float,
                    *, resilience=None, track_deg: float | None = None) -> float:
    """Battery % needed to fly `distance_m` home and land from `alt_m`, with wind margin and reserve.
    With a Resilience (resilience.py) the margin follows the measured wind and
    the reserve grows for a cold pack."""
    seconds = distance_m / max(speed_ms, 1.0) + max(alt_m, 0.0) / LAND_SPEED_MS
    margin = safety.wind_margin if resilience is None else resilience.wind_margin(speed_ms, track_deg)
    extra = 0.0 if resilience is None else resilience.extra_reserve_pct()
    return seconds * drain_pct_s * (1.0 + margin) + safety.return_reserve_pct + extra


def trip_need_pct(
    t: Telemetry, home: tuple[float, float], target: tuple[float, float],
    on_station_s: float, alt_m: float, safety: SafetyConfig, speed_ms: float, drain_pct_s: float,
) -> float:
    """Battery % for: current position -> target, on station, target -> home, land. Includes takeoff climb."""
    out = haversine_m(t.lat, t.lon, target[0], target[1])
    back = haversine_m(target[0], target[1], home[0], home[1])
    climb = max(alt_m - t.rel_alt_m, 0.0) / 3.0
    seconds = (out + back) / max(speed_ms, 1.0) + on_station_s + climb + alt_m / LAND_SPEED_MS
    return seconds * drain_pct_s * (1.0 + safety.wind_margin) + safety.return_reserve_pct


# ── Geofence ──────────────────────────────────────────────────────────────────


def _to_xy(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    k = 111_320.0
    return (lon - lon0) * k * math.cos(math.radians(lat0)), (lat - lat0) * k


def point_in_polygon(lat: float, lon: float, poly: list[list[float]]) -> bool:
    inside = False
    j = len(poly) - 1
    for i in range(len(poly)):
        (ai, bi), (aj, bj) = poly[i], poly[j]
        if (ai > lat) != (aj > lat) and lon < (bj - bi) * (lat - ai) / (aj - ai) + bi:
            inside = not inside
        j = i
    return inside


def distance_outside_m(lat: float, lon: float, poly: list[list[float]]) -> float:
    """0 inside the polygon, else the distance in metres to its nearest edge."""
    if point_in_polygon(lat, lon, poly):
        return 0.0
    best = math.inf
    pts = [_to_xy(a, b, lat, lon) for a, b in poly]
    for i in range(len(pts)):
        (x1, y1), (x2, y2) = pts[i], pts[(i + 1) % len(pts)]
        dx, dy = x2 - x1, y2 - y1
        seg = dx * dx + dy * dy
        u = 0.0 if seg == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / seg))
        best = min(best, math.hypot(x1 + u * dx, y1 + u * dy))
    return best


def target_violation(lat: float, lon: float, alt_m: float, home: tuple[float, float] | None, safety: SafetyConfig) -> str:
    """Why a mission target is not allowed, or "" when it is."""
    if home is not None:
        dist = haversine_m(home[0], home[1], lat, lon)
        if dist > safety.max_distance_m:
            return f"الهدف على بعد {dist:.0f} م من نقطة الإقلاع، والحد المسموح {safety.max_distance_m:.0f} م"
    if alt_m > safety.max_alt_m:
        return f"ارتفاع المهمة {alt_m:.0f} م أعلى من الحد {safety.max_alt_m:.0f} م"
    if safety.boundary and len(safety.boundary) >= 3:
        out = distance_outside_m(lat, lon, safety.boundary)
        if out > safety.boundary_margin_m:
            return f"الهدف خارج حدود المزرعة بمسافة {out:.0f} م"
    return ""


def flight_violation(t: Telemetry, home: tuple[float, float] | None, safety: SafetyConfig) -> str:
    """Why the drone's current position breaks the geofence, or ""."""
    if t.lat is None:
        return ""
    if home is not None:
        dist = haversine_m(home[0], home[1], t.lat, t.lon)
        if dist > safety.max_distance_m + safety.fence_margin_m:
            return f"الدرون على بعد {dist:.0f} م من نقطة الإقلاع (الحد {safety.max_distance_m:.0f} م)"
    if t.rel_alt_m > safety.max_alt_m:
        return f"الارتفاع {t.rel_alt_m:.0f} م فوق الحد {safety.max_alt_m:.0f} م"
    if safety.boundary and len(safety.boundary) >= 3:
        out = distance_outside_m(t.lat, t.lon, safety.boundary)
        if out > safety.boundary_margin_m:
            return f"الدرون خارج حدود المزرعة بمسافة {out:.0f} م"
    return ""


# ── The rule set ──────────────────────────────────────────────────────────────


def check(
    t: Telemetry, home: tuple[float, float] | None, safety: SafetyConfig, speed_ms: float, drain_pct_s: float,
    *, resilience=None,
) -> Decision | None:
    """What the drone must do right now for safety, or None. Only meaningful while armed and airborne.
    With a Resilience, also: battery heat, wind / gusts, unstable link, predicted geofence breach."""
    # Safety review item 3: invalid or frozen battery / position / GPS data is a
    # reason to come home, even while heartbeats keep arriving.
    from .telemetry_validity import problems as _telemetry_problems, summary as _summary

    found = _telemetry_problems(t, safety)
    if found:
        # A broken battery reading must not hide a geofence breach: when the
        # position itself is trustworthy, report the breach first (same action).
        position_ok = not any(r.startswith(("position", "altitude", "gps")) for _, r in found)
        breach = flight_violation(t, home, safety) if position_ok else None
        if breach:
            return Decision("rtl", "geofence", f"تجاوز السياج الجغرافي: {breach}، عودة إلى نقطة الإقلاع")
        kind = "telemetry_stale" if all(k == "stale" for k, _ in found) else "telemetry_invalid"
        return Decision("rtl", kind, f"بيانات القياس غير صالحة ({_summary(found)})، عودة إلى نقطة الإقلاع")
    if t.battery_pct is not None:
        if t.battery_pct <= safety.land_battery_pct:
            return Decision("land", "critical_battery", f"البطارية حرجة ({t.battery_pct:.0f}%)، هبوط فوري في المكان")
        dist = haversine_m(home[0], home[1], t.lat, t.lon) if home and t.lat is not None else 0.0
        track = bearing_deg(t.lat, t.lon, home[0], home[1]) if home and t.lat is not None and dist > 1 else None
        need = return_need_pct(dist, t.rel_alt_m, safety, speed_ms, drain_pct_s, resilience=resilience, track_deg=track)
        threshold = max(safety.rtl_battery_pct, safety.min_return_reserve_pct, need)
        if t.battery_pct <= threshold:
            return Decision(
                "rtl", "low_battery",
                f"البطارية {t.battery_pct:.0f}% وصلت حد العودة ({threshold:.0f}% للعودة من {dist:.0f} م)، عودة إلى نقطة الإقلاع",
            )
    breach = flight_violation(t, home, safety)
    if breach:
        return Decision("rtl", "geofence", f"تجاوز السياج الجغرافي: {breach}، عودة إلى نقطة الإقلاع")
    if resilience is not None:
        for c in resilience.conditions(t, home):
            if c.action == "rtl":
                return Decision("rtl", c.kind, c.reason)
    return None


def home_of(t: Telemetry, safety: SafetyConfig) -> tuple[float, float] | None:
    if safety.home_lat is not None and safety.home_lon is not None:
        return safety.home_lat, safety.home_lon
    if t.home_lat is not None and t.home_lon is not None:
        return t.home_lat, t.home_lon
    return None


# ── Always-on monitor ─────────────────────────────────────────────────────────


@dataclass
class FailsafeEvent:
    kind: str        # low_battery, critical_battery, geofence, link_loss, link_restored, pilot_override
    action: str      # rtl, land, none
    reason: str
    at: float

    def to_dict(self) -> dict:
        return asdict(self)


class FailsafeMonitor:
    """Watches the vehicle every second, whether or not a mission is running.

    While `mission_active()` is true the mission runner applies the same rules
    itself (and reports them on the mission), so the monitor only records.
    """

    def __init__(
        self,
        vehicle: Vehicle,
        safety: SafetyConfig,
        return_speed_ms: float,
        on_event: Callable[[FailsafeEvent], None] | None = None,
        mission_active: Callable[[], bool] = lambda: False,
        time_scale: float = 1.0,
        period_s: float = 1.0,
        resilience=None,
        startup_check: bool = False,
    ):
        self.v = vehicle
        self.safety = safety
        self.return_speed_ms = return_speed_ms
        self.on_event = on_event
        self.mission_active = mission_active
        self.time_scale = time_scale
        self.period_s = period_s
        self.drain = DrainEstimator(safety.fallback_drain_pct_per_min, time_scale)
        self.resilience = resilience
        self.events: deque[FailsafeEvent] = deque(maxlen=50)
        self._latched: set[str] = set()
        # Safety review item 4: the recovery command awaiting telemetry confirmation.
        self._pending: dict | None = None
        # Item 7: the first connected telemetry tells whether the engine
        # (re)started while the drone was already flying unsupervised.
        self._first_contact = startup_check
        self._pending_restart_note = False
        self._lost_since: float | None = None
        self._link_lost = False
        self._pilot = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="failsafe", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self) -> None:
        while not self._stop.wait(self.period_s / self.time_scale):
            try:
                self.evaluate()
            except Exception:
                log.exception("failsafe check failed")

    def status(self) -> dict:
        t = self.v.telemetry()
        home = home_of(t, self.safety)
        dist = haversine_m(home[0], home[1], t.lat, t.lon) if home and t.lat is not None else None
        need = return_need_pct(dist or 0.0, t.rel_alt_m, self.safety, self.return_speed_ms, self.drain.rate(),
                               resilience=self.resilience)
        return {
            "resilience": self.resilience.status() if self.resilience is not None else None,
            "link_lost": self._link_lost,
            "pilot_override": self._pilot,
            "battery_pct": t.battery_pct,
            "return_need_pct": round(max(need, self.safety.rtl_battery_pct), 1),
            "drain_pct_per_min": round(self.drain.rate() * 60, 2),
            "distance_from_home_m": None if dist is None else round(dist, 1),
            "last_event": self.events[0].to_dict() if self.events else None,
        }

    def evaluate(self) -> None:
        t = self.v.telemetry()
        now = time.monotonic()
        if self.resilience is not None:
            try:
                link = self.v.link_health()
            except Exception:
                link = None
            prev = self.resilience.link_state
            self.resilience.update(t, link, now)
            st = self.resilience.link_state
            if st != prev and st in ("flapping", "degraded"):
                self._fire("link_" + st, "none", "الاتصال غير مستقر: " + ("ينقطع ويعود" if st == "flapping"
                                                                       else f"فقدان {self.resilience.loss_pct_recent}% من الحزم"))

        # Link
        if not t.connected:
            if self._lost_since is None:
                self._lost_since = now
            if not self._link_lost and (now - self._lost_since) * self.time_scale >= self.safety.link_loss_s:
                self._link_lost = True
                self._fire("link_loss", "none", "انقطع الاتصال مع الدرون، يتولى نظام الأمان في الطيار الآلي (FS_GCS)")
            return
        self._lost_since = None
        if self._link_lost:
            self._link_lost = False
            parked = t.armed and t.mode == "GUIDED" and not self.mission_active()
            self._fire("link_restored", "rtl" if parked else "none",
                       "عاد الاتصال والدرون ما زال في وضع GUIDED، عودة إلى نقطة الإقلاع" if parked else "عاد الاتصال مع الدرون")
            if parked:
                self._command("rtl")

        restart = False
        if self._first_contact:
            self._first_contact = False
            # Nobody owns this flight any more (engine crash / restart)?
            restart = t.armed and t.rel_alt_m > 2.0 and t.mode == "GUIDED" and not self.mission_active()

        if not t.armed:
            self._latched.clear()
            self._pending = None
            self._pilot = False
            self.drain.reset()
            return
        self.drain.add(t.battery_pct, now)

        # Pilot
        pilot = t.mode in PILOT_MODES
        if pilot and not self._pilot:
            self._fire("pilot_override", "none", f"الطيار يتحكم يدوياً ({t.mode})، النظام لن يرسل أوامر")
        self._pilot = pilot
        if pilot or self.mission_active():
            self._pending = None          # pilot / mission owns the drone now
        else:
            self._pending_step(t, now)

        d = check(t, home_of(t, self.safety), self.safety, self.return_speed_ms, self.drain.rate(),
                  resilience=self.resilience)
        if restart:
            self._after_restart(d)
        if d is None:
            for k in ("geofence", "geofence_predicted", "wind_abort", "gust_abort", "link_unstable"):
                self._latched.discard(k)
            return
        if d.kind in self._latched:
            return
        self._latched.add(d.kind)
        if pilot:
            self._fire(d.kind, "none", d.reason + " (لم يُرسل أمر: الطيار يتحكم)")
        elif self.mission_active():
            self._fire(d.kind, "none", d.reason + " (تتولاه المهمة)")
        elif t.mode == "LAND" or (d.action == "rtl" and t.mode in RECOVERY_MODES):
            self._fire(d.kind, "none", d.reason + f" (الوضع الحالي {t.mode})")
        else:
            self._fire(d.kind, d.action, d.reason)
            self._command(d.action)
        if self._pending_restart_note:
            self._pending_restart_note = False
            self._fire("engine_restart", "none",
                       "النظام أُعيد تشغيله والدرون في الجو بدون مهمة: نظام الحماية يتولاه (" + d.kind + ")")

    def _after_restart(self, d: "Decision | None") -> None:
        """Item 7: the engine started while the drone was flying in GUIDED with
        no mission. A failsafe decision (battery, fence) handles it right after
        this; otherwise hold it where it is. Either way the operator is told."""
        if d is not None:
            self._pending_restart_note = True
            return
        hold = getattr(self.v, "hold", None)
        ok = bool(hold() if hold is not None else self.v.set_mode("BRAKE"))
        self._fire("engine_restart", "hold" if ok else "none",
                   "النظام أُعيد تشغيله والدرون في الجو بدون مهمة: تثبيت في المكان، تحكم أو أعده يدوياً"
                   + ("" if ok else " (الطيار الآلي رفض التثبيت)"))

    CONFIRM_S = 8.0
    RETRY_S = 5.0

    def _command(self, action: str) -> None:
        self._send_rung(["LAND"] if action == "land" else ["RTL", "LAND"])

    def _send_rung(self, ladder: list[str]) -> None:
        """Send the first rung that the autopilot accepts and wait (across
        evaluate() ticks) for telemetry to confirm it. Refused rungs escalate
        (RTL -> LAND) and the last rung is retried; it is never assumed done."""
        now = time.monotonic()
        while ladder:
            mode = ladder[0]
            if self.v.set_mode(mode):
                self._pending = {"mode": mode, "ladder": list(ladder), "sent": True,
                                 "deadline": now + self.CONFIRM_S / self.time_scale}
                return
            log.error("failsafe: autopilot refused %s", mode)
            self._fire("command_refused", "none", f"الطيار الآلي رفض {mode}، تحكم يدوياً فوراً")
            if len(ladder) == 1:
                break
            ladder = ladder[1:]
        self._pending = {"mode": ladder[0], "ladder": ladder[-1:], "sent": False,
                         "deadline": now + self.RETRY_S / self.time_scale}

    def _pending_step(self, t: Telemetry, now: float) -> None:
        p = self._pending
        if p is None:
            return
        if p["sent"] and t.mode in CONFIRMS.get(p["mode"], {p["mode"]}):
            self._pending = None
            return
        if now < p["deadline"]:
            return
        if p["sent"]:
            self._fire("command_unconfirmed", "none",
                       f"قَبِل الطيار الآلي {p['mode']} لكن الوضع ما زال {t.mode}، تصعيد")
        self._send_rung(p["ladder"][1:] or p["ladder"][-1:])

    def _fire(self, kind: str, action: str, reason: str) -> None:
        e = FailsafeEvent(kind, action, reason, time.time())
        self.events.appendleft(e)
        (log.warning if action != "none" or kind in ("link_loss", "command_refused") else log.info)("failsafe %s: %s", kind, reason)
        if self.on_event:
            try:
                self.on_event(e)
            except Exception:
                log.exception("failsafe callback failed")
