"""
OCPP WebSocket Authentication & Authorization Helpers (G-04).

Enforces HTTP Basic auth (Authorization: Basic base64(chargerId:secret))
against Argon2id / scrypt PHC hashes stored in charging_stations.ocpp_secret_hash.
Opt-out for lab environments requires OCPP_ALLOW_UNAUTHENTICATED=true explicitly.
"""
import base64
import hashlib
import hmac
import logging
import os
import re
import time
from typing import Awaitable, Callable

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
try:
    from argon2.exceptions import InvalidHashError as _InvalidHashError
except ImportError:  # argon2-cffi < 23.1
    from argon2.exceptions import InvalidHash as _InvalidHashError

logger = logging.getLogger(__name__)

_argon2_hasher = PasswordHasher()
_log_last_seen: dict[str, float] = {}
_LOG_WINDOW_SEC = 60.0
_MAX_LOG_KEYS = 2048

LookupFn = Callable[[str], Awaitable[str | None]]


def is_unauthenticated_allowed() -> bool:
    """Return True only if OCPP_ALLOW_UNAUTHENTICATED is explicitly enabled."""
    return os.getenv("OCPP_ALLOW_UNAUTHENTICATED", "false").strip().lower() in ("true", "1", "yes")


def _rate_limited_warn(key: str, message: str) -> None:
    now = time.monotonic()
    last = _log_last_seen.get(key, 0.0)
    if now - last < _LOG_WINDOW_SEC:
        return
    if len(_log_last_seen) >= _MAX_LOG_KEYS:
        oldest = next(iter(_log_last_seen))
        _log_last_seen.pop(oldest, None)
    _log_last_seen[key] = now
    logger.warning(message)


def parse_basic_auth(header_value: str | None) -> tuple[str, str] | None:
    """Parse HTTP Basic Authorization header into (username, password)."""
    if not header_value or not isinstance(header_value, str):
        return None
    parts = header_value.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "basic":
        return None
    try:
        decoded = base64.b64decode(parts[1].strip(), validate=True).decode("utf-8")
    except Exception:
        return None
    if ":" not in decoded:
        return None
    user, password = decoded.split(":", 1)
    if not user or not password:
        return None
    return user, password


def _b64_nopad_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.b64decode(value + padding)


def verify_secret(secret: str, stored_hash: str) -> bool:
    """Constant-time verification against PHC $argon2id$ or $scrypt$ hashes."""
    if not secret or not stored_hash or not stored_hash.startswith("$"):
        return False
    try:
        if stored_hash.startswith("$argon2id$"):
            return _argon2_hasher.verify(stored_hash, secret)

        parts = stored_hash.split("$")
        if len(parts) == 5 and parts[1] == "scrypt":
            params = parts[2]
            n_match = re.search(r"N=(\d+)", params)
            r_match = re.search(r"r=(\d+)", params)
            p_match = re.search(r"p=(\d+)", params)
            if not n_match or not r_match or not p_match:
                return False
            salt = _b64_nopad_decode(parts[3])
            expected = _b64_nopad_decode(parts[4])
            if not expected:
                return False
            derived = hashlib.scrypt(
                secret.encode("utf-8"),
                salt=salt,
                n=int(n_match.group(1)),
                r=int(r_match.group(1)),
                p=int(p_match.group(1)),
                dklen=len(expected),
            )
            return hmac.compare_digest(derived, expected)
    except (VerifyMismatchError, _InvalidHashError):
        return False
    except Exception:
        return False
    return False


_TENANT_SCHEMA_RE = re.compile(r"tenant_[a-z0-9_]{2,56}")


def _extract_bool_flag(row: object) -> bool:
    if row is None:
        return False
    if isinstance(row, (tuple, list)):
        return bool(row[0]) if row else False
    if hasattr(row, "get"):
        if "has_rows" in row:
            return bool(row["has_rows"])
        return bool(next(iter(row.values()), False))
    try:
        return bool(row["has_rows"])
    except Exception:
        try:
            return bool(row[0])
        except Exception:
            return False


