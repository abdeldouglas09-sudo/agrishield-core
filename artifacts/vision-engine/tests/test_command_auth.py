"""Item 1 of the safety review: every flight command needs an authenticated,
authorised, unexpired, single-use operator envelope, and production fails
closed when the shared secret is missing.

Before this change the engine accepted any POST carrying the static
x-vision-token (no operator, no expiry, replayable) and was completely open
when SESSION_SECRET was not set.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from fastapi.testclient import TestClient

from agrishield import command_auth
from agrishield.app import AgriShield
from agrishield.config import AppConfig, CameraConfig, DroneConfig, SafetyConfig
from agrishield.drone_api import TOKEN_HEADER, security_problems, shared_token, effective_host
from agrishield.vehicle_sim import SimVehicle
from agrishield.web import create_web_app

HOME = (31.46, -100.44)
SECRET = "test-secret"


def _shield(tmp_path, password: str = ""):
    cfg = AppConfig(
        cameras=[CameraConfig(name="cam", source="none.mp4", enabled=False, lat=HOME[0], lon=HOME[1])],
        drone=DroneConfig(type="sim", takeoff_alt_m=15, loiter_s=2),
        safety=SafetyConfig(home_lat=HOME[0], home_lon=HOME[1], cooldown_s=0),
    )
    cfg.storage.data_dir = str(tmp_path)
    cfg.web.password = password
    shield = AgriShield(cfg, vehicle=SimVehicle(*HOME, speed_factor=20), time_scale=20)
    shield.start()
    return shield


@pytest.fixture
def prod(tmp_path, monkeypatch):
    monkeypatch.setenv("AGRISHIELD_ENV", "production")
    monkeypatch.setenv("SESSION_SECRET", SECRET)
    shield = _shield(tmp_path, password="local-pw")
    client = TestClient(create_web_app(shield))
    yield client, shield
    shield.stop()


def _post(client, path, body, **env):
    raw = json.dumps(body).encode()
    hdrs = {TOKEN_HEADER: shared_token(SECRET), "content-type": "application/json"}
    if env is not None and env.get("sign", True):
        env.pop("sign", None)
        hdrs.update(command_auth.sign_envelope(SECRET, method="POST", path=path, body=raw, **{
            "operator": "abdel", "role": "operator", **env}))
    return client.post(path, content=raw, headers=hdrs)


# ── Envelope primitives ───────────────────────────────────────────────────────

def test_signature_matches_the_documented_scheme():
    """The TypeScript api-server signs the same way (see command-envelope.ts)."""
    h = command_auth.sign_envelope(SECRET, method="POST", path="/api/drone/command", body=b"{}",
                                   operator="abdel", role="operator", now_ms=1_000, command_id="c-1")
    key = hmac.new(SECRET.encode(), b"agrishield-command-envelope-v1", hashlib.sha256).digest()
    env_b64 = h[command_auth.ENVELOPE_HEADER]
    assert h[command_auth.SIGNATURE_HEADER] == hmac.new(key, env_b64.encode(), hashlib.sha256).hexdigest()
    pad = "=" * (-len(env_b64) % 4)
    payload = json.loads(base64.urlsafe_b64decode(env_b64 + pad))
    assert payload["id"] == "c-1" and payload["op"] == "abdel" and payload["exp"] - payload["iat"] == 10_000
    assert payload["bh"] == hashlib.sha256(b"{}").hexdigest()


def test_cross_language_vector():
    """Same constant is asserted in api-server/src/lib/command-envelope.test.ts."""
    assert command_auth.signature_for("vector-secret", "eyJ2IjoxfQ") == \
        "3ab37196f8ccea656456a5a36fb5ab47c4eee554206e237bc53113749e609299"


def test_verify_rejects_tampering_expiry_replay_and_wrong_site():
    cache = command_auth.ReplayCache()
    now = int(time.time() * 1000)

    def sign(**kw):
        return command_auth.sign_envelope(SECRET, method="POST", path="/p", body=b"x",
                                          operator="abdel", role="operator", now_ms=now, **kw)

    def verify(h, body=b"x", path="/p", at=now, site="default"):
        return command_auth.verify_envelope(SECRET, h, "POST", path, body, site=site, now_ms=at, replay=cache)

    h = sign(command_id="a")
    env = verify(h)
    assert env.operator == "abdel" and env.role == "operator" and not env.emergency
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(h)                                            # same id twice
    assert e.value.status == 409
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(sign(command_id="b"), body=b"y")              # body changed after signing
    assert e.value.status == 401
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(sign(command_id="c"), path="/other")          # replayed against another route
    assert e.value.status == 401
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(sign(command_id="d"), at=now + 15_000)        # expired
    assert e.value.status == 401
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(sign(command_id="e"), site="farm-2")          # issued for another site
    assert e.value.status == 403
    bad = dict(sign(command_id="f"))
    bad[command_auth.SIGNATURE_HEADER] = "0" * 64
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify(bad)
    assert e.value.status == 401
    with pytest.raises(command_auth.EnvelopeError) as e:
        verify({})
    assert e.value.status == 401


def test_envelope_issued_before_engine_start_is_refused():
    cache = command_auth.ReplayCache()
    now = int(time.time() * 1000)
    h = command_auth.sign_envelope(SECRET, method="POST", path="/p", body=b"", operator="a", role="operator",
                                   now_ms=now - 5_000, ttl_ms=10_000)
    with pytest.raises(command_auth.EnvelopeError):
        command_auth.verify_envelope(SECRET, h, "POST", "/p", b"", site="default", now_ms=now, replay=cache,
                                     not_before_ms=now - 1_000)


# ── Production fails closed ──────────────────────────────────────────────────

def test_production_without_secret_refuses_everything(tmp_path, monkeypatch):
    monkeypatch.setenv("AGRISHIELD_ENV", "production")
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    shield = _shield(tmp_path)
    try:
        client = TestClient(create_web_app(shield))
        assert client.get("/api/drone").status_code == 503
        assert client.post("/api/drone/command", json={"command": "rtl"}).status_code == 503
        assert client.get("/").status_code == 503
        assert any("SESSION_SECRET" in p for p in security_problems(shield.cfg))
    finally:
        shield.stop()


def test_development_without_secret_is_open_but_local_only(tmp_path):
    shield = _shield(tmp_path)
    try:
        assert security_problems(shield.cfg) == []
        shield.cfg.web.host = "0.0.0.0"
        assert effective_host(shield.cfg) == "127.0.0.1"
        client = TestClient(create_web_app(shield))
        assert client.get("/api/drone").status_code == 200
        assert client.post("/api/drone/command", json={"command": "hold"}).status_code in (200, 409)
    finally:
        shield.stop()


# ── Commands over the API ────────────────────────────────────────────────────

def test_token_alone_no_longer_commands_the_drone(prod):
    client, _ = prod
    assert _post(client, "/api/drone/command", {"command": "rtl"}, sign=False).status_code == 401
    assert client.get("/api/drone", headers={TOKEN_HEADER: shared_token(SECRET)}).status_code == 200


def test_signed_operator_command_is_accepted_once(prod):
    client, _ = prod
    raw = json.dumps({"command": "hold"}).encode()
    hdrs = {TOKEN_HEADER: shared_token(SECRET), "content-type": "application/json",
            **command_auth.sign_envelope(SECRET, method="POST", path="/api/drone/command", body=raw,
                                         operator="abdel", role="operator")}
    first = client.post("/api/drone/command", content=raw, headers=hdrs)
    assert first.status_code in (200, 409), first.text   # 409 = sim refused HOLD on the ground; auth passed
    assert client.post("/api/drone/command", content=raw, headers=hdrs).status_code == 409
    assert "already used" in client.post("/api/drone/command", content=raw, headers=hdrs).json()["detail"]


def test_viewer_and_system_roles_cannot_fly(prod):
    client, _ = prod
    assert _post(client, "/api/drone/command", {"command": "rtl"}, role="viewer").status_code == 403
    assert _post(client, "/api/drone/command", {"command": "rtl"}, role="system").status_code == 403
    # Autonomous dispatch from the vision pipeline is the system role's one job.
    r = _post(client, "/api/drone/dispatch", {"lat": HOME[0] + 0.001, "lon": HOME[1]}, role="system",
              operator="system:vision")
    assert r.status_code in (200, 409), r.text


def test_force_disarm_needs_the_emergency_workflow(prod):
    client, shield = prod
    body = {"command": "force_disarm", "reason": "prop strike", "confirm": "FORCE DISARM"}
    assert _post(client, "/api/drone/command", body).status_code == 403                  # no emergency grant
    now = int(time.time() * 1000)
    assert _post(client, "/api/drone/command", {**body, "confirm": "yes"}, emergency=True,
                 auth_time_ms=now).status_code == 400                                     # wrong phrase
    assert _post(client, "/api/drone/command", {**body, "reason": ""}, emergency=True,
                 auth_time_ms=now).status_code == 400                                     # no reason
    assert _post(client, "/api/drone/command", body, emergency=True,
                 auth_time_ms=now - 10 * 60_000).status_code == 403                      # stale login
    ok = _post(client, "/api/drone/command", body, emergency=True, auth_time_ms=now)
    assert ok.status_code == 200, ok.text
    events = [e for e in shield.store.recent(20) if e.get("command") == "force_disarm"]
    assert events and events[0].get("operator") == "abdel" and events[0].get("reason") == "prop strike"


def test_local_basic_auth_can_fly_but_not_force_disarm(prod):
    client, _ = prod
    auth = ("admin", "local-pw")
    assert client.post("/api/drone/command", json={"command": "hold"}, auth=auth).status_code in (200, 409)
    r = client.post("/api/drone/command", auth=auth,
                    json={"command": "force_disarm", "reason": "x", "confirm": "FORCE DISARM"})
    assert r.status_code == 403
    assert client.post("/api/drone/command", json={"command": "hold"}, auth=("admin", "nope")).status_code == 401


def test_local_dashboard_routes_need_auth_in_production(prod):
    client, _ = prod
    assert client.get("/api/status").status_code == 401
    assert client.post("/api/drone/recall").status_code == 401
    assert client.get("/api/status", auth=("admin", "local-pw")).status_code == 200


def test_every_command_is_audited_with_operator_and_id(prod):
    client, shield = prod
    raw = json.dumps({"command": "hold"}).encode()
    hdrs = {TOKEN_HEADER: shared_token(SECRET), "content-type": "application/json",
            **command_auth.sign_envelope(SECRET, method="POST", path="/api/drone/command", body=raw,
                                         operator="abdel", role="operator", command_id="audit-1")}
    client.post("/api/drone/command", content=raw, headers=hdrs)
    ev = next(e for e in shield.store.recent(20) if e.get("command_id") == "audit-1")
    assert ev["operator"] == "abdel" and ev["role"] == "operator"
