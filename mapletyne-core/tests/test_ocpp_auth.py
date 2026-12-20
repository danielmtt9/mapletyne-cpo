"""Tests for G-04 OCPP Basic Auth secret verification, no auto-registration, and StartTransaction idTag validation."""
import asyncio
import base64
import hashlib
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from argon2 import PasswordHasher

CORE_DIR = Path(__file__).resolve().parent.parent
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

for _mod_name in ("asyncpg", "redis", "redis.asyncio"):
    if _mod_name not in sys.modules:
        _stub = types.ModuleType(_mod_name)
        if _mod_name == "asyncpg":
            _stub.Pool = object
            _stub.Connection = object
            _stub.create_pool = AsyncMock()
        if _mod_name == "redis.asyncio":
            _stub.Redis = object
            _stub.from_url = MagicMock()
        sys.modules[_mod_name] = _stub

import ocpp_auth  # noqa: E402
from ocpp16.handler import ChargePointHandler  # noqa: E402


def _basic(user: str, secret: str) -> str:
    raw = f"{user}:{secret}".encode("utf-8")
    return "Basic " + base64.b64encode(raw).decode("ascii")


def _scrypt_phc(secret: str) -> str:
    salt = b"0123456789abcdef"
    n, r, p = 16384, 8, 1
    derived = hashlib.scrypt(secret.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    b64_salt = base64.b64encode(salt).decode("ascii").rstrip("=")
    b64_hash = base64.b64encode(derived).decode("ascii").rstrip("=")
    return f"$scrypt$N={n},r={r},p={p}${b64_salt}${b64_hash}"


def test_handshake_rejects_unknown_missing_and_wrong_secret(monkeypatch):
    monkeypatch.setenv("OCPP_ALLOW_UNAUTHENTICATED", "false")
    ph = PasswordHasher()
    good_secret = "super-secret-ocpp-key-12345"
    good_hash = ph.hash(good_secret)
    store = {"CP-AUTH-01": good_hash}

    async def lookup(cp_id: str) -> str | None:
        return store.get(cp_id)

    # Unknown charger id -> refused
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-ROGUE-99", _basic("CP-ROGUE-99", good_secret), lookup_fn=lookup))
    assert ok is False

    # Known id, no header -> refused
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-AUTH-01", None, lookup_fn=lookup))
    assert ok is False

    # Known id, wrong secret -> refused
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-AUTH-01", _basic("CP-AUTH-01", "wrong-secret"), lookup_fn=lookup))
    assert ok is False

    # Username mismatch -> refused
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-AUTH-01", _basic("CP-OTHER", good_secret), lookup_fn=lookup))
    assert ok is False

    # Known id, right Argon2id secret -> accepted
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-AUTH-01", _basic("CP-AUTH-01", good_secret), lookup_fn=lookup))
    assert ok is True

    # Scrypt PHC hash interoperability (Node <24 fallback) -> accepted
    store["CP-SCRYPT-01"] = _scrypt_phc(good_secret)
    ok, _ = asyncio.run(ocpp_auth.check_handshake_auth("/ocpp16/CP-SCRYPT-01", _basic("CP-SCRYPT-01", good_secret), lookup_fn=lookup))
    assert ok is True


def test_start_transaction_rejects_invalid_id_tag_without_creating_session(monkeypatch):
    monkeypatch.setenv("ALLOW_SIMULATED_TOKENS", "false")
    event_bus = MagicMock()
    event_bus.publish = AsyncMock()
    handler = ChargePointHandler("CP-AUTH-01", event_bus)

    fake_conn = AsyncMock()
    fake_conn.fetchrow = AsyncMock(return_value=None)  # unknown idTag

    class _Ctx:
        async def __aenter__(self):
            return fake_conn

        async def __aexit__(self, *_args):
            return False

    with patch("ocpp16.handler.db.read", return_value=_Ctx()), \
         patch("ocpp16.handler.handle_start_transaction", new=AsyncMock()) as start_tx_mock:
        res = asyncio.run(
            handler._on_start_transaction({
                "connectorId": 1,
                "idTag": "UNKNOWN-BAD-TAG",
                "meterStart": 0,
                "timestamp": "2026-12-20T00:00:00Z",
            })
        )
        assert res["idTagInfo"]["status"] == "Invalid"
        assert res["transactionId"] == 0
        start_tx_mock.assert_not_awaited()


def test_boot_notification_never_auto_registers_unknown_charger():
    event_bus = MagicMock()
    event_bus.publish = AsyncMock()
    handler = ChargePointHandler("CP-UNKNOWN-99", event_bus)

    fake_conn = AsyncMock()
    fake_conn.execute = AsyncMock(return_value="UPDATE 0")

    class _Ctx:
        async def __aenter__(self):
            return fake_conn

        async def __aexit__(self, *_args):
            return False

    with patch("ocpp16.handler.db.write", return_value=_Ctx()):
        res = asyncio.run(
            handler._on_boot_notification({
                "chargePointVendor": "Acme",
                "chargePointModel": "RogueX",
            })
        )
        assert res["status"] == "Rejected"
        sql_sent = fake_conn.execute.call_args.args[0]
        assert "INSERT INTO" not in sql_sent.upper()
