"""Unit tests for tenant-scoped ID-tag validation (R-10 / N-01)."""
import asyncio
import os
import sys
from contextlib import asynccontextmanager
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from ocpp16 import handler as hmod  # noqa: E402


class _FakeConn:
    def __init__(self, tokens, charger_org):
        self.tokens = tokens
        self.charger_org = charger_org

    async def fetchrow(self, sql, *args):
        if "public.charging_stations" in sql:
            cp_id = args[0]
            org = self.charger_org.get(cp_id)
            return {"organization_id": org} if org else None
        if "ocpp.tokens" in sql:
            uid, org_id = args[0], args[1]
            for t in self.tokens:
                if t["uid"] == uid and t["organization_id"] == org_id:
                    return t
            return None
        return None

    async def execute(self, *args, **kwargs):
        return None


def _make_handler(cp_id):
    h = object.__new__(hmod.ChargePointHandler)
    h.cp_id = cp_id
    return h


def test_id_tag_accepted_for_same_org_and_rejected_cross_org_or_null():
    org_a = "11111111-1111-1111-1111-111111111111"
    org_b = "22222222-2222-2222-2222-222222222222"
    tokens = [
        {"id": "t1", "uid": "TAG-A", "organization_id": org_a, "status": "active",
         "valid_from": None, "valid_until": None, "group_id": None, "billing_method": "prepaid"},
        {"id": "t2", "uid": "TAG-NULL", "organization_id": None, "status": "active",
         "valid_from": None, "valid_until": None, "group_id": None, "billing_method": "prepaid"},
    ]
    charger_org = {"CP-A": org_a, "CP-B": org_b}
    conn = _FakeConn(tokens, charger_org)

    @asynccontextmanager
    async def fake_read():
        yield conn

    @asynccontextmanager
    async def fake_write():
        yield conn

    with patch.object(hmod.db, "read", fake_read), patch.object(hmod.db, "write", fake_write):
        s_a, _ = asyncio.run(_make_handler("CP-A")._validate_id_tag("TAG-A"))
        s_b, _ = asyncio.run(_make_handler("CP-B")._validate_id_tag("TAG-A"))
        s_null, _ = asyncio.run(_make_handler("CP-A")._validate_id_tag("TAG-NULL"))

    assert s_a == "Accepted"
    assert s_b == "Invalid"
    assert s_null == "Invalid"
