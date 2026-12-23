"""Who created each database API key (v1.6.3 plan D6).

v1.6.6 D11: a key issued since v1.6.6 has its issuer in ``issued_by_key_id``: a ``key_id``, or ``env``, ``cli``,
``dashboard:<usr_id>`` or ``auth_disabled``. That column decides; the event only adds its ID and the Dashboard username.

Older keys have ``NULL`` there, so their creator is read back from the ``api_key.created`` governance events. Those
events sit in the audit chain and are never rewritten; this module only reads them. The parsing is deterministic:

* the event for a key is the earliest ``api_key.created`` event of the key's tenant whose ``details.key_id`` names
  the key, or (API events written before v1.6.3, which carried the id only in the text) whose ``reason`` is exactly
  ``API key <key_id> created.``;
* ``details.actor_key_id == "legacy"`` means an environment API key (``API_KEYS``) created it. Which environment key
  it was cannot be told afterwards: every environment key is recorded as ``legacy``, ``demo-key`` included;
* another ``actor_key_id`` is a database API key (``key:<id>``); ``user_id == "cli"`` is the
  ``python -m app.jobs.api_keys`` CLI; any other ``user_id`` is a Dashboard account (``user:<name>``, or the historical
  ``dashboard-admin`` string in ``off`` mode);
* no event (``reason="no_event"``: the key was written outside the application; retention purges never remove
  these events, which carry no ``run_id``), or an event with no actor (``reason="no_actor"``: written while
  ``AUTH_ENABLED=false``, which was the default up to v1.6.2), is ``unknown``.

Operations (``env_created_api_keys``, D7; ``unattributed_api_keys``, D20), the Dashboard Governance page and the CLI
``list`` all use these functions, so they always agree.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.governance_event import GovernanceEvent
from app.models.tenant import TenantApiKey
from app.services.auth import PLATFORM_ROLES, is_key_valid

API_KEY_CREATED = "api_key.created"
ENV_ACTOR_KEY_ID = "legacy"
CLI_ACTOR = "cli"

# v1.6.6 D11: the values of ``TenantApiKey.issued_by_key_id`` that are not a ``key_id``.
ISSUER_ENV = "env"
ISSUER_CLI = "cli"
ISSUER_AUTH_DISABLED = "auth_disabled"
ISSUER_DASHBOARD_PREFIX = "dashboard:"

CREATOR_ENV = "env"
CREATOR_KEY = "key"
CREATOR_USER = "user"
CREATOR_CLI = "cli"
CREATOR_UNKNOWN = "unknown"
CREATOR_KINDS = (CREATOR_ENV, CREATOR_KEY, CREATOR_USER, CREATOR_CLI, CREATOR_UNKNOWN)
UNKNOWN_NO_EVENT_REASON = "no_event"
UNKNOWN_NO_ACTOR_REASON = "no_actor"

ENV_LABEL = "environment key (legacy)"
RUNBOOK_SECTION = "docs/runbook.md § 17 (API keys created with an environment key)"
RUNBOOK_URL = (
    "https://github.com/leo459028/RewardHacking/blob/main/docs/runbook.md"
    "#17-api-keys-created-with-an-environment-key-v163"
)

# API events before v1.6.3 named the key only here; the whole reason must match, so a Dashboard key *name* that
# happens to contain this text ("API key <name> (<role>) issued for tenant ...") never does.
_LEGACY_REASON = re.compile(r"API key (key_[A-Za-z0-9_]+) created\.")


@dataclass(frozen=True)
class KeyCreator:
    """The creator of one API key. ``label`` is what the Dashboard and CLI show."""

    kind: str
    label: str
    actor: str = ""
    event_id: int | None = None
    detail: str = ""
    reason: str = ""  # ``unknown`` only: ``no_event`` or ``no_actor`` (D20)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "actor": self.actor,
            "event_id": self.event_id,
            "detail": self.detail,
            "reason": self.reason,
        }


UNKNOWN_NO_EVENT = KeyCreator(
    kind=CREATOR_UNKNOWN, label="unknown", detail="no api_key.created event found", reason=UNKNOWN_NO_EVENT_REASON
)


def event_key_id(event: GovernanceEvent) -> str | None:
    """The key an ``api_key.created`` event is about, or ``None`` when it names none."""
    details = event.details if isinstance(event.details, dict) else {}
    key_id = details.get("key_id")
    if isinstance(key_id, str) and key_id:
        return key_id
    match = _LEGACY_REASON.fullmatch((event.reason or "").strip())
    return match.group(1) if match else None


def _environment(event_id: int | None) -> KeyCreator:
    return KeyCreator(kind=CREATOR_ENV, label=ENV_LABEL, actor="key:legacy", event_id=event_id)


def _no_actor(event_id: int | None) -> KeyCreator:
    return KeyCreator(
        kind=CREATOR_UNKNOWN,
        label="unknown",
        event_id=event_id,
        detail="the creation event records no actor (created while AUTH_ENABLED=false)",
        reason=UNKNOWN_NO_ACTOR_REASON,
    )


def creator_from_issuer(issuer: str, event: GovernanceEvent | None) -> KeyCreator:
    """v1.6.6 D11: the creator from ``issued_by_key_id``; ``event`` is the key's creation event, if there is one."""
    event_id = event.id if event is not None else None
    if issuer == ISSUER_ENV:
        return _environment(event_id)
    if issuer == ISSUER_AUTH_DISABLED:
        return _no_actor(event_id)
    if issuer == ISSUER_CLI:
        return KeyCreator(kind=CREATOR_CLI, label="cli", actor=CLI_ACTOR, event_id=event_id)
    if issuer.startswith(ISSUER_DASHBOARD_PREFIX):
        recorded = creator_from_event(event) if event is not None else None
        name = recorded.actor if recorded is not None and recorded.kind == CREATOR_USER else issuer
        details = event.details if event is not None and isinstance(event.details, dict) else {}
        requested_by = details.get("requested_by")
        if requested_by not in (None, ""):  # v1.6.6 D13: the actor of this event is the approver, not the creator
            is_user = isinstance(requested_by, str) and re.fullmatch(r"user:[a-z0-9][a-z0-9._@-]{1,63}", requested_by)
            name = requested_by if is_user else issuer
        return KeyCreator(kind=CREATOR_USER, label=name, actor=name, event_id=event_id)
    return KeyCreator(kind=CREATOR_KEY, label=f"key:{issuer}", actor=f"key:{issuer}", event_id=event_id)


