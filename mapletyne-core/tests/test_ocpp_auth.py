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


def test_lookup_charger_secret_hash_permission_denied_fallback_and_tenant_isolation(monkeypatch):
    from contextlib import asynccontextmanager
    import state.postgres as pg_mod

    ph = PasswordHasher()
    hash_own = ph.hash("tenant-secret-1")
    hash_foreign = ph.hash("foreign-secret-2")
    charge_points = {
        "CP-TENANT-01": hash_own,
        "CP-FOREIGN-02": hash_foreign,
    }
    tenant_stations = {
        "tenant_acme": {"CP-TENANT-01"},
        "tenant_empty": set(),
    }

    class _FakeTenantConn:
        def __init__(self):
            self.queries: list[str] = []

        async def fetchrow(self, sql, *args):
            self.queries.append(sql)
            if "public.charging_stations" in sql:
                raise PermissionError("permission denied for table charging_stations")
            if ".charging_stations" in sql:
                schema = sql.split('"')[1]
                rows = tenant_stations.get(schema, set())
                if "EXISTS(" in sql:
                    return {"has_rows": len(rows) > 0}
                cp_id = args[0]
                return {"?column?": 1} if cp_id in rows else None
            if "ocpp.charge_points" in sql:
                cp_id = args[0]
                h = charge_points.get(cp_id)
                return {"ocpp_secret_hash": h} if h else None
            return None

    fake_conn = _FakeTenantConn()

    @asynccontextmanager
    async def fake_read():
        yield fake_conn

    with patch.object(pg_mod.db, "read", fake_read):
        # 1. Without TENANT_SCHEMA: public.charging_stations permission denied falls through to ocpp.charge_points
        monkeypatch.delenv("TENANT_SCHEMA", raising=False)
        assert asyncio.run(ocpp_auth.lookup_charger_secret_hash("CP-TENANT-01")) == hash_own

        # 2. With populated TENANT_SCHEMA: own charger allowed, foreign charger blocked even if in ocpp.charge_points
        monkeypatch.setenv("TENANT_SCHEMA", "tenant_acme")
        assert asyncio.run(ocpp_auth.lookup_charger_secret_hash("CP-TENANT-01")) == hash_own
        assert asyncio.run(ocpp_auth.lookup_charger_secret_hash("CP-FOREIGN-02")) is None

        # 3. With empty TENANT_SCHEMA table: falls through cleanly for legacy pre-backfill tenants
        monkeypatch.setenv("TENANT_SCHEMA", "tenant_empty")
        assert asyncio.run(ocpp_auth.lookup_charger_secret_hash("CP-FOREIGN-02")) == hash_foreign

        # 4. Invalid TENANT_SCHEMA fails closed without executing SQL against the invalid identifier
        fake_conn.queries.clear()
        monkeypatch.setenv("TENANT_SCHEMA", "tenant_bad; DROP TABLE users")
        assert asyncio.run(ocpp_auth.lookup_charger_secret_hash("CP-TENANT-01")) is None
        assert fake_conn.queries == []


def test_start_transaction_uses_existing_sequence_without_create():
    """Tenant DB roles have USAGE on ocpp but not CREATE; StartTransaction must nextval only."""
    session_src = (CORE_DIR / "ocpp16" / "session.py").read_text(encoding="utf-8")
    schema_src = (CORE_DIR / "db" / "schema.sql").read_text(encoding="utf-8")
    assert "CREATE SEQUENCE" not in session_src
    assert "nextval('ocpp.transaction_id_seq')" in session_src
    assert "CREATE SEQUENCE IF NOT EXISTS ocpp.transaction_id_seq" in schema_src


def test_boot_and_disconnect_sync_charging_stations_online_flag():
    handler_src = (CORE_DIR / "ocpp16" / "handler.py").read_text(encoding="utf-8")
    helper_src = (CORE_DIR / "ocpp_station_state.py").read_text(encoding="utf-8")
    assert "sync_station_online(self.cp_id, True)" in handler_src
    assert "sync_station_online(self.cp_id, False)" in handler_src
    assert "charging_stations" in helper_src
    assert "is_online" in helper_src
