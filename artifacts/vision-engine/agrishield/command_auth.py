"""Signed operator command envelopes (safety review item 1).

Every state-changing call from the api-server carries two headers:

    x-agrishield-envelope   base64url(JSON) with
                              v     1
                              id    single-use command id (uuid)
                              site  site / farm id (AGRISHIELD_SITE_ID)
                              op    operator user name ("system:vision" for autonomous dispatch)
                              role  viewer | operator | admin | system
                              emg   true only for an operator holding the emergency grant
                              at    when that operator last typed their password (ms, optional)
                              iat   issued at (ms since epoch)
                              exp   expires at (ms), at most MAX_TTL_MS after iat
                              m, p  HTTP method and path it was signed for
                              bh    sha256 hex of the exact request body
    x-agrishield-signature  hex HMAC-SHA256(key, envelope header text), with
                            key = HMAC-SHA256(SESSION_SECRET, "agrishield-command-envelope-v1")

The same scheme is implemented in artifacts/api-server/src/lib/command-envelope.ts;
a fixed test vector in both test suites keeps them in step.

The engine refuses an envelope that is unsigned, tampered with, expired, issued
for another site / route / body, issued before the engine started, or already
used. Role checks happen in the route (drone_api.py), because what a role may
do depends on the command.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import uuid
from dataclasses import dataclass

ENVELOPE_HEADER = "x-agrishield-envelope"
SIGNATURE_HEADER = "x-agrishield-signature"
KEY_CONTEXT = b"agrishield-command-envelope-v1"
DEFAULT_TTL_MS = 10_000
MAX_TTL_MS = 30_000
CLOCK_SKEW_MS = 2_000

ROLES = ("viewer", "operator", "admin", "system")
ROLE_RANK = {"viewer": 0, "operator": 1, "admin": 2}

FORCE_DISARM_PHRASE = "FORCE DISARM"
EMERGENCY_REAUTH_MS = 5 * 60_000   # force_disarm needs a password typed in the last 5 minutes


class EnvelopeError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class Envelope:
    id: str
    site: str
    operator: str
    role: str
    emergency: bool
    issued_at: int
    expires_at: int
    auth_time: int | None = None

    def audit(self) -> dict:
        return {"command_id": self.id, "operator": self.operator, "role": self.role, "site": self.site}


def _key(secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), KEY_CONTEXT, hashlib.sha256).digest()


def signature_for(secret: str, envelope_b64: str) -> str:
    return hmac.new(_key(secret), envelope_b64.encode("ascii"), hashlib.sha256).hexdigest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_envelope(secret: str, *, method: str, path: str, body: bytes, operator: str, role: str,
                  emergency: bool = False, site: str = "default", now_ms: int | None = None,
                  ttl_ms: int = DEFAULT_TTL_MS, command_id: str | None = None,
                  auth_time_ms: int | None = None) -> dict[str, str]:
    """Headers for one command. Used by tests and Python tools; the api-server
    has its own implementation of the same scheme."""
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    payload = {"v": 1, "id": command_id or str(uuid.uuid4()), "site": site, "op": operator, "role": role,
               "emg": bool(emergency), "iat": now, "exp": now + int(ttl_ms), "m": method.upper(), "p": path,
               "bh": hashlib.sha256(body).hexdigest()}
    if auth_time_ms is not None:
        payload["at"] = int(auth_time_ms)
    env = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    return {ENVELOPE_HEADER: env, SIGNATURE_HEADER: signature_for(secret, env)}


class ReplayCache:
    """Command ids seen recently. An id only has to be remembered until its
    envelope expires; envelopes older than the engine start are refused, so
    the cache does not need to survive a restart."""

    def __init__(self, max_entries: int = 20_000):
        self._seen: dict[str, int] = {}
        self._lock = threading.Lock()
        self.max_entries = max_entries

    def check_and_add(self, command_id: str, expires_at: int, now_ms: int) -> bool:
        with self._lock:
            if len(self._seen) > self.max_entries // 2:
                self._seen = {k: e for k, e in self._seen.items() if e + CLOCK_SKEW_MS >= now_ms}
            if command_id in self._seen:
                return False
            if len(self._seen) >= self.max_entries:
                raise EnvelopeError(503, "too many commands in flight")
            self._seen[command_id] = expires_at
            return True


def _header(headers, name: str) -> str:
    try:
        return headers.get(name) or ""
    except AttributeError:
        return ""


def verify_envelope(secret: str, headers, method: str, path: str, body: bytes, *, site: str,
                    replay: ReplayCache, now_ms: int | None = None, not_before_ms: int = 0) -> Envelope:
    env_b64 = _header(headers, ENVELOPE_HEADER)
    sig = _header(headers, SIGNATURE_HEADER)
    if not env_b64 or not sig:
        raise EnvelopeError(401, "signed operator command envelope required")
    if not secret:
        raise EnvelopeError(503, "SESSION_SECRET is not configured")
    if not hmac.compare_digest(signature_for(secret, env_b64), sig.lower()):
        raise EnvelopeError(401, "bad command signature")
    try:
        p = json.loads(_unb64(env_b64))
        env = Envelope(id=str(p["id"]), site=str(p["site"]), operator=str(p["op"]), role=str(p["role"]),
                       emergency=p.get("emg") is True, issued_at=int(p["iat"]), expires_at=int(p["exp"]),
                       auth_time=int(p["at"]) if p.get("at") is not None else None)
        if p.get("v") != 1:
            raise ValueError("version")
        signed_method, signed_path, body_hash = str(p["m"]), str(p["p"]), str(p["bh"])
    except (ValueError, KeyError, TypeError) as exc:
        raise EnvelopeError(401, f"malformed command envelope ({exc})") from exc
    now = int(time.time() * 1000) if now_ms is None else int(now_ms)
    if env.role not in ROLES or not env.id or not env.operator:
        raise EnvelopeError(401, "command envelope has no valid operator / role")
    if env.expires_at - env.issued_at > MAX_TTL_MS or env.expires_at <= env.issued_at:
        raise EnvelopeError(401, "command envelope lifetime is not allowed")
    if env.issued_at > now + CLOCK_SKEW_MS:
        raise EnvelopeError(401, "command issued in the future (check the clocks)")
    if now > env.expires_at + CLOCK_SKEW_MS:
        raise EnvelopeError(401, "command expired")
    if env.issued_at < not_before_ms - CLOCK_SKEW_MS:
        raise EnvelopeError(401, "command was issued before the engine started")
    if signed_method != method.upper() or signed_path != path:
        raise EnvelopeError(401, "command was signed for another route")
    if not hmac.compare_digest(body_hash, hashlib.sha256(body).hexdigest()):
        raise EnvelopeError(401, "command body does not match its signature")
    if env.site != site:
        raise EnvelopeError(403, f"command is for site '{env.site}', this engine runs site '{site}'")
    if not replay.check_and_add(env.id, env.expires_at, now):
        raise EnvelopeError(409, "command id already used (duplicate or replay)")
    return env