def creator_from_event(event: GovernanceEvent) -> KeyCreator:
    details = event.details if isinstance(event.details, dict) else {}
    actor_key_id = details.get("actor_key_id")
    actor_key_id = actor_key_id if isinstance(actor_key_id, str) else ""
    user_id = (event.user_id or "").strip()
    if actor_key_id == ENV_ACTOR_KEY_ID:
        return _environment(event.id)
    if actor_key_id:
        return KeyCreator(kind=CREATOR_KEY, label=f"key:{actor_key_id}", actor=f"key:{actor_key_id}", event_id=event.id)
    if user_id == CLI_ACTOR:
        return KeyCreator(kind=CREATOR_CLI, label="cli", actor=CLI_ACTOR, event_id=event.id)
    if user_id:
        return KeyCreator(kind=CREATOR_USER, label=user_id, actor=user_id, event_id=event.id)
    return _no_actor(event.id)


def attribute_keys(keys: Iterable[TenantApiKey], events: Iterable[GovernanceEvent]) -> dict[str, KeyCreator]:
    """Pure attribution: ``{key_id: KeyCreator}`` for every key, from its issuer or the given events (any order)."""
    first_event: dict[tuple[str, str], GovernanceEvent] = {}
    for event in sorted(events, key=lambda item: (item.id is None, item.id or 0)):
        if event.event_type != API_KEY_CREATED:
            continue
        key_id = event_key_id(event)
        if key_id is None:
            continue
        first_event.setdefault((event.tenant_id, key_id), event)
    result: dict[str, KeyCreator] = {}
    for key in keys:
        event = first_event.get((key.tenant_id, key.key_id))
        if key.issued_by_key_id:
            result[key.key_id] = creator_from_issuer(key.issued_by_key_id, event)
        else:
            result[key.key_id] = creator_from_event(event) if event is not None else UNKNOWN_NO_EVENT
    return result


