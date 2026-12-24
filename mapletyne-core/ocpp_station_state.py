"""Keep tenant/public charging_stations.is_online aligned with the OCPP socket."""
from __future__ import annotations

import logging
import os
import re

from state.postgres import db

logger = logging.getLogger(__name__)
_TENANT_SCHEMA_RE = re.compile(r"tenant_[a-z0-9_]{2,56}")


async def sync_station_online(cp_id: str, online: bool) -> None:
    schema = os.getenv("TENANT_SCHEMA", "").strip()
    status = "online" if online else "offline"
    try:
        async with db.write() as conn:
            if schema:
                if not _TENANT_SCHEMA_RE.fullmatch(schema):
                    logger.warning("Skipping charging_stations online sync: invalid TENANT_SCHEMA")
                    return
                await conn.execute(
                    f'UPDATE "{schema}".charging_stations '
                    "SET is_online = $2, status = $3, updated_at = NOW() "
                    "WHERE ocpp_connection_name = $1",
                    cp_id,
                    online,
                    status,
                )
            else:
                await conn.execute(
                    "UPDATE charging_stations "
                    "SET is_online = $2, status = $3, updated_at = NOW() "
                    "WHERE ocpp_connection_name = $1",
                    cp_id,
                    online,
                    status,
                )
    except Exception as exc:
        logger.warning("charging_stations online sync failed for %s: %s", cp_id, exc)
