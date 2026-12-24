from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import Depends, Header, HTTPException
from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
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

# v1.6.6 D1: every API key role is in exactly one of these three classes (contract test). They are written out, never
# computed from API_KEY_ROLES, so a new role cannot be delegated until someone classifies it.
PLATFORM_ROLES: tuple[str, ...] = ("admin", "super_admin")
# Roles a tenant_admin key may give to a key of its own tenant.
TENANT_DELEGABLE_ROLES: tuple[str, ...] = ("viewer", "operator", "reviewer", "tenant_admin", "end_user")
# Roles with a platform-wide function that are not platform roles; never delegable.
PLATFORM_DOMAIN_ROLES: tuple[str, ...] = ("finops_admin", "auditor")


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


def is_platform_role(role: str) -> bool:
    """v1.6.6 D1: the one test for a role that acts for the platform rather than for a tenant."""
    return role in PLATFORM_ROLES


def is_platform(ctx: AuthContext) -> bool:
    """v1.6.6 D2: a platform caller. Authentication off counts as one (local admin, dev only)."""
    return not ctx.enabled or is_platform_role(ctx.role)


def service_role(ctx: AuthContext) -> str:
    """v1.6.6 D2: the role the service layer checks: ``admin`` for every platform caller, else the key's own role."""
    return "admin" if is_platform(ctx) else ctx.role


def require_tenant_scope(
    ctx: AuthContext, target_tenant_id: str | None, *, platform_may_cross: bool, code: str
) -> str | None:
    """v1.6.6 D2: the tenant a request may act on; the only place that decides about crossing tenants.

    Authentication off, or a platform caller where ``platform_may_cross``: the target unchanged. ``None`` stays
    ``None`` (every tenant); filling in a default tenant is the caller's decision. Everyone else: their own tenant,
    and a different target answers ``403 <code>``. Both keywords are required so each call site states its intent.
    """
    if not ctx.enabled or (platform_may_cross and is_platform(ctx)):
        return target_tenant_id
    own_tenant = ctx.tenant_id or "default"
    if target_tenant_id and target_tenant_id != own_tenant:
        message = (
            "Query tenant_id does not match API key tenant."
            if code == "tenant_mismatch"
            else "The target belongs to a different tenant than the API key."
        )
        raise auth_error(403, code, message)
    return own_tenant


# --- v1.6.6 D10: "the key itself is valid" and the expiry rules -----------------------------------------------------
# The one definition: active, not revoked, not expired. ``api_key_problem`` tests a loaded key,
# ``valid_api_key_condition`` is the same rule in SQL (a contract test refuses a third copy under app/). The status of
# the key's tenant is not part of it; authentication checks that separately.
INVALID_API_KEY = "invalid_api_key"
API_KEY_EXPIRED = "api_key_expired"


def _as_utc(value: datetime) -> datetime:
    """SQLite returns timestamps without a time zone; they are UTC."""
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def api_key_problem(key: TenantApiKey, *, now: datetime | None = None) -> str | None:
    """Why ``key`` cannot be used: ``invalid_api_key`` (revoked or not active) before ``api_key_expired``, or None."""
    if key.revoked or key.status != "active":
        return INVALID_API_KEY
    if key.expires_at is not None and _as_utc(key.expires_at) <= _as_utc(now or datetime.now(timezone.utc)):
        return API_KEY_EXPIRED
    return None


def is_key_valid(key: TenantApiKey, *, now: datetime | None = None) -> bool:
    return api_key_problem(key, now=now) is None


def valid_api_key_condition(*, now: datetime | None = None) -> ColumnElement[bool]:
    """``is_key_valid`` as a ``WHERE`` condition on ``TenantApiKey``."""
    return and_(
        TenantApiKey.status == "active",
        TenantApiKey.revoked.is_(False),
        or_(TenantApiKey.expires_at.is_(None), TenantApiKey.expires_at > _as_utc(now or datetime.now(timezone.utc))),
    )


class ApiKeyExpiryError(ValueError):
    """A requested key lifetime that the rules refuse; ``code`` is the API error code."""

    status = 422

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def resolve_api_key_expiry(
    role: str,
    expires_in_days: int | None,
    *,
    settings: Settings,
    issuer_expires_at: datetime | None = None,
    now: datetime | None = None,
) -> datetime | None:
    """When a new key expires (UTC; None = never). Every way to issue a key uses this function.

    A platform role always gets an expiry: ``expires_in_days`` or the default, at most the platform maximum and never
    after the issuing key's own expiry. A requested lifetime beyond that is refused; the default is shortened to it.
    Other roles expire only on request, up to ``API_KEY_MAX_TTL_DAYS``, whatever the issuer's expiry is.
    """
    if expires_in_days is not None and (type(expires_in_days) is not int or expires_in_days < 1):
        raise ApiKeyExpiryError("invalid_expires_in_days", "expires_in_days must be a whole number of days, at least 1.")
    platform = is_platform_role(role)
    if expires_in_days is None and not platform:
        return None
    limit = settings.platform_api_key_max_ttl_days if platform else settings.api_key_max_ttl_days
    days = settings.platform_api_key_default_ttl_days if expires_in_days is None else expires_in_days
    if days > limit:
        raise ApiKeyExpiryError("expires_too_far", f"A key with this role may be valid for at most {limit} days.")
    issued_at = _as_utc(now or datetime.now(timezone.utc))
    expires_at = issued_at + timedelta(days=days)
    if platform and issuer_expires_at is not None and expires_at > _as_utc(issuer_expires_at):
        expires_at = _as_utc(issuer_expires_at)
        if expires_in_days is not None or expires_at <= issued_at:
            raise ApiKeyExpiryError("expires_too_far", "A platform key may not expire later than the key that issues it.")
    return expires_at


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
    problem = INVALID_API_KEY if api_key is None else api_key_problem(api_key)
    if problem == API_KEY_EXPIRED:  # v1.6.6 D10: only the holder of the key sees the difference
        raise auth_error(401, API_KEY_EXPIRED, "X-API-Key has expired.")
    if problem is not None:
        raise auth_error(401, INVALID_API_KEY, "X-API-Key is invalid.")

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