async def creators_for_keys(session: AsyncSession, keys: Sequence[TenantApiKey]) -> dict[str, KeyCreator]:
    if not keys:
        return {}
    tenants = sorted({key.tenant_id for key in keys})
    events = (
        await session.scalars(
            select(GovernanceEvent)
            .where(GovernanceEvent.event_type == API_KEY_CREATED, GovernanceEvent.tenant_id.in_(tenants))
            .order_by(GovernanceEvent.id)
        )
    ).all()
    return attribute_keys(keys, events)


def is_active(key: TenantApiKey) -> bool:
    return is_key_valid(key)  # v1.6.6 D10: an expired key is not active


async def list_keys_with_creators(
    session: AsyncSession,
    *,
    tenant_id: str | None = None,
    created_by: str | None = None,
    active_only: bool = False,
) -> list[tuple[TenantApiKey, KeyCreator]]:
    """Keys (newest first, then ``key_id``) with their creators, optionally filtered by tenant, kind and status."""
    if created_by is not None and created_by not in CREATOR_KINDS:
        raise ValueError(f"created_by must be one of {', '.join(CREATOR_KINDS)}")
    stmt = select(TenantApiKey)
    if tenant_id is not None:
        stmt = stmt.where(TenantApiKey.tenant_id == tenant_id)
    keys = list((await session.scalars(stmt.order_by(TenantApiKey.id.desc()))).all())
    if active_only:
        keys = [key for key in keys if is_active(key)]
    creators = await creators_for_keys(session, keys)
    rows = [(key, creators[key.key_id]) for key in keys]
    if created_by is not None:
        rows = [row for row in rows if row[1].kind == created_by]
    return rows


async def active_env_created_keys(session: AsyncSession, *, tenant_id: str | None = None) -> list[TenantApiKey]:
    """D7: active database keys an environment key created, sorted by ``key_id`` (Operations and CLI use this)."""
    rows = await list_keys_with_creators(session, tenant_id=tenant_id, created_by=CREATOR_ENV, active_only=True)
    return sorted((key for key, _ in rows), key=lambda key: key.key_id)


async def active_unattributed_keys(
    session: AsyncSession, *, tenant_id: str | None = None
) -> list[tuple[TenantApiKey, KeyCreator]]:
    """D20: active database keys whose creator is ``unknown``, sorted by ``key_id`` (Operations and Dashboard)."""
    rows = await list_keys_with_creators(session, tenant_id=tenant_id, created_by=CREATOR_UNKNOWN, active_only=True)
    return sorted(rows, key=lambda row: row[0].key_id)


# --- v1.6.5 D8: platform-scope audit (read-only) -------------------------------------------------------------------
# ``admin`` and ``super_admin`` keys act on every tenant (Gap 18; the role change is v1.6.6). Nothing here changes a
# permission or writes a row: the CLI ``audit-scope`` and the Operations check ``platform_api_keys`` only list them.
DEFAULT_TENANT = "default"
AUDIT_SCOPE_ROWS = 200


async def active_platform_role_keys(session: AsyncSession) -> list[TenantApiKey]:
    """Active database keys whose role acts on every tenant, sorted by ``(tenant_id, key_id)``."""
    keys = (await session.scalars(select(TenantApiKey).where(TenantApiKey.role.in_(PLATFORM_ROLES)))).all()
    return sorted((key for key in keys if is_active(key)), key=lambda key: (key.tenant_id, key.key_id))