async def lookup_charger_secret_hash(cp_id: str) -> str | None:
    """Look up commissioned charger's secret hash from Postgres."""
    from state.postgres import db

    tenant_schema = os.getenv("TENANT_SCHEMA", "").strip()
    if tenant_schema and not _TENANT_SCHEMA_RE.fullmatch(tenant_schema):
        _rate_limited_warn("badschema", f"OCPP auth rejected: invalid TENANT_SCHEMA '{tenant_schema}'")
        return None

    async with db.read() as conn:
        if tenant_schema:
            try:
                in_tenant = await conn.fetchrow(
                    f'SELECT 1 FROM "{tenant_schema}".charging_stations WHERE ocpp_connection_name = $1 LIMIT 1',
                    cp_id,
                )
                if not in_tenant:
                    exists_row = await conn.fetchrow(
                        f'SELECT EXISTS(SELECT 1 FROM "{tenant_schema}".charging_stations) AS has_rows'
                    )
                    if _extract_bool_flag(exists_row):
                        return None
            except Exception as exc:
                logger.debug(f"Tenant schema charger check skipped for '{tenant_schema}': {exc}")

        try:
            row = await conn.fetchrow(
                "SELECT ocpp_secret_hash FROM public.charging_stations WHERE ocpp_connection_name = $1 LIMIT 1",
                cp_id,
            )
            if row and row["ocpp_secret_hash"]:
                return str(row["ocpp_secret_hash"])
        except Exception:
            pass
        # Fallback if core-only deployment or tenant_role_* reads hashes directly from ocpp.charge_points
        try:
            row2 = await conn.fetchrow(
                "SELECT ocpp_secret_hash FROM ocpp.charge_points WHERE id = $1 LIMIT 1",
                cp_id,
            )
            if row2 and row2["ocpp_secret_hash"]:
                return str(row2["ocpp_secret_hash"])
        except Exception:
            return None
    return None


def extract_cp_id_from_path(path: str) -> str:
    cleaned = (path or "").split("?", 1)[0].strip("/")
    return cleaned.split("/")[-1] if cleaned else ""


async def check_handshake_auth(
    path: str,
    auth_header: str | None,
    remote_ip: str = "unknown",
    lookup_fn: LookupFn | None = None,
) -> tuple[bool, str]:
    """
    Validate an incoming OCPP WebSocket opening handshake.
    Returns (allowed, reason).
    """
    cp_id = extract_cp_id_from_path(path)
    if not cp_id:
        _rate_limited_warn(f"empty:{remote_ip}", f"OCPP auth rejected: missing charge point id from {remote_ip}")
        return False, "Missing charge point id"

    if is_unauthenticated_allowed() and not auth_header:
        return True, "unauthenticated-allowed"

    creds = parse_basic_auth(auth_header)
    if creds is None:
        _rate_limited_warn(f"nohdr:{remote_ip}:{cp_id}", f"OCPP auth rejected for '{cp_id}' from {remote_ip}: missing/malformed Basic auth")
        return False, "Missing or malformed Authorization header"

    user, secret = creds
    if not hmac.compare_digest(user, cp_id):
        _rate_limited_warn(f"mismatch:{remote_ip}:{cp_id}", f"OCPP auth rejected for '{cp_id}' from {remote_ip}: Basic auth username mismatch")
        return False, "Invalid credentials"

    resolver = lookup_fn or lookup_charger_secret_hash
    try:
        stored_hash = await resolver(cp_id)
    except Exception as exc:
        _rate_limited_warn(f"dberr:{cp_id}", f"OCPP auth lookup failed for '{cp_id}': {exc}")
        return False, "Authentication backend unavailable"

    if not stored_hash or not verify_secret(secret, stored_hash):
        _rate_limited_warn(f"badsec:{remote_ip}:{cp_id}", f"OCPP auth rejected for '{cp_id}' from {remote_ip}: unknown charger or invalid secret")
        return False, "Invalid credentials"

    return True, "ok"


async def process_ocpp_request(connection, request, lookup_fn: LookupFn | None = None):
    """websockets>=14 process_request hook enforcing HTTP 401 on failed auth."""
    auth_header = request.headers.get("Authorization") if request and request.headers else None
    remote = getattr(connection, "remote_address", None)
    remote_ip = str(remote[0]) if isinstance(remote, tuple) and remote else "unknown"
    path = request.path if request else ""

    allowed, _reason = await check_handshake_auth(path, auth_header, remote_ip=remote_ip, lookup_fn=lookup_fn)
    if allowed:
        return None

    resp = connection.respond(401, "Unauthorized\n")
    resp.headers["WWW-Authenticate"] = 'Basic realm="OCPP"'
    return resp
