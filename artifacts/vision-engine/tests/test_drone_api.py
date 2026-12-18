"""Dashboard drone API (agrishield/drone_api.py) on top of the simulated drone."""

from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from agrishield import command_auth
from agrishield.app import AgriShield
from agrishield.config import AppConfig, CameraConfig, DroneConfig, SafetyConfig
from agrishield.drone_api import TOKEN_HEADER, shared_token
from agrishield.geo import destination
from agrishield.vehicle_sim import SimVehicle
from agrishield.web import create_web_app

HOME = (31.95, 35.93)


def wait_for(pred, timeout=30.0, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return False


class SigningClient(TestClient):
    """The api-server signs every command with an operator envelope
    (command_auth.py, safety review item 1); this client does the same."""

    def post(self, url, *, json=None, headers=None, **kw):   # type: ignore[override]
        headers = dict(headers or {})
        if TOKEN_HEADER in headers:
            import json as _json

            raw = _json.dumps(json).encode() if json is not None else b""
            headers.update(command_auth.sign_envelope("test-secret", method="POST", path=url.split("?")[0],
                                                      body=raw, operator="test-operator", role="operator"))
            headers["content-type"] = "application/json"
            return super().post(url, content=raw, headers=headers, **kw)
        return super().post(url, json=json, headers=headers, **kw)


@pytest.fixture
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_SECRET", "test-secret")
    cfg = AppConfig(
        cameras=[CameraConfig(name="cam", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1])],
        drone=DroneConfig(type="sim", takeoff_alt_m=15, loiter_s=2),
        safety=SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0),
    )
    cfg.storage.data_dir = str(tmp_path)
    v = SimVehicle(*HOME, speed_factor=20)
    shield = AgriShield(cfg, vehicle=v, time_scale=20)
    shield.start()
    client = SigningClient(create_web_app(shield))
    yield client, shield, {TOKEN_HEADER: shared_token("test-secret")}
    shield.stop()


def test_token_required(api):
    client, _, headers = api
    assert client.get("/api/drone").status_code == 401
    assert client.get("/api/drone", headers={TOKEN_HEADER: "wrong"}).status_code == 401
    assert client.get("/api/drone", headers=headers).status_code == 200


def test_status_shape(api):
    client, _, headers = api
    body = client.get("/api/drone", headers=headers).json()
    assert body["enabled"] and body["type"] == "sim"
    assert body["telemetry"]["lat"] == pytest.approx(HOME[0])
    assert "link_ok" in body["link"]
    assert body["missions"]["busy"] is False


def test_dispatch_then_recall(api):
    client, shield, headers = api
    tlat, tlon = destination(*HOME, 45, 150)
    r = client.post("/api/drone/dispatch", headers=headers,
                    json={"lat": tlat, "lon": tlon, "label": "boar", "ref": "ts-dispatch:7"})
    assert r.status_code == 200, r.text
    assert r.json()["mission"]["target"]["event_id"] == "ts-dispatch:7"
    # A second dispatch while busy is refused.
    assert client.post("/api/drone/dispatch", headers=headers, json={"lat": tlat, "lon": tlon}).status_code == 409
    assert wait_for(lambda: shield.missions.current and shield.missions.current.state == "transit", 20)
    assert client.post("/api/drone/command", headers=headers, json={"command": "recall"}).status_code == 200
    assert wait_for(lambda: not shield.missions.busy, 60)
    hist = client.get("/api/drone", headers=headers).json()["missions"]["history"]
    assert hist[0]["state"] == "cancelled" and hist[0]["target"]["event_id"] == "ts-dispatch:7"


def test_bad_command_rejected(api):
    client, _, headers = api
    assert client.post("/api/drone/command", headers=headers, json={"command": "self_destruct"}).status_code == 422
    assert client.post("/api/drone/command", headers=headers, json={"command": "set_mode"}).status_code == 400
