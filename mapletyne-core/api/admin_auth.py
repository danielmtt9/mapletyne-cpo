"""
Admin Authentication — Keycloak 26 OIDC, Dual-Channel JWT & Two-Step Registration.

Supports:
- Keycloak Direct Access Grant authentication (/protocol/openid-connect/token)
- Two-Step Self-Registration with SMTP 6-digit email OTP verification
- Transparent RS256 token verification against Keycloak JWKS
- Local bcrypt fallback authentication against ocpp.users
- Automated user profile synchronization
- Refresh token rotation
"""
import logging
import os
import json
import secrets
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any

import bcrypt
import httpx
import jwt
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel

from state.postgres import db
from state.redis import redis_state
from config import config
from utils import send_email
from auth.keycloak_client import (
    authenticate_direct_grant,
    refresh_access_token,
    verify_keycloak_token,
    create_keycloak_user,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/admin/auth", tags=["Admin Auth"])

# ── Local JWT Config (Fallback) ──────────────────────────────────────────
JWT_SECRET = os.getenv("JWT_SECRET") or config.api.api_key
if not JWT_SECRET:
    raise RuntimeError("JWT_SECRET (or API_KEY) must be set; refusing to start with a default signing secret")
JWT_ALGO = "HS256"
JWT_TTL_HOURS = 1  # short-lived local fallback tokens


def _create_local_token(user_id: int, email: str, role: str) -> str:
    """Create a signed local JWT for fallback sessions without elevating scoped operators."""
    now = datetime.now(timezone.utc)
    norm_role = (role or "cpo-operator").strip().lower()
    token_roles = ["superadmin", "cpo-admin"] if norm_role == "superadmin" else [norm_role]
    return jwt.encode(
        {
            "sub": str(user_id),
            "email": email,
            "role": norm_role,
            "roles": token_roles,
            "iat": now,
            "exp": now + timedelta(hours=JWT_TTL_HOURS),
        },
        JWT_SECRET,
        algorithm=JWT_ALGO,
    )


def verify_token(token: str) -> dict:
    """Decode and validate a JWT (Keycloak RS256 or Local HS256)."""
    if not token:
        raise HTTPException(status_code=401, detail="Missing session token")

    # 1. Try Keycloak RS256 verification
    try:
        unverified_header = jwt.get_unverified_header(token)
        if unverified_header.get("alg") == "RS256":
            return verify_keycloak_token(token)
    except Exception as e:
        logger.debug(f"RS256 check skipped: {e}")

    # 2. Try Local HS256 verification
    try:
        claims = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
        if "role" in claims and "roles" not in claims:
            claims["roles"] = [claims["role"]]
        return claims
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Session expired — please log in again")
    except Exception:
        pass

    # 3. Final attempt with Keycloak in case alg was not extracted
    try:
        return verify_keycloak_token(token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid session token")


# ── Models ───────────────────────────────────────────────────────────────

class LoginRequest(BaseModel):
    email: Optional[str] = None
    username: Optional[str] = None
    password: str


class RefreshRequest(BaseModel):
    refresh_token: str


class LoginResponse(BaseModel):
    token: str
    access_token: Optional[str] = None
    refresh_token: Optional[str] = None
    expires_in: Optional[int] = 3600
    user: dict


class UserProfile(BaseModel):
    id: Optional[int] = None
    sub: Optional[str] = None
    email: str
    name: str
    role: str
    roles: List[str] = []


class RegisterInitiateRequest(BaseModel):
    name: str
    email: str
    password: str
    role: str = "driver"  # "driver", "site-operator", "fleet-manager"
    phone: Optional[str] = None
    company: Optional[str] = None


class RegisterVerifyRequest(BaseModel):
    email: str
    code: str


class RegisterResendRequest(BaseModel):
    email: str


# ── Endpoints ────────────────────────────────────────────────────────────

@router.post("/login")
async def login(body: LoginRequest):
    """Authenticate user via Keycloak Direct Grant (with local DB fallback)."""
    raw_email = body.email or body.username or ""
    email = raw_email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Invalid email address")
    password = body.password.strip()
    if not password:
        raise HTTPException(status_code=400, detail="Password is required")

    # 1. Attempt Keycloak Direct Access Grant
    try:
        kc_tokens = await authenticate_direct_grant(email, password)
        access_token = kc_tokens.get("access_token")
        refresh_token = kc_tokens.get("refresh_token")
        claims = verify_keycloak_token(access_token)

        # Enforce CPO portal access boundary: require SUPERADMIN or explicit CPO entitlement
        role_name = claims.get("platform_role") or claims.get("role", "user")
        if isinstance(role_name, list):
            role_name = role_name[0] if role_name else "user"
        realm_roles = [str(r).lower() for r in (claims.get("roles") or claims.get("realm_access", {}).get("roles", []) or [role_name])]
        client_cpo_roles = (
            claims.get("resource_access", {}).get("app-cpo", {}).get("roles", [])
            if isinstance(claims.get("resource_access"), dict)
            else []
        )
        allowed_apps_attr = claims.get("allowed_apps") or []
        is_superadmin = "superadmin" in realm_roles or str(role_name).lower() == "superadmin"
        has_cpo_entitlement = (
            is_superadmin
            or "app:cpo" in client_cpo_roles
            or "cpo" in allowed_apps_attr
            or "cpo-admin" in realm_roles
        )
        if not has_cpo_entitlement:
            raise HTTPException(
                status_code=403,
                detail="This account does not have CPO Portal access.",
            )
        effective_cpo_role = "superadmin" if is_superadmin else "cpo-operator"
        user_name = claims.get("name") or email.split("@")[0].capitalize()
        user_id = 1
        try:
            async with db.write() as conn:
                row = await conn.fetchrow("SELECT id FROM ocpp.users WHERE email = $1", email)
                if row:
                    user_id = row["id"]
                    await conn.execute(
                        "UPDATE ocpp.users SET name = $1, role = $2 WHERE id = $3",
                        user_name, effective_cpo_role, user_id
                    )
                else:
                    new_row = await conn.fetchrow(
                        """
                        INSERT INTO ocpp.users (email, name, role, password_hash)
                        VALUES ($1, $2, $3, '')
                        RETURNING id
                        """,
                        email, user_name, effective_cpo_role
                    )
                    if new_row:
                        user_id = new_row["id"]
        except Exception as sync_err:
            logger.warning(f"Failed to sync Keycloak user to ocpp.users: {sync_err}")

        logger.info(f"Keycloak authentication successful for {email} (role: {effective_cpo_role})")
        return LoginResponse(
            token=access_token,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=kc_tokens.get("expires_in", 3600),
            user={
                "id": user_id,
                "email": email,
                "name": user_name,
                "role": effective_cpo_role,
                "roles": claims.get("roles", [effective_cpo_role]),
            },
        )
    except HTTPException:
        raise
    except Exception as kc_err:
        logger.warning(f"Keycloak auth unavailable or rejected ({kc_err}), checking Control Plane SSO bridge...")

    # 2. Unified Control Plane Bridge Fallback (/api/v1/auth/verify-app-login)
    control_plane_url = os.getenv("CONTROL_PLANE_API_URL", "").strip().rstrip("/")
    mgmt_key = os.getenv("MANAGEMENT_API_KEY") or config.api.api_key or ""
    if control_plane_url and mgmt_key:
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                bridge_resp = await client.post(
                    f"{control_plane_url}/api/v1/auth/verify-app-login",
                    headers={"X-API-Key": mgmt_key, "Content-Type": "application/json"},
                    json={"email": email, "password": body.password, "app": "cpo"},
                )
            if bridge_resp.status_code in (401, 403):
                err_detail = bridge_resp.json().get("message", "Invalid credentials or insufficient CPO Portal access.")
                raise HTTPException(status_code=bridge_resp.status_code, detail=err_detail)
            if bridge_resp.status_code == 200:
                cp_user = bridge_resp.json().get("user") or {}
                cp_role = str(cp_user.get("role") or "cpo-operator")
                user_name = cp_user.get("name") or email.split("@")[0].capitalize()
                cpo_role = "superadmin" if cp_role.upper() == "SUPERADMIN" else "cpo-operator"
                user_id = 1
                try:
                    async with db.write() as conn:
                        row = await conn.fetchrow("SELECT id FROM ocpp.users WHERE email = $1", email)
                        if row:
                            user_id = row["id"]
                            await conn.execute(
                                "UPDATE ocpp.users SET name = $1, role = $2 WHERE id = $3",
                                user_name, cpo_role, user_id
                            )
                        else:
                            new_row = await conn.fetchrow(
                                "INSERT INTO ocpp.users (email, name, role, password_hash) VALUES ($1, $2, $3, '') RETURNING id",
                                email, user_name, cpo_role
                            )
                            if new_row:
                                user_id = new_row["id"]
                except Exception as sync_err:
                    logger.warning(f"CPO user sync notice: {sync_err}")
                token = _create_local_token(user_id, email, cpo_role)
                return LoginResponse(
                    token=token,
                    access_token=token,
                    expires_in=JWT_TTL_HOURS * 3600,
                    user={
                        "id": user_id,
                        "email": email,
                        "name": user_name,
                        "role": cp_role,
                        "roles": [cp_role, cpo_role],
                    },
                )
        except HTTPException:
            raise
        except Exception as cp_err:
            logger.warning(f"Control plane bridge fallback notice: {cp_err}")

    # 3. Local Database Fallback (bcrypt against ocpp.users)
    async with db.read() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, name, role, password_hash FROM ocpp.users WHERE email = $1",
            email,
        )

    if not row:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    password_hash = row["password_hash"]
    valid = False
    if password_hash:
        try:
            if bcrypt.checkpw(password.encode(), password_hash.encode()) or bcrypt.checkpw(body.password.encode(), password_hash.encode()):
                valid = True
        except Exception:
            pass

    if not valid:
        raise HTTPException(status_code=401, detail="Invalid email or password")

    local_role = str(row["role"] or "").lower()
    if local_role in ("driver", "ev_driver"):
        raise HTTPException(
            status_code=403,
            detail="Driver accounts cannot access the CPO operator portal.",
        )

    token = _create_local_token(row["id"], row["email"], row["role"])
    logger.info(f"Local admin login fallback: email={email} role={row['role']}")

    return LoginResponse(
        token=token,
        access_token=token,
        expires_in=JWT_TTL_HOURS * 3600,
        user={
            "id": row["id"],
            "email": row["email"],
            "name": row["name"],
            "role": row["role"],
            "roles": [f"cpo-{row['role']}", row["role"]],
        },
    )


@router.post("/sso-exchange")
async def sso_exchange(request: Request):
    """Exchange either a Control Plane httpOnly session cookie (mtt_sid) or a
    Keycloak RS256 Bearer access token for a CPO Portal token."""
    auth_header = request.headers.get("authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        bearer_token = auth_header.split(" ", 1)[1].strip()
        if not bearer_token:
            raise HTTPException(status_code=401, detail="Empty bearer token.")
        try:
            claims = verify_keycloak_token(bearer_token)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc))

        email = str(claims.get("email") or claims.get("preferred_username") or "").strip().lower()
        if not email:
            raise HTTPException(status_code=401, detail="Keycloak token missing email claim.")

        platform_role_raw = claims.get("platform_role")
        platform_role_val = (
            platform_role_raw[0]
            if isinstance(platform_role_raw, list) and platform_role_raw
            else platform_role_raw
        )
        cp_role = str(platform_role_val or claims.get("role") or "PLATFORM_SRE").upper()
        roles_lower = {str(r).lower() for r in (claims.get("roles") or [])}
        raw_apps = claims.get("allowed_apps") or []
        allowed_apps = [str(a).lower() for a in (raw_apps if isinstance(raw_apps, list) else [raw_apps])]
        is_superadmin = cp_role == "SUPERADMIN" or str(claims.get("role") or "").lower() == "superadmin"
        has_cpo_access = is_superadmin or "cpo" in allowed_apps or "app:cpo" in roles_lower or "cpo-admin" in roles_lower
        if not has_cpo_access:
            raise HTTPException(status_code=403, detail="Account does not have CPO Portal access.")

        user_name = str(claims.get("name") or email.split("@")[0].capitalize())
    else:
        control_plane_url = os.getenv("CONTROL_PLANE_API_URL", "http://mttflex-app:8090").strip().rstrip("/")
        cookie_header = request.headers.get("cookie", "")
        if not cookie_header or "mtt_sid=" not in cookie_header:
            raise HTTPException(status_code=401, detail="No active unified session.")

        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                sess_resp = await client.get(
                    f"{control_plane_url}/api/v1/auth/session",
                    headers={"Cookie": cookie_header},
                )
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Unified session verification unavailable: {exc}")

        if sess_resp.status_code != 200:
            raise HTTPException(status_code=401, detail="Unified session expired.")

        payload = sess_resp.json()
        cp_user = payload.get("user") or {}
        email = str(cp_user.get("email") or "").strip().lower()
        is_authed = payload.get("authenticated") is True or payload.get("status") == "success"
        if not is_authed or not email:
            raise HTTPException(status_code=401, detail="Unified session not authenticated.")

        cp_role = str(cp_user.get("role") or "PLATFORM_SRE").upper()
        allowed_apps = [str(a).lower() for a in (cp_user.get("allowedApps") or [])]
        is_superadmin = cp_role == "SUPERADMIN"
        if not is_superadmin and "cpo" not in allowed_apps:
            raise HTTPException(status_code=403, detail="Account does not have CPO Portal access.")

        user_name = cp_user.get("name") or email.split("@")[0].capitalize()

    cpo_role = "superadmin" if is_superadmin else "cpo-operator"
    user_id = 1
    try:
        async with db.write() as conn:
            row = await conn.fetchrow("SELECT id FROM ocpp.users WHERE email = $1", email)
            if row:
                user_id = row["id"]
                await conn.execute("UPDATE ocpp.users SET name = $1, role = $2 WHERE id = $3", user_name, cpo_role, user_id)
            else:
                new_row = await conn.fetchrow(
                    "INSERT INTO ocpp.users (email, name, role, password_hash) VALUES ($1, $2, $3, '!sso-only!') RETURNING id",
                    email, user_name, cpo_role
                )
                if new_row:
                    user_id = new_row["id"]
    except Exception as sync_err:
        logger.warning(f"SSO exchange CPO user sync notice: {sync_err}")

    token = _create_local_token(user_id, email, cpo_role)
    return LoginResponse(
        token=token,
        access_token=token,
        expires_in=JWT_TTL_HOURS * 3600,
        user={
            "id": user_id,
            "email": email,
            "name": user_name,
            "role": cp_role,
            "roles": [cp_role, cpo_role],
        },
    )


