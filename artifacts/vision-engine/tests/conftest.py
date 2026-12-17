"""Shared test setup.

The engine fails closed by default (AGRISHIELD_ENV=production). Most tests
drive a local simulator with no secret, so they run in development mode;
the security tests (test_command_auth.py) switch to production themselves.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _development_env(monkeypatch):
    monkeypatch.setenv("AGRISHIELD_ENV", "development")
    monkeypatch.delenv("AGRISHIELD_SITE_ID", raising=False)
