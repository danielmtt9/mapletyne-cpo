"""Unit tests for CPO Portal /sso-exchange endpoint (G-27)."""
import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "test-secret-for-sso-exchange-32-chars")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from api import admin_auth  # noqa: E402


class _FakeConn:
    def __init__(self):
        self.executed = []

    async def fetchrow(self, sql, *args):
        self.executed.append((sql, args))
        if "INSERT INTO ocpp.users" in sql:
            return {"id": 42}
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


def _make_client():
    app = FastAPI()
    app.include_router(admin_auth.router)
    return TestClient(app)


def test_sso_exchange_missing_credentials_returns_401():
    client = _make_client()
    resp = client.post("/api/v1/admin/auth/sso-exchange")
    assert resp.status_code == 401


def test_sso_exchange_cookie_status_success_returns_200():
    client = _make_client()
    fake_conn = _FakeConn()

    @asynccontextmanager
    async def fake_write():
        yield fake_conn

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {
        "status": "success",
        "user": {
            "email": "super@example.test",
            "name": "Super Admin",
            "role": "SUPERADMIN",
            "allowedApps": ["control_plane", "cpo"],
        },
    }

    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.get.return_value = mock_resp

    with patch.object(admin_auth.httpx, "AsyncClient", return_value=mock_http), \
         patch.object(admin_auth.db, "write", fake_write):
        resp = client.post(
            "/api/v1/admin/auth/sso-exchange",
            headers={"Cookie": "mtt_sid=abcdef0123456789abcdef0123456789"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user"]["email"] == "super@example.test"
    assert body["user"]["role"] == "SUPERADMIN"
    assert any("'!sso-only!'" in sql for sql, _ in fake_conn.executed)


def test_sso_exchange_bearer_without_cpo_entitlement_returns_403():
    client = _make_client()
    claims = {
        "email": "crm@example.test",
        "name": "CRM Only",
        "role": "user",
        "platform_role": "FLEET_SUPPORT",
        "allowed_apps": ["crm"],
        "roles": [],
    }
    with patch.object(admin_auth, "verify_keycloak_token", return_value=claims):
        resp = client.post(
            "/api/v1/admin/auth/sso-exchange",
            headers={"Authorization": "Bearer fake-kc-token"},
        )
    assert resp.status_code == 403


def test_sso_exchange_bearer_with_cpo_entitlement_returns_200():
    client = _make_client()
    fake_conn = _FakeConn()

    @asynccontextmanager
    async def fake_write():
        yield fake_conn

    claims = {
        "email": "ops@example.test",
        "name": "Ops User",
        "role": "user",
        "platform_role": "PLATFORM_SRE",
        "allowed_apps": ["cpo"],
        "roles": ["app:cpo"],
    }
    with patch.object(admin_auth, "verify_keycloak_token", return_value=claims), \
         patch.object(admin_auth.db, "write", fake_write):
        resp = client.post(
            "/api/v1/admin/auth/sso-exchange",
            headers={"Authorization": "Bearer valid-kc-token"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user"]["email"] == "ops@example.test"
    assert body["token"]
