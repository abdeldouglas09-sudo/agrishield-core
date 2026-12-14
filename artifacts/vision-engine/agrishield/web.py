"""Local web dashboard: live annotated video, drone status, events, controls."""

from __future__ import annotations

import secrets
import threading
import time
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from .app import AgriShield
from .drone_api import create_drone_router, create_fleet_router

STATIC = Path(__file__).parent / "static"


def create_web_app(shield: AgriShield) -> FastAPI:
    app = FastAPI(title="AgriShield", docs_url=None, redoc_url=None)
    app.state.shutdown = threading.Event()
    password = shield.cfg.web.password
    security = HTTPBasic(auto_error=bool(password))

    def auth(creds: HTTPBasicCredentials | None = Depends(security)) -> None:
        if not password:
            return
        ok = creds is not None and secrets.compare_digest(creds.username, "admin") and secrets.compare_digest(
            creds.password, password
        )
        if not ok:
            raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})

    deps = [Depends(auth)]
    # Drone status/control for the TypeScript dashboard (token or Basic auth).
    app.include_router(create_drone_router(shield))
    app.include_router(create_fleet_router(shield))

    @app.get("/", response_class=HTMLResponse, dependencies=deps)
    def index() -> str:
        return (STATIC / "index.html").read_text(encoding="utf-8")

    @app.get("/api/status", dependencies=deps)
    def status() -> dict:
        return shield.status()

    @app.get("/api/events", dependencies=deps)
    def events(limit: int = 100) -> list[dict]:
        return shield.store.recent(min(max(limit, 1), 500))

    @app.get("/snapshots/{day}/{name}", dependencies=deps)
    def snapshot(day: str, name: str):
        p = shield.store.snapshot_path(f"{day}/{name}")
        if p is None:
            raise HTTPException(404)
        return FileResponse(p, media_type="image/jpeg")

    @app.get("/api/cameras/{index}/frame.jpg", dependencies=deps)
    def frame(index: int):
        p = _pipeline(index)
        data = p.jpeg()
        if data is None:
            raise HTTPException(503, "no frame yet")
        return StreamingResponse(iter([data]), media_type="image/jpeg")

    @app.get("/api/cameras/{index}/stream", dependencies=deps)
    def stream(index: int):
        p = _pipeline(index)

        def gen():
            last = None
            while not app.state.shutdown.is_set():
                data = p.jpeg()
                if data is not None and data is not last:
                    last = data
                    yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n"
                time.sleep(0.1)

        return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.post("/api/drone/recall", dependencies=deps)
    def recall() -> dict:
        if not shield.recall():
            raise HTTPException(409, "لا توجد مهمة حالياً")
        return {"ok": True}

    @app.post("/api/cameras/{index}/dispatch", dependencies=deps)
    def dispatch(index: int) -> dict:
        p = _pipeline(index)
        ok, reason = shield.manual_dispatch(p.cfg.name)
        if not ok:
            raise HTTPException(409, reason)
        return {"ok": True}

    def _pipeline(index: int):
        if index < 0 or index >= len(shield.pipelines):
            raise HTTPException(404, "camera not found")
        return shield.pipelines[index]

    return app
