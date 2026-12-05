from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infra.postgres import get_session
from app.models.tenant import Tenant, TenantApiKey


# v1.6.4 D10: the one list of roles an API key may carry. The API, the CLI (app/jobs/api_keys.py) and the Dashboard
# form read it; a contract test refuses a second copy anywhere under app/.
API_KEY_ROLES: tuple[str, ...] = (
    "viewer",
    "operator",
    "admin",
    "super_admin",
    "finops_admin",
    "tenant_admin",
    "reviewer",
    "auditor",  # v1.6.1 D21: read-only key role
    "end_user",
)
# The Dashboard never issued super_admin keys and still does not.
DASHBOARD_API_KEY_ROLES: tuple[str, ...] = tuple(role for role in API_KEY_ROLES if role != "super_admin")


@dataclass(frozen=True)
class AuthContext:
    enabled: bool
    tenant_id: str | None = None
    role: str = "admin"
    key_id: str = ""
    source: str = "disabled"


def _api_key_map(raw: str) -> dict[str, tuple[str, str]]:
    mapping: dict[str, tuple[str, str]] = {}
    for item in raw.split(","):
        if ":" not in item:
            continue
        parts = [part.strip() for part in item.split(":")]
        key = parts[0]
        tenant_id = parts[1] if len(parts) > 1 else ""
        role = parts[2] if len(parts) > 2 and parts[2] else "admin"
        if key and tenant_id:
            mapping[key] = (tenant_id, role)
    return mapping


def configured_env_api_key_count(raw: str) -> int:
    """Number of well-formed entries in API_KEYS (never the keys themselves; v1.6.3 D2 startup log)."""
    return len(_api_key_map(raw or ""))


def auth_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
    )


def hash_api_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def generate_api_key() -> str:
    return f"rg_{secrets.token_urlsafe(24)}"


def require_role(auth_context: AuthContext, *roles: str) -> None:
    if not auth_context.enabled:
        return
    if auth_context.role in roles:
        return
    if auth_context.role == "super_admin" and "admin" in roles:
        return
    # v1.6.1 D21: ``auditor`` is a read-only key role and is treated as ``viewer`` (audit-chain endpoints add it
    # explicitly in P5); it never satisfies a write endpoint.
    if auth_context.role in {"reviewer", "tenant_admin", "finops_admin", "auditor"} and "viewer" in roles:
        return
    if auth_context.role not in roles:
        raise auth_error(403, "insufficient_role", "API key role is not allowed for this operation.")


async def get_auth_context(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    session: AsyncSession = Depends(get_session),
) -> AuthContext:
    settings = get_settings()
    if not settings.auth_enabled:
        return AuthContext(enabled=False)

    if not x_api_key:
        raise auth_error(401, "auth_required", "X-API-Key header is required.")

    # v1.6.3 D2 / D3: environment keys count only in dev / test. Elsewhere a configured key is not even compared, so
    # it falls through to the database lookup and fails exactly like a wrong key (401 invalid_api_key).
    legacy_key = _api_key_map(settings.api_keys).get(x_api_key) if settings.env_api_keys_allowed else None
    if legacy_key is not None:
        tenant_id, role = legacy_key
        return AuthContext(
            enabled=True,
            tenant_id=tenant_id,
            role=role,
            key_id="legacy",
            source="env",
        )

    api_key = await session.scalar(
        select(TenantApiKey).where(TenantApiKey.key_hash == hash_api_key(x_api_key))
    )
    if api_key is None or api_key.revoked or api_key.status != "active":
        raise auth_error(401, "invalid_api_key", "X-API-Key is invalid.")

    tenant = await session.scalar(select(Tenant).where(Tenant.tenant_id == api_key.tenant_id))
    if tenant is None or tenant.status != "active":
        raise auth_error(403, "tenant_inactive", "Tenant is inactive or missing.")

    return AuthContext(
        enabled=True,
        tenant_id=api_key.tenant_id,
        role=api_key.role,
        key_id=api_key.key_id,
        source="db",
    )
