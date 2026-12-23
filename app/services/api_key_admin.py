"""Issuing and revoking tenant API keys: who may do what, in one place (v1.6.6 D6, D7).

Every entry point passes an ``ApiKeyActor`` (the only identity this module knows) to ``issue_api_key`` or
``revoke_api_key``:

* API: ``ApiKeyActor.from_auth(auth_context)``;
* Dashboard: ``ApiKeyActor.from_principal(principal_of(request), actor_for(request, "dashboard-admin"))``;
* CLI: ``ApiKeyActor(kind="cli", role="admin", tenant_id=None, label="cli", is_platform=True)``.

A platform actor (platform role, or authentication off) issues and revokes keys of every role in every tenant. A
``tenant_admin`` manages only keys of its own tenant whose role is in ``TENANT_DELEGABLE_ROLES``. Nobody else manages
keys. A refusal raises ``ApiKeyAdminError`` before anything is written.

A new key records its issuer (``issuer_of``, D11) and its expiry (D10). Issuing with a key and revoking that key exclude
each other (``lock_issuer``, D14). A key and its governance event are always in the same transaction; with
``commit=False`` that is the caller's. This module must not import ``audit_log``: ``change_requests`` uses it, and may
not reach the FinOps lease code (import contract in ``pyproject.toml``).

``project_actor`` hides who acts for the platform from a tenant reader, and ``project_issuers`` applies it to
``issued_by_key_id``. Neither changes a stored row.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from fastapi import HTTPException
from sqlalchemy import select, text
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
    INVALID_API_KEY,
    TENANT_DELEGABLE_ROLES,
    ApiKeyExpiryError,
    AuthContext,
    api_key_problem,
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

# v1.6.6 D14: the largest cascade. The key named in the request is level 0 and is not counted.
CASCADE_MAX_DEPTH = 10
CASCADE_MAX_KEYS = 500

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
class PreparedKey:
    """v1.6.6 D13: the values fixed when a platform key was requested, for the write after its approval.

    The actor of that write is the approver. ``issued_by`` (``issuer_of`` the requester) and ``requested_by`` (the
    requester's label) say who asked for the key. The caller has checked the requester again inside ``lock_issuer``."""

    key_id: str
    key_prefix: str
    key_hash: str = field(repr=False)
    expires_at: datetime
    issued_by: str
    requested_by: str


@dataclass(frozen=True)
class RevokeResult:
    # The keys this call changed, the named key first; empty when everything was already revoked.
    revoked_key_ids: tuple[str, ...]


def issuer_of(actor: ApiKeyActor) -> str:
    """v1.6.6 D11: ``issued_by_key_id`` of a key this actor issues: a real ``key_id``, or a label for everyone else."""
    if actor.kind == KIND_DASHBOARD:
        return f"{ISSUER_DASHBOARD_PREFIX}{actor.user_id or actor.label}"
    labels = {KIND_ENV: ISSUER_ENV, KIND_CLI: ISSUER_CLI, KIND_AUTH_DISABLED: ISSUER_AUTH_DISABLED}
    return labels.get(actor.kind) or actor.key_id or actor.label


def issuer_key_id(issued_by: str | None) -> str:
    """The ``key_id`` in an ``issued_by_key_id`` value, or blank for a label (``env``, ``cli``, ``dashboard:*``, …)."""
    if not issued_by or issued_by in {ISSUER_ENV, ISSUER_CLI, ISSUER_AUTH_DISABLED}:
        return ""
    return "" if issued_by.startswith(ISSUER_DASHBOARD_PREFIX) else issued_by


async def lock_issuer(session: AsyncSession, issued_by: str | None) -> None:
    """v1.6.6 D14: one writer per issuing key until the transaction ends, so no key is added while its issuer is revoked.

    Every entry point takes its locks in this order: requester (change requests), issuer, then the rows it writes. Read
    the issuer again after this call. The same transaction may call it twice. A label is no key and takes no lock;
    SQLite has a single writer and needs none.

    Issuing takes one of these locks. A cascade takes many, a key always before the keys it issued. Two cascades meet
    only when one starts at a key inside the tree of the other; that key is the first lock of the inner cascade, and the
    outer one needs it before anything below it. So one of them waits there while the other waits for nothing it holds,
    and no cycle can form. This holds while a transaction issues with one key or revokes one tree, not several; a caller
    with ``commit=False`` has to keep to that."""
    key_id = issuer_key_id(issued_by)
    if not key_id or session.get_bind().dialect.name != "postgresql":
        return
    digest = hashlib.sha256(f"api_key_issuer:{key_id}".encode("utf-8")).digest()
    key = int.from_bytes(digest[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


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


async def _locked_issuer(session: AsyncSession, issued_by: str) -> TenantApiKey | None:
    """v1.6.6 D14: the issuing key as it is inside its lock, or None for a label. A key that is not valid (D10) issues
    nothing: 401 with the code authentication gives, because the key may have been valid when the request began."""
    key_id = issuer_key_id(issued_by)
    if not key_id:
        return None
    await lock_issuer(session, issued_by)
    issuer = await session.scalar(
        select(TenantApiKey).where(TenantApiKey.key_id == key_id).execution_options(populate_existing=True)
    )
    problem = INVALID_API_KEY if issuer is None else api_key_problem(issuer)
    if problem is not None:
        raise ApiKeyAdminError(problem, 401, "The issuing API key is no longer valid.")
    return issuer


def _expiry(role: str, expires_in_days: int | None, issuer: TenantApiKey | None) -> datetime | None:
    issuer_expires_at = issuer.expires_at if issuer is not None else None
    try:
        return resolve_api_key_expiry(
            role, expires_in_days, settings=get_settings(), issuer_expires_at=issuer_expires_at
        )
    except ApiKeyExpiryError as exc:
        raise ApiKeyAdminError(exc.code, exc.status, exc.message) from exc


async def _locked_descendants(session: AsyncSession, root: TenantApiKey) -> list[TenantApiKey]:
    """v1.6.6 D14: every key issued by ``root`` or by a key below it, whether or not it is still valid.

    Level by level: once a level is locked nobody can add a key below it, so its keys are complete when they are read.
    Only the IDs are read until the size is known, at most one more than allowed. The caller holds the lock of ``root``."""
    visited = {root.key_id}
    found: list[str] = []
    level, depth = [root.key_id], 0
    while level:
        room = CASCADE_MAX_KEYS - len(found) if depth < CASCADE_MAX_DEPTH else 0
        issued = select(TenantApiKey.key_id).where(
            TenantApiKey.issued_by_key_id.in_(level), TenantApiKey.key_id.not_in(visited)
        )
        level = list(await session.scalars(issued.order_by(TenantApiKey.id).limit(room + 1)))
        if len(level) > room:
            limit = f"{CASCADE_MAX_KEYS} keys" if depth < CASCADE_MAX_DEPTH else f"{CASCADE_MAX_DEPTH} levels of keys"
            raise ApiKeyAdminError(
                "cascade_too_large", 409, f"There are more than {limit} below this key. Nothing was revoked."
            )
        for key_id in level:
            await lock_issuer(session, key_id)
        visited.update(level)
        found += level
        depth += 1
    if not found:
        return []
    rows = await session.scalars(  # again, now that all of them are locked
        select(TenantApiKey)
        .where(TenantApiKey.key_id.in_(found))
        .order_by(TenantApiKey.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return list(rows)


def _require_cascade_scope(actor: ApiKeyActor, keys: list[TenantApiKey]) -> None:
    """A tenant administrator cascades only over keys it could revoke one by one; revoked ones count too."""
    if _acts_for_platform(actor):
        return
    outside = [key for key in keys if key.tenant_id != actor.tenant_id or key.role not in TENANT_DELEGABLE_ROLES]
    if outside:
        message = f"The cascade reaches {len(outside)} key(s) that a tenant administrator may not revoke. Nothing was revoked."
        raise ApiKeyAdminError("cascade_scope_conflict", 409, message)


async def _save(session: AsyncSession, key: TenantApiKey, *, commit: bool) -> None:
    """Send every change and its event to the database together; without ``commit`` the caller ends the transaction.
    ``key`` is read back before the commit, so that nothing can fail between a new key and its answer."""
    await session.flush()
    await session.refresh(key)
    if commit:
        await session.commit()


async def issue_api_key(
    session: AsyncSession,
    *,
    actor: ApiKeyActor,
    tenant_id: str,
    name: str,
    role: str,
    expires_in_days: int | None = None,
    prepared: PreparedKey | None = None,
    commit: bool = True,
) -> IssuedKey:
    """Create an active key and its ``api_key.created`` event in one transaction.

    The lifetime follows ``auth.resolve_api_key_expiry`` (``expires_too_far``, ``invalid_expires_in_days``). With
    ``commit=False`` both rows are flushed and the caller commits; show the plaintext only after that commit.

    A key that issues must still be valid inside its lock (``_locked_issuer``; ``invalid_api_key``, ``api_key_expired``).

    With ``prepared`` (platform actors only) the key ID, hash, expiry and issuer are the given ones, nothing is generated
    and ``plaintext`` is blank: the requester has it already. The issuer to lock and check is then ``prepared.issued_by``;
    the actor is only the actor of the event."""
    _require_key_admin(actor)
    _require_scope(actor, tenant_id)
    if prepared is not None and (expires_in_days is not None or not _acts_for_platform(actor)):
        raise ValueError("prepared needs a platform actor and carries its own expiry")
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
    issued_by = issuer_of(actor) if prepared is None else prepared.issued_by
    issuer = await _locked_issuer(session, issued_by)
    plaintext = ""
    if prepared is None:
        expires_at = _expiry(role, expires_in_days, issuer)
        plaintext = generate_api_key()
        values = {
            "key_id": f"key_{uuid.uuid4().hex[:12]}",
            "key_prefix": plaintext[:8],
            "key_hash": hash_api_key(plaintext),
            "expires_at": expires_at,
        }
    else:
        values = {
            "key_id": prepared.key_id,
            "key_prefix": prepared.key_prefix,
            "key_hash": prepared.key_hash,
            "expires_at": prepared.expires_at,
        }
    record = TenantApiKey(
        tenant_id=tenant_id, name=name, role=role, status="active", revoked=False, issued_by_key_id=issued_by, **values
    )
    reason, details = _created_event(actor, record)
    if prepared is not None:
        details["requested_by"] = prepared.requested_by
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
    """Revoke one key, with ``cascade`` also every key below it, and write one ``api_key.revoked`` event per changed key,
    all in one transaction.

    An entry point whose path names a tenant looks the key up in that tenant first (``get_tenant_api_key``) and answers
    404 itself. It then passes ``found.key_id``, never the value from the path: that lookup also accepts the numeric row
    ID, this function does not. Only ``key_id`` is known here, so another tenant's key answers ``cross_tenant_denied``.

    A key is revoked once (D14): for a revoked key nothing changes and no event is written. The row is read again inside
    the lock of the key, so of two requests at the same time the second one sees the first.

    ``cascade`` follows ``issued_by_key_id`` through keys that are revoked or expired too, also from a key that was
    revoked before; ``details.cascade_of`` of the other events is this key. It is all or nothing: ``cascade_too_large``
    and ``cascade_scope_conflict`` (409) name a number of keys, never a key."""
    _require_key_admin(actor)
    await lock_issuer(session, key_id)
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
    descendants = await _locked_descendants(session, key) if cascade else []
    _require_cascade_scope(actor, descendants)
    changed = [item for item in (key, *descendants) if not item.revoked]
    if not changed:
        return RevokeResult(revoked_key_ids=())
    for item in changed:  # all events first: if one fails, the session holds no revoked key without its event
        reason, details = _revoked_event(actor, item)
        if item is not key:
            details["cascade_of"] = key.key_id
        add_governance_event(
            session,
            tenant_id=item.tenant_id,
            user_id=actor.label,
            event_type=API_KEY_REVOKED,
            decision="revoked",
            reason=reason,
            details=details,
        )
    revoked_at = datetime.now(timezone.utc)
    for item in changed:
        item.status = "revoked"
        item.revoked = True
        item.revoked_at = revoked_at
    await _save(session, key, commit=commit)
    return RevokeResult(revoked_key_ids=tuple(item.key_id for item in changed))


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
