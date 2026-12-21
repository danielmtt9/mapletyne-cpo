"""Unit tests for SSE 25s `: ping` heartbeat keepalive (Check 3.2)."""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from starlette.requests import Request

os.environ.setdefault("JWT_SECRET", "test-secret-for-events-heartbeat-32ch")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from api import events as events_api  # noqa: E402
from events.bus import EventBus  # noqa: E402
from events.types import Event, EventType  # noqa: E402


def _make_request(disconnected_after: int | None = None) -> Request:
    calls = 0

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    req = Request({"type": "http", "method": "GET", "path": "/stream", "headers": []}, receive=receive)

    async def is_disconnected() -> bool:
        nonlocal calls
        calls += 1
        if disconnected_after is not None and calls > disconnected_after:
            return True
        return False

    req.is_disconnected = is_disconnected  # type: ignore[method-assign]
    return req


class _IdleEventBus:
    """Fake EventBus whose consume() stays idle (or yields scripted events) and records block_ms."""

    def __init__(self, scripted_events: list[tuple[float, Event]] | None = None):
        self.stream_name = "ocpp:events"
        self.consume_calls: list[dict] = []
        self.destroyed_groups: list[str] = []
        self._scripted = scripted_events or []
        self._redis = MagicMock()
        self._redis.xgroup_destroy = AsyncMock(side_effect=self._record_destroy)

    async def _record_destroy(self, stream_name: str, group: str) -> None:
        self.destroyed_groups.append(group)

    async def ensure_group(self, group: str, start_id: str = "0") -> None:
        return None

    async def consume(
        self,
        group: str,
        consumer: str,
        types=None,
        charge_points=None,
        sites=None,
        batch_size: int = 10,
        block_ms: int | None = None,
    ):
        self.consume_calls.append(
            {
                "group": group,
                "consumer": consumer,
                "types": types,
                "charge_points": charge_points,
                "sites": sites,
                "batch_size": batch_size,
                "block_ms": block_ms,
            }
        )
        for delay, event in self._scripted:
            await asyncio.sleep(delay)
            yield event
        # Stay idle like a real Redis XREADGROUP consumer loop
        while True:
            await asyncio.sleep(1.0)


def _issue_ticket() -> str:
    return jwt.encode({"scope": "events:stream"}, events_api.JWT_SECRET, algorithm=events_api.JWT_ALGO)


async def _collect_until(gen, predicate, timeout_s: float = 1.0) -> list[str]:
    chunks: list[str] = []

    async def _read():
        async for chunk in gen:
            text = chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk
            chunks.append(text)
            if predicate(chunks):
                break

    try:
        await asyncio.wait_for(_read(), timeout=timeout_s)
    finally:
        await gen.aclose()
    return chunks


def test_sse_heartbeat_default_is_25_seconds():
    assert events_api.SSE_HEARTBEAT_SECONDS == 25.0


def test_event_stream_emits_two_pings_when_idle(monkeypatch):
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.05")
    bus = _IdleEventBus()
    events_api.set_event_bus(bus)  # type: ignore[arg-type]

    req = _make_request()
    resp = asyncio.run(
        events_api.event_stream(
            request=req,
            types=None,
            chargers=None,
            sites=None,
            since=None,
            ticket=_issue_ticket(),
        )
    )
    assert resp.headers.get("X-Accel-Buffering") == "no"
    assert resp.headers.get("Cache-Control") == "no-cache"

    chunks = asyncio.run(
        _collect_until(
            resp.body_iterator,
            lambda items: sum(1 for c in items if c == ": ping\n\n") >= 2,
            timeout_s=1.0,
        )
    )
    pings = [c for c in chunks if c == ": ping\n\n"]
    assert len(pings) >= 2
    assert bus.consume_calls, "bus.consume should have been called"
    assert bus.consume_calls[0]["block_ms"] is not None
    assert bus.consume_calls[0]["block_ms"] <= 25000
    assert len(bus.destroyed_groups) == 1


def test_event_stream_delivers_events_after_idle_pings(monkeypatch):
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.05")
    sample_event = Event(
        type=EventType.CHARGER_STATUS,
        charge_point="CP-HEARTBEAT-01",
        data={"status": "Available"},
        event_id="evt-hb-1",
    )
    bus = _IdleEventBus(scripted_events=[(0.13, sample_event)])
    events_api.set_event_bus(bus)  # type: ignore[arg-type]

    req = _make_request()
    resp = asyncio.run(
        events_api.event_stream(
            request=req,
            types=None,
            chargers=None,
            sites=None,
            since=None,
            ticket=_issue_ticket(),
        )
    )
    chunks = asyncio.run(
        _collect_until(
            resp.body_iterator,
            lambda items: any("evt-hb-1" in c for c in items),
            timeout_s=1.5,
        )
    )
    pings = [c for c in chunks if c == ": ping\n\n"]
    joined = "".join(chunks)
    assert len(pings) >= 2
    assert "event: charger.status\n" in joined
    assert "id: evt-hb-1\n\n" in joined


def test_charger_live_and_session_live_emit_pings_when_idle(monkeypatch):
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.05")
    bus = _IdleEventBus()
    events_api.set_event_bus(bus)  # type: ignore[arg-type]

    cp_resp = asyncio.run(events_api.charger_live("CP-1", _make_request()))
    cp_chunks = asyncio.run(
        _collect_until(
            cp_resp.body_iterator,
            lambda items: sum(1 for c in items if c == ": ping\n\n") >= 2,
            timeout_s=1.0,
        )
    )
    assert sum(1 for c in cp_chunks if c == ": ping\n\n") >= 2

    sess_resp = asyncio.run(events_api.session_live("sess-1", _make_request()))
    sess_chunks = asyncio.run(
        _collect_until(
            sess_resp.body_iterator,
            lambda items: sum(1 for c in items if c == ": ping\n\n") >= 2,
            timeout_s=1.0,
        )
    )
    assert sum(1 for c in sess_chunks if c == ": ping\n\n") >= 2
    assert all(call["block_ms"] <= 25000 for call in bus.consume_calls)


def test_real_event_bus_idle_emits_pings_and_respects_block_ms(monkeypatch):
    monkeypatch.setenv("SSE_HEARTBEAT_SECONDS", "0.05")
    recorded_blocks: list[int] = []
    fake_redis = MagicMock()
    fake_redis.xgroup_create = AsyncMock(return_value=True)
    fake_redis.xgroup_destroy = AsyncMock(return_value=1)

    async def fake_xreadgroup(**kwargs):
        block = kwargs.get("block") or 0
        recorded_blocks.append(block)
        await asyncio.sleep(block / 1000.0)
        return []

    fake_redis.xreadgroup = AsyncMock(side_effect=fake_xreadgroup)
    bus = EventBus(redis_client=fake_redis)
    events_api.set_event_bus(bus)

    resp = asyncio.run(
        events_api.event_stream(
            request=_make_request(),
            types=None,
            chargers=None,
            sites=None,
            since=None,
            ticket=_issue_ticket(),
        )
    )
    chunks = asyncio.run(
        _collect_until(
            resp.body_iterator,
            lambda items: sum(1 for c in items if c == ": ping\n\n") >= 2,
            timeout_s=1.0,
        )
    )
    assert sum(1 for c in chunks if c == ": ping\n\n") >= 2
    assert recorded_blocks and all(b <= 25000 for b in recorded_blocks)
