"""
Event Stream API — SSE + webhook endpoints.

The live data feed for all consumers:
- Charge App: connector status, session progress
- Client Portal: their sessions, their chargers
- CPO Admin: full firehose
- External systems: webhooks
"""
import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator, Callable

import jwt
from datetime import timedelta
from fastapi import APIRouter, Depends, Query, Request, HTTPException
from api.api_key_auth import management_auth, require_site_operator, require_admin
from api.admin_auth import JWT_SECRET, JWT_ALGO
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from events.bus import EventBus
from events.types import Event, EventType
from state.postgres import db

logger = logging.getLogger(__name__)
router = APIRouter()

# Module-level event bus reference (set during startup)
_event_bus: EventBus | None = None


def set_event_bus(bus: EventBus):
    global _event_bus
    _event_bus = bus


def get_event_bus() -> EventBus:
    assert _event_bus is not None, "Event bus not initialized"
    return _event_bus


# ── SSE Live Stream ──────────────────────────────────────────────────────

SSE_TICKET_TTL_SECONDS = 60
DEFAULT_SSE_HEARTBEAT_SECONDS = 25.0
SSE_HEARTBEAT_SECONDS = float(
    os.environ.get("SSE_HEARTBEAT_SECONDS", str(DEFAULT_SSE_HEARTBEAT_SECONDS))
)


def _resolve_heartbeat_seconds(heartbeat_seconds: float | None = None) -> float:
    if heartbeat_seconds is not None:
        return max(0.01, float(heartbeat_seconds))
    env_val = os.environ.get("SSE_HEARTBEAT_SECONDS")
    if env_val is not None:
        return max(0.01, float(env_val))
    return max(0.01, float(SSE_HEARTBEAT_SECONDS))


