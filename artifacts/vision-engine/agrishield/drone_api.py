"""Drone status and control API for the TypeScript dashboard (api-server).

The Python engine owns the drone. The dashboard reads state and sends operator
commands here; it never speaks MAVLink itself.

    GET  /api/drone            telemetry, link health, mission, failsafe status
    POST /api/drone/command    {"command": "rtl"|"land"|"hold"|"abort"|"recall"|"disarm"|"force_disarm"|"set_mode",
                                "mode": "LOITER"}            (mode only for set_mode)
    POST /api/drone/dispatch   {"lat": .., "lon": .., "label": "..", "ref": "ts-dispatch:12", "confidence": 0.9}

    Fleet (fleet.enabled: true, up to 4 drones):
    GET  /api/fleet            every drone, sectors / perimeter patrols, herd, verify looks, recent fleet events
    POST /api/fleet/command    {"command": "recall_all"|"resume"|"patrol_now"|"rtl"|"land"|"hold"|"clear_fault",
                                "drone": "D1"}               (drone only for the per-drone commands)
    POST /api/fleet/verify     {"lat": .., "lon": .., "label": ".."}   send the best drone to look
    POST /api/fleet/herd       {"lat": .., "lon": ..}                  herd a hog group seen there

Authentication (safety review item 1):
  * reads: `x-vision-token` (HMAC of the shared SESSION_SECRET, same scheme as
    artifacts/api-server/src/lib/vision-engine.ts) or the local dashboard's
    Basic auth (web.password, user "admin").
  * every state-changing call also needs a signed operator envelope
    (command_auth.py): operator, role, site, expiry, single-use id. The local
    Basic-auth admin may fly the drone but never force-disarm it.
  * force_disarm needs the emergency grant, the phrase "FORCE DISARM", a
    reason and a password typed in the last 5 minutes.
  * AGRISHIELD_ENV=production (default) fails closed: no SESSION_SECRET = 503.
    Only AGRISHIELD_ENV=development with no secret and no password leaves the
    API open, and then only on 127.0.0.1 (effective_host).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import command_auth, runtime_env
from .jsonlog import log_event
from .mission import MissionTarget

if TYPE_CHECKING:
    from .app import AgriShield

log = logging.getLogger(__name__)

TOKEN_HEADER = "x-vision-token"
TOKEN_CONTEXT = b"hog-tracker-vision-engine"


def shared_token(secret: str | None = None) -> str | None:
    secret = secret if secret is not None else os.environ.get("SESSION_SECRET", "")
    if not secret:
        return None
    return hmac.new(secret.encode("utf-8"), TOKEN_CONTEXT, hashlib.sha256).hexdigest()


class CommandBody(BaseModel):
    command: str = Field(pattern="^(rtl|land|hold|abort|recall|disarm|force_disarm|set_mode)$")
    mode: str | None = Field(default=None, max_length=20)
    reason: str = Field(default="", max_length=200)
    confirm: str = Field(default="", max_length=40)   # force_disarm only: "FORCE DISARM"


class FleetCommandBody(BaseModel):
    command: str = Field(pattern="^(recall_all|resume|patrol_now|rtl|land|hold|clear_fault)$")
    drone: str | None = Field(default=None, max_length=32)


class PointBody(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    label: str = Field(default="", max_length=120)


class DispatchBody(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    label: str = Field(default="dashboard dispatch", max_length=120)
    camera: str = Field(default="dashboard", max_length=120)
    ref: str | None = Field(default=None, max_length=64)
    confidence: float = Field(default=0.0, ge=0, le=1)
    manual: bool = True


LOOPBACK = ("127.0.0.1", "localhost", "::1")
OPERATOR_ROLES = frozenset({"operator", "admin"})
DISPATCH_ROLES = frozenset({"operator", "admin", "system"})


def security_problems(cfg) -> list[str]:
    """Reasons the engine must not start (checked by __main__ before anything flies)."""
    problems = []
    if runtime_env.is_production() and not shared_token():
        problems.append("SESSION_SECRET is not set: production fails closed (set it, the same value as the "
                        "api-server, or set AGRISHIELD_ENV=development for a local simulator)")
    return problems


def _open_dev(cfg) -> bool:
    return not runtime_env.is_production() and not shared_token() and not cfg.web.password


def effective_host(cfg) -> str:
    """An unauthenticated development engine only listens on this computer."""
    if _open_dev(cfg) and cfg.web.host not in LOOPBACK:
        return "127.0.0.1"
    return cfg.web.host


def _basic_ok(request: Request, password: str) -> bool:
    if not password:
        return False
    hdr = request.headers.get("authorization", "")
    if not hdr.lower().startswith("basic "):
        return False
    try:
        user, _, pw = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
    except Exception:
        return False
    return secrets.compare_digest(user, "admin") and secrets.compare_digest(pw, password)


def _token_ok(request: Request, token: str | None) -> bool:
    given = request.headers.get(TOKEN_HEADER, "")
    return bool(token and given and hmac.compare_digest(given, token))


def _fail_closed() -> HTTPException:
    return HTTPException(503, "SESSION_SECRET is not configured: production fails closed")


def make_auth(shield: "AgriShield"):
    """Read access: the api-server token or the local Basic-auth admin."""

    def auth(request: Request) -> None:
        token = shared_token()
        if runtime_env.is_production() and not token:
            raise _fail_closed()
        if _token_ok(request, token) or _basic_ok(request, shield.cfg.web.password):
            return
        if _open_dev(shield.cfg):
            return
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})

    return auth


@dataclass(frozen=True)
class Actor:
    """Who sent a command, for role checks and the audit trail."""
    operator: str
    role: str
    emergency: bool = False
    auth_time_ms: int | None = None
    command_id: str | None = None
    source: str = "envelope"      # envelope | basic | development

    def audit(self) -> dict:
        return {"operator": self.operator, "role": self.role, "command_id": self.command_id, "auth": self.source}


class _CommandAuthState:
    def __init__(self):
        self.replay = command_auth.ReplayCache()
        self.started_ms = int(time.time() * 1000)


def _state(shield) -> _CommandAuthState:
    st = getattr(shield, "_command_auth_state", None)
    if st is None:
        st = _CommandAuthState()
        shield._command_auth_state = st
    return st


def _refused(request: Request, status: int, detail: str) -> HTTPException:
    log_event("decision", "command_refused", path=request.url.path, status=status, reason=detail)
    return HTTPException(status, detail)


def make_command_auth(shield: "AgriShield", roles: frozenset[str] = OPERATOR_ROLES):
    """State-changing calls: a signed operator envelope (api-server) or the
    local Basic-auth admin. Returns the Actor for the route."""
    st = _state(shield)

    async def command_auth_dep(request: Request) -> Actor:
        token = shared_token()
        if runtime_env.is_production() and not token:
            raise _fail_closed()
        if _open_dev(shield.cfg):
            return Actor("development", "admin", emergency=True, auth_time_ms=int(time.time() * 1000),
                         source="development")
        if request.headers.get(command_auth.ENVELOPE_HEADER):
            if not _token_ok(request, token):
                raise _refused(request, 401, "engine token missing or wrong")
            try:
                env = command_auth.verify_envelope(os.environ.get("SESSION_SECRET", ""), request.headers,
                                                   request.method, request.url.path, await request.body(),
                                                   site=runtime_env.site_id(), replay=st.replay,
                                                   not_before_ms=st.started_ms)
            except command_auth.EnvelopeError as exc:
                raise _refused(request, exc.status, exc.detail) from exc
            actor = Actor(env.operator, env.role, env.emergency, env.auth_time, env.id, "envelope")
        elif _basic_ok(request, shield.cfg.web.password):
            actor = Actor("local-admin", "admin", source="basic")
        elif _token_ok(request, token):
            raise _refused(request, 401, "signed operator command envelope required")
        else:
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})
        if actor.role not in roles:
            raise _refused(request, 403, f"role '{actor.role}' may not do this")
        return actor

    return command_auth_dep


def check_force_disarm(actor: Actor, body: CommandBody) -> None:
    """The emergency motor-stop workflow. Raises HTTPException when not met."""
    if not actor.emergency:
        raise HTTPException(403, "force_disarm needs the emergency grant")
    if body.confirm.strip() != command_auth.FORCE_DISARM_PHRASE:
        raise HTTPException(400, f"type '{command_auth.FORCE_DISARM_PHRASE}' to confirm")
    if not body.reason.strip():
        raise HTTPException(400, "force_disarm needs a reason")
    if actor.source == "envelope":
        now = int(time.time() * 1000)
        if actor.auth_time_ms is None or now - actor.auth_time_ms > command_auth.EMERGENCY_REAUTH_MS:
            raise HTTPException(403, "re-enter your password: force_disarm needs a login from the last 5 minutes")


def _health(shield: "AgriShield") -> dict:
    res = getattr(shield, "resilience", None)
    if res is not None and hasattr(shield, "refresh_sensors"):
        try:
            shield.refresh_sensors()
        except Exception:
            log.exception("sensor refresh failed")
    fs = getattr(shield, "failsafe", None)
    events = [e.to_dict() for e in list(fs.events)[:10]] if fs is not None else []
    return {
        "failsafe": fs.status() if fs is not None else None,
        "resilience": res.status() if res is not None else None,
        "events": events,
    }


def _perception(shield: "AgriShield") -> dict | None:
    fn = getattr(shield, "perception", None)
    if fn is None:
        return None
    try:
        return fn()
    except Exception:
        log.exception("perception status failed")
        return None


def create_drone_router(shield: "AgriShield") -> APIRouter:
    router = APIRouter(prefix="/api/drone")
    deps = [Depends(make_auth(shield))]
    operator = make_command_auth(shield, OPERATOR_ROLES)
    dispatcher = make_command_auth(shield, DISPATCH_ROLES)

    @router.get("", dependencies=deps)
    def drone_status() -> dict:
        v = shield.vehicle
        failsafe = getattr(shield, "failsafe", None)
        return {
            "enabled": v is not None,
            "controller": getattr(shield, "controller", "standalone" if v is not None else "off"),
            "data_origin": getattr(shield, "data_origin", None),
            "type": v.kind if v is not None else "off",
            "telemetry": v.telemetry().to_dict() if v is not None else None,
            "link": v.link_health() if v is not None else None,
            "missions": shield.missions.status() if shield.missions else None,
            "failsafe": failsafe.status() if failsafe is not None and hasattr(failsafe, "status") else None,
            "fleet": shield.fleet.status() if getattr(shield, "fleet", None) is not None else None,
            "ai": {**shield.missions.ai_status(max(shield.missions.explain.last_seq - 20, 0)),
                   "perception": _perception(shield)}
            if shield.missions is not None else None,
            "health": _health(shield),
        }

    @router.get("/ai", dependencies=deps)
    def ai(since: int = 0) -> dict:
        """The tactical brain: target, threats, predicted escape, push, tactic, and the explanation feed,
        plus `perception`: live camera detections with confidence, and the latest alerts."""
        out = ({"enabled": False, "active": False, "explanations": [], "last_seq": 0} if shield.missions is None
               else shield.missions.ai_status(max(since, 0)))
        return {**out, "perception": _perception(shield)}

    @router.get("/snapshots/{day}/{name}", dependencies=deps)
    def snapshot(day: str, name: str):
        """Alert snapshot JPEG (data/snapshots/<day>/<name>), for AI Command."""
        store = getattr(shield, "store", None)
        p = store.snapshot_path(f"{day}/{name}") if store is not None else None
        if p is None:
            raise HTTPException(404, "snapshot not found")
        return FileResponse(p, media_type="image/jpeg")

    @router.get("/health", dependencies=deps)
    def health() -> dict:
        """Failsafe + resilience: link quality, wind / gusts, battery heat, fence look-ahead, camera / thermal."""
        return _health(shield)

    @router.get("/model", dependencies=deps)
    def model() -> dict:
        """Detector model, dataset, training and benchmark status (model_status.py)."""
        from . import model_status

        return model_status.load_status(shield.cfg.storage.data_dir, shield.cfg.detector.model)

    @router.post("/command", dependencies=deps)
    def command(body: CommandBody, actor: Actor = Depends(operator)) -> dict:
        v = shield.vehicle
        if v is None:
            if getattr(shield, "fleet", None) is not None:
                raise HTTPException(409, "the fleet is enabled: use /api/fleet/command with a drone id")
            raise HTTPException(409, "drone is disabled (drone.type: off)")
        c = body.command
        if c == "force_disarm":
            try:
                check_force_disarm(actor, body)
            except HTTPException as exc:
                log_event("decision", "command_refused", command=c, status=exc.status_code, reason=exc.detail,
                          **actor.audit())
                raise
            log.error("EMERGENCY force_disarm by %s: %s", actor.operator, body.reason)
        log.warning("operator command from dashboard: %s%s by %s", c, f" {body.mode}" if body.mode else "",
                    actor.operator)
        missions = shield.missions
        # A mode change away from GUIDED makes the mission runner stand down on its
        # own (same rule as a pilot takeover), so these go straight to the vehicle.
        if c == "recall" or (c == "rtl" and missions is not None and missions.busy):
            ok = bool(missions and missions.recall()) or v.rtl()
        elif c == "rtl":
            ok = v.rtl()
        elif c == "land":
            ok = v.land()
        elif c == "hold":
            ok = v.hold()
        elif c == "abort":
            if missions is not None and missions.busy:
                missions.recall()
            ok = v.abort(body.reason or "dashboard abort")
        elif c == "disarm":
            ok = v.disarm(force=False)
        elif c == "force_disarm":
            ok = v.disarm(force=True)
        else:  # set_mode
            if not body.mode:
                raise HTTPException(400, "mode is required for set_mode")
            ok = v.set_mode(body.mode)
        shield.store.add("operator", f"أمر من لوحة التحكم: {c}" + (f" {body.mode}" if body.mode else "")
                         + f" ({actor.operator})",
                         command=c, mode=body.mode, ok=ok, reason=body.reason or None, **actor.audit())
        log_event("decision", "operator_command", command=c, mode=body.mode, ok=ok, **actor.audit())
        if not ok:
            raise HTTPException(409, f"drone did not accept '{c}'")
        return {"ok": True, "telemetry": v.telemetry().to_dict()}

    @router.post("/patrol", dependencies=deps)
    def patrol(actor: Actor = Depends(operator)) -> dict:
        """Start the autonomous patrol (autonomy.patrol_points); a confirmed hog re-tasks it."""
        start = getattr(shield, "start_patrol", None)
        if start is None:
            raise HTTPException(409, "patrol is not available")
        ok, why = start()
        log_event("decision", "operator_command", command="patrol", ok=ok, **actor.audit())
        if not ok:
            raise HTTPException(409, why)
        return {"ok": True, "message": why}

    @router.get("/logs/{channel}", dependencies=deps)
    def logs(channel: str, limit: int = 200) -> dict:
        """Structured logs (vision / decision / mavlink / errors) for the dashboard or a diagnostic agent."""
        from . import jsonlog

        if channel not in jsonlog.CHANNELS:
            raise HTTPException(404, f"channels: {', '.join(jsonlog.CHANNELS)}")
        folder = jsonlog.stats()["folder"]
        return {"channel": channel, "records": jsonlog.read(folder, channel, min(limit, 2000)) if folder else []}

    @router.post("/dispatch", dependencies=deps)
    def dispatch(body: DispatchBody, actor: Actor = Depends(dispatcher)) -> dict:
        fleet = getattr(shield, "fleet", None)
        if fleet is not None:
            ok, why, vid = fleet.verify(body.lat, body.lon, body.label)
            if not ok:
                raise HTTPException(409, why)
            shield.store.add("dispatch", f"🚁 إرسال من لوحة التحكم (الأسطول): {body.label} - {why}",
                             fleet_verify=vid, target_lat=body.lat, target_lon=body.lon, ref=body.ref,
                             **actor.audit())
            return {"ok": True, "fleet_verify": vid, "message": why}
        if shield.missions is None:
            raise HTTPException(409, "drone is disabled (drone.type: off)")
        target = MissionTarget(body.lat, body.lon, body.label, body.camera, event_id=body.ref,
                               confidence=body.confidence)
        ok, reason, mission = shield.missions.request(target, manual=body.manual)
        log_event("decision", "operator_command", command="dispatch", ok=ok, reason=reason or None, **actor.audit())
        if not ok:
            raise HTTPException(409, reason)
        shield.store.add("dispatch", f"🚁 إرسال من لوحة التحكم: {body.label}", mission_id=mission.id,
                         target_lat=body.lat, target_lon=body.lon, ref=body.ref, **actor.audit())
        return {"ok": True, "mission": mission.to_dict()}

    return router


def create_fleet_router(shield: "AgriShield") -> APIRouter:
    router = APIRouter(prefix="/api/fleet")
    deps = [Depends(make_auth(shield))]
    operator = make_command_auth(shield, OPERATOR_ROLES)
    dispatcher = make_command_auth(shield, DISPATCH_ROLES)

    def fleet():
        f = getattr(shield, "fleet", None)
        if f is None:
            raise HTTPException(409, "the fleet is off (set fleet.enabled: true in config.yaml)")
        return f

    @router.get("", dependencies=deps)
    def fleet_status() -> dict:
        f = getattr(shield, "fleet", None)
        if f is None:
            return {"enabled": False}
        return {"enabled": True, **f.status()}

    @router.post("/command", dependencies=deps)
    def fleet_command(body: FleetCommandBody, actor: Actor = Depends(operator)) -> dict:
        f = fleet()
        log.warning("operator fleet command: %s %s by %s", body.command, body.drone or "", actor.operator)
        ok, msg = f.command(body.command, body.drone)
        shield.store.add("operator", f"أمر للأسطول من لوحة التحكم: {body.command}"
                         + (f" {body.drone}" if body.drone else "") + f" ({msg})",
                         command=body.command, drone=body.drone, ok=ok, **actor.audit())
        log_event("decision", "operator_command", command=f"fleet:{body.command}", drone=body.drone, ok=ok,
                  **actor.audit())
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg}

    @router.post("/verify", dependencies=deps)
    def fleet_verify(body: PointBody, actor: Actor = Depends(dispatcher)) -> dict:
        ok, msg, vid = fleet().verify(body.lat, body.lon, body.label)
        if not ok:
            raise HTTPException(409, msg)
        shield.store.add("operator", f"تحقق يدوي بالأسطول عند {body.lat:.5f}, {body.lon:.5f}: {msg}",
                         fleet_verify=vid, target_lat=body.lat, target_lon=body.lon, **actor.audit())
        return {"ok": True, "verify_id": vid, "message": msg}

    @router.post("/herd", dependencies=deps)
    def fleet_herd(body: PointBody, actor: Actor = Depends(dispatcher)) -> dict:
        ok, msg = fleet().herd(body.lat, body.lon)
        if not ok:
            raise HTTPException(409, msg)
        shield.store.add("operator", f"تهجير يدوي بالأسطول عند {body.lat:.5f}, {body.lon:.5f}: {msg}",
                         target_lat=body.lat, target_lon=body.lon, **actor.audit())
        return {"ok": True, "message": msg}

    return router