# ── Two-Step Registration Endpoints ─────────────────────────────────────

@router.post("/register/initiate")
async def register_initiate(body: RegisterInitiateRequest):
    """Step 1: Validate registration data, generate 6-digit OTP, stage in Redis, and dispatch email."""
    email = body.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="A valid email address is required")
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Full name is required")
    password = body.password.strip()
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters long")

    valid_roles = ("driver", "site-operator", "fleet-manager")
    role = body.role if body.role in valid_roles else "driver"

    # Check if user already exists in PostgreSQL
    async with db.read() as conn:
        existing = await conn.fetchrow("SELECT id FROM ocpp.users WHERE email = $1", email)
        if existing:
            raise HTTPException(status_code=409, detail="An account with this email address already exists. Please log in.")

    # Generate 6-digit cryptographic verification code
    code = f"{secrets.randbelow(900000) + 100000}"

    # Stage in Redis with 600s (10 min) TTL
    reg_payload = {
        "email": email,
        "name": name,
        "password": password,
        "role": role,
        "phone": body.phone or "",
        "company": body.company or "",
        "code": code,
        "attempts": 0,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await redis_state.client.set(f"reg:pending:{email}", json.dumps(reg_payload), ex=600)

    # Prepare branded dark HTML email
    body_text = f"""Hello {name},

Your OpenCPO account verification code is: {code}

This code is valid for 10 minutes."""
    body_html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b1326; color: #e2e8f0; margin: 0; padding: 30px 15px; }}
    .container {{ max-width: 480px; margin: 0 auto; background-color: #171f33; border: 1px solid rgba(255, 255, 255, 0.1); border-radius: 16px; padding: 32px; box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5); }}
    .header {{ text-align: center; margin-bottom: 24px; }}
    .logo {{ width: 44px; height: 44px; background: linear-gradient(135deg, #4edea3, #3b82f6); border-radius: 12px; display: inline-flex; align-items: center; justify-content: center; font-size: 22px; font-weight: bold; color: #0b1326; margin-bottom: 12px; }}
    .title {{ font-size: 20px; font-weight: 700; color: #ffffff; margin: 0; }}
    .subtitle {{ font-size: 11px; text-transform: uppercase; letter-spacing: 2px; color: #94a3b8; margin-top: 4px; }}
    .content {{ margin: 24px 0; text-align: center; }}
    .text {{ font-size: 14px; color: #cbd5e1; line-height: 1.6; margin: 8px 0; }}
    .code-box {{ background: rgba(0, 0, 0, 0.4); border: 1px solid rgba(78, 222, 163, 0.4); border-radius: 12px; padding: 18px; margin: 24px 0; font-family: 'Courier New', Courier, monospace; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #4edea3; }}
    .footer {{ text-align: center; font-size: 11px; color: #64748b; margin-top: 28px; border-top: 1px solid rgba(255, 255, 255, 0.05); padding-top: 16px; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="logo">⚡</div>
      <h1 class="title">OpenCPO Mission Control</h1>
      <div class="subtitle">Industrial Intelligence</div>
    </div>
    <div class="content">
      <p class="text">Hello <strong>{name}</strong>,</p>
      <p class="text">Thank you for registering. Please enter the verification code below to activate your account:</p>
      <div class="code-box">{code}</div>
      <p class="text" style="font-size: 12px; color: #94a3b8;">This code is valid for 10 minutes. If you did not create this account, you can safely disregard this email.</p>
    </div>
    <div class="footer">
      OpenCPO Enterprise v2.0 • ISO 15118 & OCPP 2.0.1 Certified
    </div>
  </div>
</body>
</html>"""

    email_dispatched = await send_email(
        to_email=email,
        subject="Your OpenCPO Verification Code",
        body_text=body_text,
        body_html=body_html,
    )

    logger.info(f"Registration initiated for {email} (dispatched={email_dispatched})")
    return {
        "ok": True,
        "email": email,
        "ttl_seconds": 600,
        "message": f"Verification code sent to {email}",
    }


@router.post("/register/verify")
async def register_verify(body: RegisterVerifyRequest):
    """Step 2: Verify 6-digit OTP, create user in Keycloak, commit to DB, and return session tokens."""
    email = body.email.strip().lower()
    raw_pending = await redis_state.client.get(f"reg:pending:{email}")
    if not raw_pending:
        raise HTTPException(status_code=400, detail="Verification code has expired or registration session not found. Please start registration again.")

    pending_data = json.loads(raw_pending)
    expected_code = pending_data.get("code")
    attempts = pending_data.get("attempts", 0)

    if attempts >= 5:
        await redis_state.client.delete(f"reg:pending:{email}")
        raise HTTPException(status_code=429, detail="Too many invalid attempts. Please request a new verification code.")

    if body.code.strip() != expected_code:
        pending_data["attempts"] = attempts + 1
        await redis_state.client.set(f"reg:pending:{email}", json.dumps(pending_data), ex=600)
        remaining = 5 - (attempts + 1)
        raise HTTPException(status_code=400, detail=f"Invalid verification code. {remaining} attempt(s) remaining.")

    name = pending_data["name"]
    password = pending_data["password"]
    role = pending_data.get("role", "driver")

    # 1. Create user in Keycloak via Admin REST API
    try:
        kc_user_id = await create_keycloak_user(
            email=email,
            password=password,
            name=name,
            role=role,
        )
        logger.info(f"Created Keycloak user: {email} (id: {kc_user_id}, role: {role})")
    except Exception as kc_err:
        logger.error(f"Failed to create user in Keycloak: {kc_err}")

    # 2. Synchronize user record in PostgreSQL ocpp.users
    user_id = 1
    role_name = "admin" if role == "cpo-admin" else ("operator" if role == "site-operator" else ("fleet" if role == "fleet-manager" else "driver"))
    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    try:
        async with db.write() as conn:
            row = await conn.fetchrow(
                """
                INSERT INTO ocpp.users (email, name, role, password_hash)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (email) DO UPDATE SET name = EXCLUDED.name, role = EXCLUDED.role, password_hash = EXCLUDED.password_hash
                RETURNING id
                """,
                email, name, role_name, password_hash
            )
            if row:
                user_id = row["id"]
    except Exception as db_err:
        logger.warning(f"Error persisting user to ocpp.users: {db_err}")

    # 3. Clean up Redis staging key
    await redis_state.client.delete(f"reg:pending:{email}")

    # 4. Authenticate directly via Keycloak Direct Grant
    try:
        kc_tokens = await authenticate_direct_grant(email, password)
        access_token = kc_tokens.get("access_token")
        refresh_token = kc_tokens.get("refresh_token")
        claims = verify_keycloak_token(access_token)

        logger.info(f"Registration verified & authenticated for {email}")
        return LoginResponse(
            token=access_token,
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=kc_tokens.get("expires_in", 3600),
            user={
                "id": user_id,
                "email": email,
                "name": name,
                "role": role_name,
                "roles": claims.get("roles", [role]),
            },
        )
    except Exception as auth_err:
        logger.warning(f"Direct grant post-registration auth error ({auth_err}), issuing local token...")

    # Fallback local JWT
    local_jwt = _create_local_token(user_id, email, role_name)
    return LoginResponse(
        token=local_jwt,
        access_token=local_jwt,
        expires_in=JWT_TTL_HOURS * 3600,
        user={
            "id": user_id,
            "email": email,
            "name": name,
            "role": role_name,
            "roles": [f"cpo-{role_name}", role_name],
        },
    )


@router.post("/register/resend")
async def register_resend(body: RegisterResendRequest):
    """Resend verification code to pending registrant."""
    email = body.email.strip().lower()
    raw_pending = await redis_state.client.get(f"reg:pending:{email}")
    if not raw_pending:
        raise HTTPException(status_code=400, detail="No pending registration found for this email address.")

    pending_data = json.loads(raw_pending)
    name = pending_data.get("name", "User")
    code = f"{secrets.randbelow(900000) + 100000}"
    pending_data["code"] = code
    pending_data["attempts"] = 0

    await redis_state.client.set(f"reg:pending:{email}", json.dumps(pending_data), ex=600)

    body_text = f"""Hello {name},

Your new OpenCPO verification code is: {code}

This code is valid for 10 minutes."""
    body_html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #0b1326; color: #e2e8f0; margin: 0; padding: 30px 15px; }}
    .container {{ max-width: 480px; margin: 0 auto; background-color: #171f33; border: 1px solid rgba(255, 255, 255, 0.1); border-radius: 16px; padding: 32px; box-shadow: 0 20px 25px -5px rgba(0, 0, 0, 0.5); }}
    .header {{ text-align: center; margin-bottom: 24px; }}
    .logo {{ width: 44px; height: 44px; background: linear-gradient(135deg, #4edea3, #3b82f6); border-radius: 12px; display: inline-flex; align-items: center; justify-content: center; font-size: 22px; font-weight: bold; color: #0b1326; margin-bottom: 12px; }}
    .title {{ font-size: 20px; font-weight: 700; color: #ffffff; margin: 0; }}
    .subtitle {{ font-size: 11px; text-transform: uppercase; letter-spacing: 2px; color: #94a3b8; margin-top: 4px; }}
    .content {{ margin: 24px 0; text-align: center; }}
    .text {{ font-size: 14px; color: #cbd5e1; line-height: 1.6; margin: 8px 0; }}
    .code-box {{ background: rgba(0, 0, 0, 0.4); border: 1px solid rgba(78, 222, 163, 0.4); border-radius: 12px; padding: 18px; margin: 24px 0; font-family: 'Courier New', Courier, monospace; font-size: 32px; font-weight: bold; letter-spacing: 8px; color: #4edea3; }}
    .footer {{ text-align: center; font-size: 11px; color: #64748b; margin-top: 28px; border-top: 1px solid rgba(255, 255, 255, 0.05); padding-top: 16px; }}
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <div class="logo">⚡</div>
      <h1 class="title">OpenCPO Mission Control</h1>
      <div class="subtitle">Industrial Intelligence</div>
    </div>
    <div class="content">
      <p class="text">Hello <strong>{name}</strong>,</p>
      <p class="text">Your new verification code is:</p>
      <div class="code-box">{code}</div>
      <p class="text" style="font-size: 12px; color: #94a3b8;">This code is valid for 10 minutes.</p>
    </div>
    <div class="footer">
      OpenCPO Enterprise v2.0 • ISO 15118 & OCPP 2.0.1 Certified
    </div>
  </div>
</body>
</html>"""

    await send_email(
        to_email=email,
        subject="Your OpenCPO Verification Code (Resent)",
        body_text=body_text,
        body_html=body_html,
    )

    return {
        "ok": True,
        "email": email,
        "message": f"New verification code dispatched to {email}",
    }


@router.post("/refresh")
async def refresh_token_endpoint(body: RefreshRequest):
    """Exchange a refresh token for a new Keycloak access token."""
    try:
        tokens = await refresh_access_token(body.refresh_token)
        return {
            "token": tokens.get("access_token"),
            "access_token": tokens.get("access_token"),
            "refresh_token": tokens.get("refresh_token"),
            "expires_in": tokens.get("expires_in", 3600),
        }
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Failed to refresh session: {e}")


@router.get("/me")
async def get_me(token: Optional[str] = None, authorization: Optional[str] = Header(None)):
    """Verify token (Keycloak or Local) and return user profile with active roles."""
    if not token and authorization:
        if authorization.startswith("Bearer "):
            token = authorization[7:]
    if not token:
        raise HTTPException(status_code=401, detail="Missing token")

    payload = verify_token(token)
    email = payload.get("email") or payload.get("preferred_username") or ""
    name = payload.get("name") or (email.split("@")[0].capitalize() if email else "Operator")
    roles = payload.get("roles") or [payload.get("role", "admin")]
    role = payload.get("role") or ("admin" if "cpo-admin" in roles else roles[0])

    user_id = None
    if payload.get("sub") and str(payload.get("sub")).isdigit():
        user_id = int(payload["sub"])
    elif email:
        try:
            async with db.read() as conn:
                row = await conn.fetchrow("SELECT id FROM ocpp.users WHERE email = $1", email)
                if row:
                    user_id = row["id"]
        except Exception:
            pass

    return UserProfile(
        id=user_id or 1,
        sub=str(payload.get("sub", "")),
        email=email,
        name=name,
        role=role,
        roles=roles,
    )
