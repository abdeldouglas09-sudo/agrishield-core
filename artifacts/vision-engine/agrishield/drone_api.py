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

Authentication: the api-server sends `x-vision-token`, an HMAC of the shared
SESSION_SECRET (same scheme as artifacts/api-server/src/lib/vision-engine.ts).
A browser can instead use the local dashboard's Basic auth (web.password).
If neither SESSION_SECRET nor web.password is set the API is open, like the
local dashboard: set one before the drone flies for real.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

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


def make_auth(shield: "AgriShield"):
    password = shield.cfg.web.password

    def auth(request: Request) -> None:
        token = shared_token()
        given = request.headers.get(TOKEN_HEADER, "")
        if token and given and hmac.compare_digest(given, token):
            return
        if password:
            hdr = request.headers.get("authorization", "")
            if hdr.lower().startswith("basic "):
                try:
                    user, _, pw = base64.b64decode(hdr[6:]).decode("utf-8").partition(":")
                except Exception:
                    user, pw = "", ""
                if secrets.compare_digest(user, "admin") and secrets.compare_digest(pw, password):
                    return
        if not token and not password:
            return
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})

    return auth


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

    @router.get("", dependencies=deps)
    def drone_status() -> dict:
        v = shield.vehicle
        failsafe = getattr(shield, "failsafe", None)
        return {
            "enabled": v is not None,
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
    def command(body: CommandBody) -> dict:
        v = shield.vehicle
        if v is None:
            if getattr(shield, "fleet", None) is not None:
                raise HTTPException(409, "the fleet is enabled: use /api/fleet/command with a drone id")
            raise HTTPException(409, "drone is disabled (drone.type: off)")
        c = body.command
        log.warning("operator command from dashboard: %s%s", c, f" {body.mode}" if body.mode else "")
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
        shield.store.add("operator", f"أمر من لوحة التحكم: {c}" + (f" {body.mode}" if body.mode else ""),
                         command=c, mode=body.mode, ok=ok)
        if not ok:
            raise HTTPException(409, f"drone did not accept '{c}'")
        return {"ok": True, "telemetry": v.telemetry().to_dict()}

    @router.post("/patrol", dependencies=deps)
    def patrol() -> dict:
        """Start the autonomous patrol (autonomy.patrol_points); a confirmed hog re-tasks it."""
        start = getattr(shield, "start_patrol", None)
        if start is None:
            raise HTTPException(409, "patrol is not available")
        ok, why = start()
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
    def dispatch(body: DispatchBody) -> dict:
        fleet = getattr(shield, "fleet", None)
        if fleet is not None:
            ok, why, vid = fleet.verify(body.lat, body.lon, body.label)
            if not ok:
                raise HTTPException(409, why)
            shield.store.add("dispatch", f"🚁 إرسال من لوحة التحكم (الأسطول): {body.label} - {why}",
                             fleet_verify=vid, target_lat=body.lat, target_lon=body.lon, ref=body.ref)
            return {"ok": True, "fleet_verify": vid, "message": why}
        if shield.missions is None:
            raise HTTPException(409, "drone is disabled (drone.type: off)")
        target = MissionTarget(body.lat, body.lon, body.label, body.camera, event_id=body.ref,
                               confidence=body.confidence)
        ok, reason, mission = shield.missions.request(target, manual=body.manual)
        if not ok:
            raise HTTPException(409, reason)
        shield.store.add("dispatch", f"🚁 إرسال من لوحة التحكم: {body.label}", mission_id=mission.id,
                         target_lat=body.lat, target_lon=body.lon, ref=body.ref)
        return {"ok": True, "mission": mission.to_dict()}

    return router


def create_fleet_router(shield: "AgriShield") -> APIRouter:
    router = APIRouter(prefix="/api/fleet")
    deps = [Depends(make_auth(shield))]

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
    def fleet_command(body: FleetCommandBody) -> dict:
        f = fleet()
        log.warning("operator fleet command: %s %s", body.command, body.drone or "")
        ok, msg = f.command(body.command, body.drone)
        shield.store.add("operator", f"أمر للأسطول من لوحة التحكم: {body.command}"
                         + (f" {body.drone}" if body.drone else "") + f" ({msg})",
                         command=body.command, drone=body.drone, ok=ok)
        if not ok:
            raise HTTPException(409, msg)
        return {"ok": True, "message": msg}

    @router.post("/verify", dependencies=deps)
    def fleet_verify(body: PointBody) -> dict:
        ok, msg, vid = fleet().verify(body.lat, body.lon, body.label)
        if not ok:
            raise HTTPException(409, msg)
        shield.store.add("operator", f"تحقق يدوي بالأسطول عند {body.lat:.5f}, {body.lon:.5f}: {msg}",
                         fleet_verify=vid, target_lat=body.lat, target_lon=body.lon)
        return {"ok": True, "verify_id": vid, "message": msg}

    @router.post("/herd", dependencies=deps)
    def fleet_herd(body: PointBody) -> dict:
        ok, msg = fleet().herd(body.lat, body.lon)
        if not ok:
            raise HTTPException(409, msg)
        shield.store.add("operator", f"تهجير يدوي بالأسطول عند {body.lat:.5f}, {body.lon:.5f}: {msg}",
                         target_lat=body.lat, target_lon=body.lon)
        return {"ok": True, "message": msg}

    return router