def env_platform_key_entries(raw: str) -> list[dict[str, Any]]:
    """``API_KEYS`` entries with a platform role (``admin`` written out or the role omitted), never the key value.

    Environment keys have no key id, so an entry is named by its 1-based position in ``API_KEYS``."""
    entries: list[dict[str, Any]] = []
    position = 0
    for item in (raw or "").split(","):
        if ":" not in item:
            continue
        parts = [part.strip() for part in item.split(":")]
        if not parts[0] or len(parts) < 2 or not parts[1]:
            continue
        position += 1
        role_written = len(parts) > 2 and bool(parts[2])
        role = parts[2] if role_written else "admin"
        if role in PLATFORM_ROLES:
            entries.append({"entry": position, "tenant_id": parts[1], "role": role, "role_omitted": not role_written})
    return entries


async def cross_tenant_key_activity(session: AsyncSession) -> list[dict[str, Any]]:
    """Governance events written by a database key for a tenant other than the key's own, grouped by key.

    The actor key is ``details.actor_key_id`` (or ``user_id == "key:<id>"``); environment keys (``legacy``) have no
    tenant of their own and are not listed."""
    events = (
        await session.scalars(
            select(GovernanceEvent).where(GovernanceEvent.user_id.like("key:%")).order_by(GovernanceEvent.id)
        )
    ).all()
    actor_ids: dict[int, str] = {}
    for event in events:
        details = event.details if isinstance(event.details, dict) else {}
        actor = details.get("actor_key_id")
        if not isinstance(actor, str) or not actor:
            actor = (event.user_id or "")[len("key:"):]
        if actor and actor != ENV_ACTOR_KEY_ID:
            actor_ids[event.id] = actor
    if not actor_ids:
        return []
    key_rows = (
        await session.scalars(select(TenantApiKey).where(TenantApiKey.key_id.in_(sorted(set(actor_ids.values())))))
    ).all()
    key_tenant = {key.key_id: key for key in key_rows}
    grouped: dict[str, dict[str, Any]] = {}
    for event in events:
        actor = actor_ids.get(event.id)
        key = key_tenant.get(actor or "")
        if key is None or key.tenant_id == event.tenant_id:
            continue
        row = grouped.setdefault(
            key.key_id,
            {
                "actor_key_id": key.key_id,
                "actor_tenant_id": key.tenant_id,
                "actor_role": key.role,
                "event_count": 0,
                "event_tenant_ids": set(),
                "event_types": set(),
                "last_event_id": 0,
            },
        )
        row["event_count"] += 1
        row["event_tenant_ids"].add(event.tenant_id)
        row["event_types"].add(event.event_type)
        row["last_event_id"] = max(row["last_event_id"], event.id)
    result = []
    for key_id in sorted(grouped):
        row = grouped[key_id]
        row["event_tenant_ids"] = sorted(row["event_tenant_ids"])
        row["event_types"] = sorted(row["event_types"])
        result.append(row)
    return result


async def audit_scope(session: AsyncSession, *, env_api_keys: str, env_api_keys_allowed: bool) -> dict[str, Any]:
    """The read-only ``audit-scope`` report (D8). Lists at most ``AUDIT_SCOPE_ROWS`` rows per section; counts are real."""
    keys = await active_platform_role_keys(session)
    env_entries = env_platform_key_entries(env_api_keys)
    activity = await cross_tenant_key_activity(session)
    return {
        "platform_roles": list(PLATFORM_ROLES),
        "database_keys": {
            "count": len(keys),
            "truncated": len(keys) > AUDIT_SCOPE_ROWS,
            "keys": [
                {
                    "key_id": key.key_id,
                    "tenant_id": key.tenant_id,
                    "role": key.role,
                    "name": key.name,
                    "outside_default_tenant": key.tenant_id != DEFAULT_TENANT,
                }
                for key in keys[:AUDIT_SCOPE_ROWS]
            ],
        },
        "environment_keys": {
            "count": len(env_entries),
            "accepted": env_api_keys_allowed,
            "entries": env_entries[:AUDIT_SCOPE_ROWS],
        },
        "cross_tenant_activity": {
            "count": len(activity),
            "truncated": len(activity) > AUDIT_SCOPE_ROWS,
            "keys": activity[:AUDIT_SCOPE_ROWS],
        },
        "notice": "Read-only: nothing was changed. Platform keys (admin, super_admin) act on every tenant; every other key only on its own (docs/security.md).",
    }