async def _stream_with_heartbeat(
    request: Request,
    group: str,
    consumer: str = "sse",
    types: set[EventType] | None = None,
    charge_points: set[str] | None = None,
    sites: set[str] | None = None,
    batch_size: int = 10,
    heartbeat_seconds: float | None = None,
    event_filter: Callable[[Event], bool] | None = None,
) -> AsyncGenerator[str, None]:
    bus = get_event_bus()
    hb = _resolve_heartbeat_seconds(heartbeat_seconds)
    # Keep Redis XREADGROUP block <= 25000ms so idle streams emit `: ping` before Cloudflare's 100s timeout
    block_ms = min(25000, max(50, int(hb * 1000)))
    # Each SSE connection gets its own ephemeral group starting from $ (no replay)
    await bus.ensure_group(group, start_id="$")

    queue: asyncio.Queue[Event | object] = asyncio.Queue()
    _done = object()

    async def _pump() -> None:
        try:
            async for event in bus.consume(
                group=group,
                consumer=consumer,
                types=types,
                charge_points=charge_points,
                sites=sites,
                batch_size=batch_size,
                block_ms=block_ms,
            ):
                if event_filter is None or event_filter(event):
                    await queue.put(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("SSE event pump error for group %s: %s", group, exc, exc_info=True)
        finally:
            await queue.put(_done)

    pump_task = asyncio.create_task(_pump())
    try:
        while True:
            if await request.is_disconnected():
                break
            try:
                item = await asyncio.wait_for(queue.get(), timeout=hb)
            except asyncio.TimeoutError:
                if await request.is_disconnected():
                    break
                yield ": ping\n\n"
                continue

            if item is _done:
                break

            if await request.is_disconnected():
                break

            event = item  # type: ignore[assignment]
            yield f"event: {event.type.value}\ndata: {event.to_json()}\nid: {event.event_id}\n\n"
    except asyncio.CancelledError:
        pass
    finally:
        pump_task.cancel()
        try:
            await pump_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
        # Clean up ephemeral group on disconnect
        try:
            await bus._redis.xgroup_destroy(bus.stream_name, group)
        except Exception:
            pass


@router.post("/ticket", dependencies=[Depends(management_auth)])
async def issue_stream_ticket():
    """Issue a short-lived, stream-scoped ticket (EventSource cannot send auth headers)."""
    now = datetime.now(timezone.utc)
    ticket = jwt.encode(
        {"scope": "events:stream", "iat": now, "exp": now + timedelta(seconds=SSE_TICKET_TTL_SECONDS)},
        JWT_SECRET,
        algorithm=JWT_ALGO,
    )
    return {"ticket": ticket, "expires_in": SSE_TICKET_TTL_SECONDS}


def _require_stream_ticket(ticket: str | None) -> None:
    try:
        claims = jwt.decode(ticket or "", JWT_SECRET, algorithms=[JWT_ALGO])
        if claims.get("scope") != "events:stream":
            raise ValueError("wrong scope")
    except Exception:
        raise HTTPException(status_code=401, detail="Valid stream ticket required")


@router.get("/stream")
async def event_stream(
    request: Request,
    types: str = Query(None, description="Comma-separated event types: session,charger,auth,pki"),
    chargers: str = Query(None, description="Comma-separated charge point IDs"),
    sites: str = Query(None, description="Comma-separated site IDs"),
    since: str = Query(None, description="Replay from timestamp (ISO or Redis stream ID)"),
    ticket: str = Query(None, description="Short-lived ticket from POST /events/ticket"),
):
    """
    Server-Sent Events stream — filtered live events.
    
    Consumers subscribe to exactly what they need:
    - Charge App:  ?types=charger.status,session.start,session.meter,session.stop
    - Portal:      ?types=session&chargers=CP001,CP002
    - Admin:       (no filters = full firehose)
    - EMS:         ?types=session.meter,charger.status,charger.online,charger.offline
    """
    _require_stream_ticket(ticket)

    # Parse filters
    type_filter = None
    if types:
        type_filter = set()
        for t in types.split(","):
            t = t.strip()
            # Allow partial matches: "session" matches session.start, session.meter, etc.
            for et in EventType:
                if et.value == t or et.value.startswith(t + "."):
                    type_filter.add(et)

    charger_filter = set(c.strip() for c in chargers.split(",")) if chargers else None
    site_filter = set(s.strip() for s in sites.split(",")) if sites else None

    # Each SSE connection gets its own ephemeral group starting from $ (no replay)
    group = f"sse-stream-{uuid.uuid4().hex[:8]}"

    return StreamingResponse(
        _stream_with_heartbeat(
            request=request,
            group=group,
            consumer="sse",
            types=type_filter,
            charge_points=charger_filter,
            sites=site_filter,
            batch_size=10,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # nginx: don't buffer SSE
        },
    )


# ── Event History ────────────────────────────────────────────────────────

@router.get("/history", dependencies=[Depends(require_site_operator)])
async def event_history(
    since: str = Query("-", description="Start (Redis stream ID or '-')"),
    until: str = Query("+", description="End (Redis stream ID or '+')"),
    count: int = Query(100, ge=1, le=1000),
    limit: int = Query(None, ge=1, le=1000, description="Alias for count"),
    charge_point: str = Query(None, description="Filter by charge point ID"),
    types: str = Query(None, description="Comma-separated event types to filter"),
):
    """Query historical events from the stream.

    Supports filtering by charge_point and event types. Both `count` and `limit`
    are accepted (limit takes precedence when provided).
    """
    bus = get_event_bus()
    effective_count = limit if limit is not None else count
    events = await bus.history(since=since, until=until, count=effective_count)

    # Post-filter by charge_point
    if charge_point:
        events = [e for e in events if e.charge_point == charge_point]

    # Post-filter by event types
    if types:
        requested = set(t.strip() for t in types.split(","))
        filtered = []
        for e in events:
            for t in requested:
                if e.type.value == t or e.type.value.startswith(t + "."):
                    filtered.append(e)
                    break
        events = filtered

    return {
        "events": [e.to_dict() for e in events],
        "count": len(events),
    }


# ── Stream Info ──────────────────────────────────────────────────────────

@router.get("/info", dependencies=[Depends(require_site_operator)])
async def stream_info():
    """Event bus health — stream length, consumer groups, lag."""
    bus = get_event_bus()
    return await bus.info()


# ── Single Resource Live Streams ─────────────────────────────────────────

@router.get("/chargers/{cp_id}/live", dependencies=[Depends(require_site_operator)])
async def charger_live(cp_id: str, request: Request):
    """Live SSE stream for a single charger — only new events, no history replay."""
    group = f"sse-cp-{cp_id}-{uuid.uuid4().hex[:8]}"
    return StreamingResponse(
        _stream_with_heartbeat(
            request=request,
            group=group,
            consumer="sse",
            charge_points={cp_id},
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.get("/sessions/{session_id}/live")
async def session_live(session_id: str, request: Request):
    """Live SSE stream for a single session — only new events, no history replay."""
    group = f"sse-sess-{uuid.uuid4().hex[:8]}"
    return StreamingResponse(
        _stream_with_heartbeat(
            request=request,
            group=group,
            consumer="sse",
            types={EventType.SESSION_METER, EventType.SESSION_STOP, EventType.SESSION_CDR},
            event_filter=lambda event: event.session_id == session_id,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ── Webhooks ─────────────────────────────────────────────────────────────

class WebhookCreate(BaseModel):
    url: str
    events: list[str]     # e.g., ["session.start", "session.stop"]
    secret: str = ""       # optional: HMAC signing key


class WebhookResponse(BaseModel):
    id: str
    url: str
    events: list[str]
    created_at: str


@router.post("/webhooks", dependencies=[Depends(require_admin)])
async def create_webhook(webhook: WebhookCreate):
    """Register a webhook endpoint for event delivery."""
    async with db.write() as conn:
        row = await conn.fetchrow("""
            INSERT INTO ocpp.webhook_subscriptions (url, events, secret)
            VALUES ($1, $2, $3)
            RETURNING id::text AS id
        """, webhook.url, webhook.events, webhook.secret)

    webhook_id = row["id"]
    logger.info(f"Webhook registered: {webhook_id} → {webhook.url} events={webhook.events}")
    return {
        "id": webhook_id,
        "url": webhook.url,
        "events": webhook.events,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }


@router.delete("/webhooks/{webhook_id}", dependencies=[Depends(require_admin)])
async def delete_webhook(webhook_id: str):
    """Remove a webhook."""
    async with db.write() as conn:
        result = await conn.execute(
            "DELETE FROM ocpp.webhook_subscriptions WHERE id = $1::uuid", webhook_id
        )
    if result == "DELETE 0":
        raise HTTPException(404, "Webhook not found")
    return {"status": "deleted", "id": webhook_id}
