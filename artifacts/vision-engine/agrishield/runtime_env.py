"""Which security posture the engine runs with.

    AGRISHIELD_ENV=production   (the default) fail closed: no SESSION_SECRET
                                means no API at all, and every command needs
                                a signed, unexpired operator envelope.
    AGRISHIELD_ENV=development  a local bench or simulator: with no secret and
                                no web.password the API stays open, but only on
                                127.0.0.1.

Anything other than "development" / "dev" counts as production, so a typo
can never open the API.
"""

from __future__ import annotations

import os

ENV_VAR = "AGRISHIELD_ENV"
SITE_VAR = "AGRISHIELD_SITE_ID"
DEFAULT_SITE = "default"


def environment() -> str:
    v = os.environ.get(ENV_VAR, "").strip().lower()
    return "development" if v in ("development", "dev") else "production"


def is_production() -> bool:
    return environment() == "production"


def site_id() -> str:
    return os.environ.get(SITE_VAR, "").strip() or DEFAULT_SITE
