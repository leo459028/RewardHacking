"""Issuing and revoking tenant API keys: who may do what, in one place (v1.6.6 D6, D7).

Every entry point passes an ``ApiKeyActor`` (the only identity this module knows) to ``issue_api_key`` or
``revoke_api_key``:

* API: ``ApiKeyActor.from_auth(auth_context)``;
* Dashboard: ``ApiKeyActor.from_principal(principal_of(request), actor_for(request, "dashboard-admin"))``;
* CLI: ``ApiKeyActor(kind="cli", role="admin", tenant_id=None, label="cli", is_platform=True)``.

A platform actor (platform role, or authentication off) issues and revokes keys of every role in every tenant. A
``tenant_admin`` manages only keys of its own tenant whose role is in ``TENANT_DELEGABLE_ROLES``. Nobody else manages
keys. A refusal raises ``ApiKeyAdminError`` before anything is written.

A new key records its issuer (``issuer_of``, D11) and its expiry (D10). A key and its governance event are always in the
same transaction; with ``commit=False`` that is the caller's. This module must not import ``audit_log``:
``change_requests`` uses it, and may not reach the FinOps lease code (import contract in ``pyproject.toml``).

``project_actor`` hides who acts for the platform from a tenant reader, and ``project_issuers`` applies it to
``issued_by_key_id``. Neither changes a stored row.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.access import DashboardUser
from app.models.tenant import Tenant, TenantApiKey
from app.services.access.principal import Principal
from app.services.api_key_provenance import (
    API_KEY_CREATED,
    CLI_ACTOR,
    ISSUER_AUTH_DISABLED,
    ISSUER_CLI,
    ISSUER_DASHBOARD_PREFIX,
    ISSUER_ENV,
    creator_from_issuer,
)
from app.services.auth import (
    API_KEY_ROLES,
    TENANT_DELEGABLE_ROLES,
    ApiKeyExpiryError,
    AuthContext,
    generate_api_key,
    hash_api_key,
    is_platform,
    is_platform_role,
    require_tenant_scope,
    resolve_api_key_expiry,
    service_role,
)
from app.services.governance_audit import add_governance_event

API_KEY_REVOKED = "api_key.revoked"

KIND_KEY = "key"
KIND_DASHBOARD = "dashboard"
KIND_CLI = "cli"
KIND_ENV = "env"
KIND_AUTH_DISABLED = "auth_disabled"

KEY_LABEL_PREFIX = "key:"
USER_LABEL_PREFIX = "user:"
SYSTEM_LABEL_PREFIX = "system:"
PLATFORM_LABEL = "platform"  # what a tenant reader sees instead of an actor outside its tenant


class ApiKeyAdminError(Exception):
    """A refused key operation; ``code`` is stable and ``status`` is the HTTP status an API answers with."""

    def __init__(self, code: str, status: int, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.message = message or code


@dataclass(frozen=True)
class ApiKeyActor:
    """Who issues, revokes or reads keys. ``label`` is the actor string written to governance events.

    ``is_platform`` is the reading scope (every tenant). Managing keys for the platform also needs a platform role: a
    Dashboard auditor without a tenant reads every tenant but manages no key."""

    kind: str  # key | dashboard | cli | env | auth_disabled
    role: str
    tenant_id: str | None
    label: str
    is_platform: bool
    # v1.6.6 D11: the Dashboard account ID. Only ``from_principal`` sets it, from the request's principal.
    user_id: str = field(default="", init=False, compare=False)

    @classmethod
    def from_auth(cls, ctx: AuthContext) -> "ApiKeyActor":
        """The caller of an API request; ``label`` is the same text as ``app.api.common._event_actor``."""
        if not ctx.enabled:
            return cls(kind=KIND_AUTH_DISABLED, role=service_role(ctx), tenant_id=None, label="", is_platform=True)
        tenant_id = ctx.tenant_id or "default"
        return cls(
            kind=KIND_ENV if ctx.source == "env" else KIND_KEY,
            role=ctx.role,
            tenant_id=tenant_id,
            label=f"{KEY_LABEL_PREFIX}{ctx.key_id}" if ctx.key_id else f"tenant:{tenant_id}",
            is_platform=is_platform(ctx),
        )

    @classmethod
    def from_principal(cls, principal: Principal, label: str) -> "ApiKeyActor":
        """A Dashboard user; ``label`` is what ``app.ui.security.actor_for`` returns for the request."""
        actor = cls(
            kind=KIND_DASHBOARD,
            role=principal.role,
            tenant_id=principal.tenant_id,
            label=label,
            is_platform=principal.is_platform,
        )
        object.__setattr__(actor, "user_id", principal.user_id)  # frozen dataclass
        return actor

    @property
    def key_id(self) -> str:
        """The calling API key (``legacy`` for an environment key), or blank for every other actor."""
        return self.label[len(KEY_LABEL_PREFIX):] if self.label.startswith(KEY_LABEL_PREFIX) else ""


@dataclass(frozen=True)
class IssuedKey:
    record: TenantApiKey
    plaintext: str = field(repr=False)  # shown to the caller once, never stored


@dataclass(frozen=True)
class RevokeResult:
    revoked_key_ids: tuple[str, ...]  # the keys this call changed; empty when the key was already revoked


def issuer_of(actor: ApiKeyActor) -> str:
    """v1.6.6 D11: ``issued_by_key_id`` of a key this actor issues: a real ``key_id``, or a label for everyone else."""
    if actor.kind == KIND_DASHBOARD:
        return f"{ISSUER_DASHBOARD_PREFIX}{actor.user_id or actor.label}"
    labels = {KIND_ENV: ISSUER_ENV, KIND_CLI: ISSUER_CLI, KIND_AUTH_DISABLED: ISSUER_AUTH_DISABLED}
    return labels.get(actor.kind) or actor.key_id or actor.label


def _acts_for_platform(actor: ApiKeyActor) -> bool:
    return actor.is_platform and is_platform_role(actor.role)


def _require_key_admin(actor: ApiKeyActor) -> None:
    """Same answer as ``require_role(ctx, "tenant_admin", "admin")``, for entry points that did not ask it."""
    if not _acts_for_platform(actor) and actor.role != "tenant_admin":
        raise ApiKeyAdminError("insufficient_role", 403, "This role does not manage API keys.")


def _require_scope(actor: ApiKeyActor, tenant_id: str) -> None:
    if _acts_for_platform(actor):
        return
    message = "The target belongs to a different tenant than the caller."
    if not actor.tenant_id:  # not a valid account; never fall back to the default tenant
        raise ApiKeyAdminError("cross_tenant_denied", 403, message)
    ctx = AuthContext(enabled=True, tenant_id=actor.tenant_id, role=actor.role)
    try:
        scope = require_tenant_scope(ctx, tenant_id, platform_may_cross=True, code="cross_tenant_denied")
    except HTTPException as exc:
        raise ApiKeyAdminError("cross_tenant_denied", 403, message) from exc
    if scope != tenant_id:  # a blank target means "my own tenant" there; here it must be named exactly
        raise ApiKeyAdminError("cross_tenant_denied", 403, message)


def _refuse_unsupported(**options: bool) -> None:
    """An option of a later phase is refused, never ignored."""
    used = sorted(name for name, given in options.items() if given)
    if used:
        raise ApiKeyAdminError("not_implemented", 501, f"Not supported yet: {', '.join(used)}.")


def _created_event(actor: ApiKeyActor, key: TenantApiKey) -> tuple[str, dict[str, Any]]:
    """Reason and details as each entry point has always written them (``api_key_provenance`` parses them)."""
    details: dict[str, Any] = {"key_id": key.key_id, "role": key.role}
    if actor.kind == KIND_DASHBOARD:
        reason = f"API key {key.name} ({key.role}) issued for tenant {key.tenant_id}."
        return reason, {**details, "key_prefix": key.key_prefix}
    if actor.kind == KIND_CLI:
        reason = f"API key {key.key_id} ({key.role}) created from the CLI."
        return reason, {**details, "key_prefix": key.key_prefix, "name": key.name}
    return f"API key {key.key_id} created.", {**details, "actor_key_id": actor.key_id}


def _revoked_event(actor: ApiKeyActor, key: TenantApiKey) -> tuple[str, dict[str, Any]]:
    details = {"key_id": key.key_id, "key_prefix": key.key_prefix}
    if actor.kind == KIND_DASHBOARD:
        return f"API key {key.name} (id={key.key_id}) revoked from Governance Dashboard.", details
    if actor.kind == KIND_CLI:
        return f"API key {key.key_id} revoked from the CLI.", details
    return f"API key {key.key_id} revoked.", {"actor_key_id": actor.key_id}


async def _expiry(session: AsyncSession, actor: ApiKeyActor, role: str, expires_in_days: int | None) -> datetime | None:
    issuer_expires_at = None
    if actor.kind == KIND_KEY and is_platform_role(role):  # only platform keys are bound to the issuer's expiry (D10)
        stmt = select(TenantApiKey.expires_at).where(TenantApiKey.key_id == actor.key_id)
        issuer_expires_at = await session.scalar(stmt)
    try:
        return resolve_api_key_expiry(
            role, expires_in_days, settings=get_settings(), issuer_expires_at=issuer_expires_at
        )
    except ApiKeyExpiryError as exc:
        raise ApiKeyAdminError(exc.code, exc.status, exc.message) from exc


async def _save(session: AsyncSession, key: TenantApiKey, *, commit: bool) -> None:
    """Send the key and its event to the database together; without ``commit`` the caller ends the transaction."""
    if commit:
        await session.commit()
    else:
        await session.flush()
    await session.refresh(key)


async def issue_api_key(
    session: AsyncSession,
    *,
    actor: ApiKeyActor,
    tenant_id: str,
    name: str,
    role: str,
    expires_in_days: int | None = None,
    commit: bool = True,
) -> IssuedKey:
    """Create an active key and its ``api_key.created`` event in one transaction.

    The lifetime follows ``auth.resolve_api_key_expiry`` (``expires_too_far``, ``invalid_expires_in_days``). With
    ``commit=False`` both rows are flushed and the caller commits; show the plaintext only after that commit."""
    _require_key_admin(actor)
    _require_scope(actor, tenant_id)
    if role not in API_KEY_ROLES:
        raise ApiKeyAdminError("invalid_role", 422, "Role must be a supported RBAC role.")
    if not _acts_for_platform(actor):
        if is_platform_role(role):
            raise ApiKeyAdminError(
                "platform_role_requires_platform_key", 403, "Only a platform administrator may issue a platform role."
            )
        if role not in TENANT_DELEGABLE_ROLES:
            raise ApiKeyAdminError("role_not_delegable", 403, "A tenant administrator may not issue this role.")
    if await session.scalar(select(Tenant.id).where(Tenant.tenant_id == tenant_id)) is None:
        raise ApiKeyAdminError("tenant_not_found", 404, "Tenant not found.")
    expires_at = await _expiry(session, actor, role, expires_in_days)
    plaintext = generate_api_key()
    record = TenantApiKey(
        tenant_id=tenant_id,
        key_id=f"key_{uuid.uuid4().hex[:12]}",
        name=name,
        key_prefix=plaintext[:8],
        key_hash=hash_api_key(plaintext),
        role=role,
        status="active",
        revoked=False,
        expires_at=expires_at,
        issued_by_key_id=issuer_of(actor),
    )
    reason, details = _created_event(actor, record)
    add_governance_event(  # first: if it fails, the session holds no key without its event
        session,
        tenant_id=tenant_id,
        user_id=actor.label,
        event_type=API_KEY_CREATED,
        decision="created",
        reason=reason,
        details=details,
    )
    session.add(record)
    await _save(session, record, commit=commit)
    return IssuedKey(record=record, plaintext=plaintext)


async def revoke_api_key(
    session: AsyncSession,
    *,
    actor: ApiKeyActor,
    key_id: str,
    cascade: bool = False,
    commit: bool = True,
) -> RevokeResult:
    """Revoke one key and write its ``api_key.revoked`` event in one transaction.

    An entry point whose path names a tenant looks the key up in that tenant first (``get_tenant_api_key``) and answers
    404 itself. It then passes ``found.key_id``, never the value from the path: that lookup also accepts the numeric row
    ID, this function does not. Only ``key_id`` is known here, so another tenant's key answers ``cross_tenant_denied``.

    A key is revoked once (D14): for a revoked key nothing changes, no event is written and ``revoked_key_ids`` is
    empty. The row is read again and locked, so of two requests at the same time the second one sees the first.

    ``cascade`` is not supported yet and is refused (``not_implemented``)."""
    _refuse_unsupported(cascade=cascade)
    _require_key_admin(actor)
    key = await session.scalar(
        select(TenantApiKey)
        .where(TenantApiKey.key_id == key_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if key is None:
        raise ApiKeyAdminError("api_key_not_found", 404, "API key not found.")
    _require_scope(actor, key.tenant_id)
    if not _acts_for_platform(actor) and key.role not in TENANT_DELEGABLE_ROLES:
        raise ApiKeyAdminError("key_managed_by_platform", 403, "Only a platform administrator may revoke this key.")
    if key.revoked:
        return RevokeResult(revoked_key_ids=())
    reason, details = _revoked_event(actor, key)
    add_governance_event(
        session,
        tenant_id=key.tenant_id,
        user_id=actor.label,
        event_type=API_KEY_REVOKED,
        decision="revoked",
        reason=reason,
        details=details,
    )
    key.status = "revoked"
    key.revoked = True
    key.revoked_at = datetime.now(timezone.utc)
    await _save(session, key, commit=commit)
    return RevokeResult(revoked_key_ids=(key.key_id,))


# --- D7: what a tenant reader sees of an actor ------------------------------------------------------------------------


async def load_actor_tenants(session: AsyncSession, labels: Iterable[str]) -> dict[str, str | None]:
    """``{label: tenant_id}`` for the ``key:<key_id>``, ``user:<username>`` and ``dashboard:<usr_id>`` labels that exist,
    for ``project_actor``.

    ``None`` is a Dashboard account of the platform. Labels of unknown owners are left out."""
    wanted = set(labels)
    key_ids = {label[len(KEY_LABEL_PREFIX):] for label in wanted if label.startswith(KEY_LABEL_PREFIX)}
    usernames = {label[len(USER_LABEL_PREFIX):] for label in wanted if label.startswith(USER_LABEL_PREFIX)}
    user_ids = {label[len(ISSUER_DASHBOARD_PREFIX):] for label in wanted if label.startswith(ISSUER_DASHBOARD_PREFIX)}
    owners: dict[str, str | None] = {}
    if key_ids:
        stmt = select(TenantApiKey.key_id, TenantApiKey.tenant_id).where(TenantApiKey.key_id.in_(key_ids))
        owners.update({f"{KEY_LABEL_PREFIX}{key_id}": tenant_id for key_id, tenant_id in await session.execute(stmt)})
    if usernames:
        stmt = select(DashboardUser.username, DashboardUser.tenant_id).where(DashboardUser.username.in_(usernames))
        owners.update({f"{USER_LABEL_PREFIX}{name}": tenant_id for name, tenant_id in await session.execute(stmt)})
    if user_ids:
        stmt = select(DashboardUser.user_id, DashboardUser.tenant_id).where(DashboardUser.user_id.in_(user_ids))
        owners.update({f"{ISSUER_DASHBOARD_PREFIX}{user_id}": tenant_id for user_id, tenant_id in await session.execute(stmt)})
    return owners


def project_actor(reader: ApiKeyActor, actor_label: str, actor_tenants: Mapping[str, str | None] | None = None) -> str:
    """The actor as ``reader`` may see it: unchanged, or ``platform`` for an actor outside the reader's tenant.

    ``actor_tenants`` comes from ``load_actor_tenants``. An owner that is not in it is unknown and shows as
    ``platform``. Blank, ``cli`` and ``system:*`` name nobody and stay. Pass the actor (``KeyCreator.actor``), not a
    display text such as ``KeyCreator.label``. A ``tenant_admin`` is always a tenant reader, even when a damaged account
    row has no tenant; other platform readers (an auditor, for example) need no platform role."""
    if reader.is_platform and reader.role != "tenant_admin":
        return actor_label
    if not actor_label or actor_label == CLI_ACTOR or actor_label.startswith(SYSTEM_LABEL_PREFIX):
        return actor_label
    tenant_id = (actor_tenants or {}).get(actor_label)
    return actor_label if tenant_id is not None and tenant_id == reader.tenant_id else PLATFORM_LABEL


async def project_issuers(
    session: AsyncSession, reader: ApiKeyActor, issuers: Iterable[str | None]
) -> dict[str | None, str | None]:
    """``{issued_by_key_id: what the reader may see}``, for every answer that shows the column (D7, D11).

    The rule is ``project_actor``: a tenant reader keeps its own keys and Dashboard accounts, and ``cli``,
    ``auth_disabled`` and ``None``, which name nobody. Everything else is ``platform``, also an issuer that no longer
    exists. One lookup for all ``issuers``. Put the result into the answer, never into a row of the session."""
    actors = {issuer: creator_from_issuer(issuer, None).actor if issuer else "" for issuer in set(issuers)}
    owners = await load_actor_tenants(session, actors.values())
    return {
        issuer: issuer if project_actor(reader, actor, owners) == actor else PLATFORM_LABEL
        for issuer, actor in actors.items()
    }
