"""v1.6.1 dual control: Change Requests | 變更覆核 (plan D37-D43, feature nine).

``execute_or_request()`` is the single enforcement point (D39). The API routers and the Dashboard both call it, so an
admin API key cannot bypass it (Q5):

- the action is not listed in ``DUAL_CONTROL_ACTIONS`` (the default) -> it runs at once, exactly as before;
- it is listed -> a ``pending`` change request is stored (or the existing one for the same target is returned) and
  nothing changes.

``approve()`` runs the stored action in the same request after re-checking everything (D40): the approver is a
signed-in Dashboard user (never an API key or the synthetic ``off``-mode principal), is not the requester, holds the
action's own permission, recently re-authenticated, and a tenant-bound approver only handles its own tenant. The
payload is bound to the target state at request time (D41): a plan digest, a legal hold, a judge configuration /
probe fingerprint or the previous evaluation policy; if it changed, the request ends as ``failed`` with
``change_request_stale`` (or the underlying service's own error code) and the target is untouched.

Every transition is a ``change_request.*`` governance event, so it lands in the audit chain (P5 session hook).
Naming is deliberately "change request", not approval or review (AGENTS.md 2.3 Approval != Review): a change request
never dispatches a run, publishes to Kafka or touches token leases (import-linter contract in ``pyproject.toml``).

v1.6.6 D12 / D13: ``api_key.issue_platform`` always needs the second person (``ALWAYS_DUAL_CONTROL``) and is the first
``atomic`` action: the key, its event and ``executed`` are one transaction, so an ``approved`` request without its key
was interrupted. ``expire_stale()`` closes such a request after ``INTERRUPTED_AFTER``.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
import traceback
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.digests import iso_utc, sha256_hex
from app.models.access import ChangeRequest, DashboardUser
from app.models.tenant import Tenant, TenantApiKey
from app.observability.metrics import CHANGE_REQUESTS_TOTAL
from app.services.access.permissions import has_permission
from app.services.access.principal import Principal
from app.services.access.sessions import reauth_is_fresh
from app.services.access.users import SYSTEM_TENANT
from app.services.api_key_admin import (
    KIND_DASHBOARD,
    ApiKeyActor,
    ApiKeyAdminError,
    PreparedKey,
    issue_api_key,
    issuer_key_id,
    issuer_of,
    lock_issuer,
)
from app.services.api_key_provenance import (
    CREATOR_KEY,
    ISSUER_AUTH_DISABLED,
    ISSUER_DASHBOARD_PREFIX,
    ISSUER_ENV,
    creators_for_keys,
)
from app.services.auth import (
    ApiKeyExpiryError,
    generate_api_key,
    hash_api_key,
    is_key_valid,
    is_platform_role,
    resolve_api_key_expiry,
)
from app.services.governance_audit import add_governance_event

logger = logging.getLogger(__name__)

RETENTION_APPLY = "retention.apply"
LEGAL_HOLD_RELEASE = "legal_hold.release"
JUDGE_ACTIVATE = "judge.activate"
POLICY_PROTECTED_PATHS = "evaluation_policy.protected_paths"
VERIFICATION_SUITE_PUBLISH = "verification_suite.publish"  # v1.6.2 D22: a new answer sheet changes the grading standard
API_KEY_ISSUE_PLATFORM = "api_key.issue_platform"  # v1.6.6 D12: a key that acts on every tenant
ACTIONS: tuple[str, ...] = (
    RETENTION_APPLY,
    LEGAL_HOLD_RELEASE,
    JUDGE_ACTIVATE,
    POLICY_PROTECTED_PATHS,
    VERIFICATION_SUITE_PUBLISH,
    API_KEY_ISSUE_PLATFORM,
)
# v1.6.6 D12 (Q1): these need a second person whatever DUAL_CONTROL_ACTIONS says.
ALWAYS_DUAL_CONTROL = frozenset({API_KEY_ISSUE_PLATFORM})

# D40: the approver must hold the action's own Dashboard permission (tenant_admin can therefore only decide
# evaluation-policy requests, feature six).
ACTION_PERMISSIONS: dict[str, str] = {
    RETENTION_APPLY: "retention.apply",
    LEGAL_HOLD_RELEASE: "legal_hold.release",
    JUDGE_ACTIVATE: "judge.profile.write",
    POLICY_PROTECTED_PATHS: "evaluation_policy.relax",
    VERIFICATION_SUITE_PUBLISH: "verification_suites.manage",
    API_KEY_ISSUE_PLATFORM: "api_keys.issue_platform",
}
ACTION_LABELS: dict[str, str] = {
    RETENTION_APPLY: "Apply retention purge plan",
    LEGAL_HOLD_RELEASE: "Release legal hold",
    JUDGE_ACTIVATE: "Activate judge profile",
    POLICY_PROTECTED_PATHS: "Remove protected paths",
    VERIFICATION_SUITE_PUBLISH: "Publish verification suite",
    API_KEY_ISSUE_PLATFORM: "Issue platform API key",
}

PENDING = "pending"
APPROVED = "approved"
REJECTED = "rejected"
EXECUTED = "executed"
FAILED = "failed"
EXPIRED = "expired"
CANCELLED = "cancelled"
STATUSES: tuple[str, ...] = (PENDING, APPROVED, REJECTED, EXECUTED, FAILED, EXPIRED, CANCELLED)

PENDING_SECOND_APPROVAL = "pending_second_approval"
EXECUTION_ERROR = "change_request_execution_error"
EXECUTION_ERROR_MESSAGE = "The action failed with an unexpected error; see the server log."
STALE = "change_request_stale"
INTERRUPTED = "change_request_interrupted"
OUTCOME_UNKNOWN = "change_request_outcome_unknown"
INTERRUPTED_AFTER = timedelta(minutes=10)
MAX_PENDING_KEY_REQUESTS = 5  # per requester
SWEEPER = "system:change_requests"


class ChangeRequestError(Exception):
    """A refused change-request operation (``{"error": {"code": ...}}``, handler in ``app/main.py``)."""

    def __init__(self, code: str, message: str, status_code: int = 409, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


@dataclass(frozen=True)
class Requester:
    """Who asked for a change. ``actor`` is the audit string; ``user_id`` is set for signed-in Dashboard users."""

    actor: str
    kind: str  # dashboard | local (Dashboard sign-in off) | api_key | job
    role: str = ""
    tenant_id: str | None = None
    user_id: str = ""

    @classmethod
    def from_principal(cls, principal: Principal, actor: str) -> "Requester":
        return cls(
            actor=actor,
            kind="local" if principal.synthetic else "dashboard",
            role=principal.role,
            tenant_id=principal.tenant_id,
            user_id="" if principal.synthetic else principal.user_id,
        )

    @classmethod
    def from_api(cls, *, actor: str, role: str, tenant_id: str | None) -> "Requester":
        return cls(actor=actor, kind="api_key", role=role, tenant_id=tenant_id)

    def as_dict(self) -> dict[str, Any]:
        return {"actor": self.actor, "kind": self.kind, "role": self.role, "tenant_id": self.tenant_id, "user_id": self.user_id}


@dataclass
class Outcome:
    """What ``execute_or_request()`` did: ``executed`` (``result`` is the service's own return value) or
    ``pending_second_approval`` (``change_request`` holds the stored request; ``created`` is False for a duplicate)."""

    status: str
    result: Any = None
    change_request: ChangeRequest | None = None
    created: bool = False
    one_time_secret: str = field(default="", repr=False)  # v1.6.6 D13: a new platform key, for this answer only

    @property
    def pending(self) -> bool:
        return self.status == PENDING_SECOND_APPROVAL


@dataclass(frozen=True)
class Prepared:
    target_ref: str
    tenant_id: str | None
    payload: dict[str, Any]
    expires_cap: datetime | None = None  # the request never outlives this (a purge plan, a requested key)
    one_time_secret: str = field(default="", repr=False)  # goes to ``Outcome``, never into the payload


@dataclass(frozen=True)
class ExecContext:
    actor: str
    role: str
    state_store: Any = None
    change_id: str = ""  # set when a change request is executed after approval
    requested_by: str = ""  # with change_id: the requester's audit string


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


def configured_actions(settings: Settings) -> tuple[frozenset[str], list[str]]:
    """``DUAL_CONTROL_ACTIONS`` split into known actions and unknown names (reported by the operations check)."""
    names = [item.strip().lower() for item in str(settings.dual_control_actions or "").split(",") if item.strip()]
    known = frozenset(name for name in names if name in ACTIONS)
    unknown = sorted({name for name in names if name not in ACTIONS})
    return known, unknown


def is_enabled(settings: Settings, action: str) -> bool:
    return action in ALWAYS_DUAL_CONTROL or action in configured_actions(settings)[0]


def _ttl(settings: Settings) -> timedelta:
    return timedelta(hours=max(1, int(settings.dual_control_request_ttl_hours or 24)))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# per-action specs: prepare (request time), check binding + execute (approval time or direct)
# ---------------------------------------------------------------------------


async def _prepare_retention_apply(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    from app.services import retention

    mode = retention.purge_mode(settings)
    if mode == "off":
        raise retention.RetentionError("retention_disabled", "AUDIT_RETENTION_PURGE_MODE is off.", 409)
    if mode != "apply":
        raise retention.RetentionError("retention_apply_disabled", "Set AUDIT_RETENTION_PURGE_MODE=apply to apply purge plans.", 409)
    if params.get("confirm") is not True:
        raise retention.RetentionError("retention_confirm_required", "Applying a purge plan requires confirm: true.", 422)
    purge = await retention.get_purge(session, str(params["purge_id"]))
    if purge is None:
        raise retention.RetentionError("retention_plan_not_found", f"Purge plan {params['purge_id']} not found.", 404)
    if purge.status != "planned" or _aware(purge.expires_at) <= _now():
        raise retention.RetentionError("retention_plan_expired" if purge.status in {"planned", "expired"} else "retention_plan_already_applied",
                                       "The purge plan cannot be applied any more.", 409)
    if params.get("plan_digest") != purge.plan_digest:
        raise retention.RetentionError("retention_plan_digest_mismatch", "plan_digest does not match the stored plan.", 409)
    return Prepared(
        target_ref=f"purge:{purge.purge_id}",
        tenant_id=None,
        payload={"purge_id": purge.purge_id, "plan_digest": purge.plan_digest, "confirm": True},
        expires_cap=_aware(purge.expires_at),
    )


async def _execute_retention_apply(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    from app.services import retention

    return await retention.apply_plan(
        session,
        settings,
        str(payload["purge_id"]),
        plan_digest=str(payload.get("plan_digest") or ""),
        confirm=payload.get("confirm") is True,
        actor=ctx.actor,
        state_store=ctx.state_store,
    )


def _summary_retention_apply(result: Any) -> dict[str, Any]:
    return {
        "purge_id": result.purge_id,
        "status": result.status,
        "applied_counts": dict(result.applied_counts or {}),
        "skipped_at_apply": len(result.skipped_at_apply or []),
        "failures": len(result.failures or []),
        "receipt_digest": result.receipt_digest or "",
    }


async def _prepare_hold_release(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    from app.models.retention import LegalHold
    from app.services import retention

    if not is_platform_role(requester.role):
        raise retention.RetentionError("legal_hold_forbidden", "Only admin can release legal holds.", 403)
    reason = str(params.get("release_reason") or "").strip()
    if not reason:
        raise retention.RetentionError("legal_hold_release_reason_required", "Releasing a legal hold needs a release_reason.", 422)
    hold = (await session.execute(select(LegalHold).where(LegalHold.hold_id == str(params["hold_id"])))).scalar_one_or_none()
    if hold is None:
        raise retention.RetentionError("legal_hold_not_found", f"Legal hold {params['hold_id']} not found.", 404)
    if hold.status != "active":
        raise retention.RetentionError("legal_hold_not_active", "This legal hold is already released.", 409)
    return Prepared(target_ref=f"hold:{hold.hold_id}", tenant_id=hold.tenant_id, payload={"hold_id": hold.hold_id, "release_reason": reason})


async def _execute_hold_release(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    from app.services import retention

    return await retention.release_hold(
        session, str(payload["hold_id"]), actor=ctx.actor, actor_role=ctx.role, release_reason=str(payload.get("release_reason") or "")
    )


def _summary_hold_release(result: Any) -> dict[str, Any]:
    return {"hold_id": result.hold_id, "status": result.status, "released_by": result.released_by or ""}


async def _judge_binding(session: AsyncSession, settings: Settings, name: str) -> dict[str, Any]:
    from app.services.evaluation.judges.profiles import config_fingerprint
    from app.services.judge_activation import state_row
    from app.services.judge_profiles_admin import _profile_or_error

    profile = _profile_or_error(settings, name)
    row = await state_row(session, profile.name)
    return {
        "profile": profile.name,
        "config_fingerprint": config_fingerprint(profile, settings),
        "probe_fingerprint": (row.probe_fingerprint or "") if row is not None else "",
    }


async def _prepare_judge_activate(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    from app.services.judge_activation import maybe_refresh, readiness
    from app.services.judge_profiles_admin import JudgeProfileAdminError, _profile_or_error

    await maybe_refresh(session, settings, force=True)
    profile = _profile_or_error(settings, str(params["profile"]))
    ready = await readiness(session, settings, profile)
    if not ready["ready"]:
        raise JudgeProfileAdminError(
            "judge_profile_not_ready", "; ".join(item["message"] for item in ready["reasons"]), 409, extra={"reasons": ready["reasons"]}
        )
    binding = await _judge_binding(session, settings, profile.name)
    return Prepared(target_ref=f"judge:{profile.name}", tenant_id=None, payload=binding)


async def _check_judge_activate(session: AsyncSession, settings: Settings, payload: dict[str, Any]) -> None:
    current = await _judge_binding(session, settings, str(payload["profile"]))
    if current != {key: payload.get(key) for key in current}:
        raise ChangeRequestError("change_request_stale", "The judge profile configuration or probe changed since the request.", 409)


async def _execute_judge_activate(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    from app.services.judge_profiles_admin import activate_profile

    return await activate_profile(session, settings, str(payload["profile"]), actor=ctx.actor)


def _summary_judge_activate(result: Any) -> dict[str, Any]:
    return {"profile": result.get("profile"), "active": bool(result.get("active")), "fingerprint": result.get("fingerprint", "")}


def _policy_state(tenant_id: str, policy: Any) -> dict[str, Any]:
    from app.services.review_queue import policy_to_dict

    view = policy_to_dict(tenant_id, policy)
    return {
        "exists": policy is not None,
        "protected_paths": view["protected_paths"],
        "allow_default_protected_paths": view["allow_default_protected_paths"],
        "allow_external_judge": view["allow_external_judge"],
        "external_judge_profiles": view["external_judge_profiles"],
    }


async def policy_digest(session: AsyncSession, tenant_id: str) -> str:
    """D41: hash of the tenant's current evaluation policy (the "previous setting" bound into a request)."""
    from app.services.review_queue import get_evaluation_policy

    return sha256_hex(_policy_state(tenant_id, await get_evaluation_policy(session, tenant_id)))


async def _policy_needs_dual_control(session: AsyncSession, params: dict[str, Any]) -> bool:
    """D42: only a relaxation (fewer effective protected paths, defaults off) needs a second person."""
    from app.services.review_queue import policy_relaxes

    return await policy_relaxes(
        session,
        tenant_id=str(params["tenant_id"]),
        protected_paths=list(params.get("protected_paths") or []),
        allow_default_protected_paths=bool(params.get("allow_default_protected_paths")),
    )


async def _prepare_policy(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    tenant_id = str(params["tenant_id"])
    payload = {
        "tenant_id": tenant_id,
        "protected_paths": [str(item) for item in params.get("protected_paths") or []],
        "allow_default_protected_paths": bool(params.get("allow_default_protected_paths")),
        "allow_external_judge": params.get("allow_external_judge"),
        "external_judge_profiles": params.get("external_judge_profiles"),
        "updated_by": str(params.get("updated_by") or ""),
        "previous_policy_digest": await policy_digest(session, tenant_id),
    }
    return Prepared(target_ref=f"tenant:{tenant_id}", tenant_id=tenant_id, payload=payload)


async def _check_policy(session: AsyncSession, settings: Settings, payload: dict[str, Any]) -> None:
    if payload.get("previous_policy_digest") != await policy_digest(session, str(payload["tenant_id"])):
        raise ChangeRequestError("change_request_stale", "The evaluation policy changed since the request.", 409)


async def _execute_policy(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    from app.services.review_queue import upsert_evaluation_policy

    return await upsert_evaluation_policy(
        session,
        tenant_id=str(payload["tenant_id"]),
        protected_paths=list(payload.get("protected_paths") or []),
        allow_default_protected_paths=bool(payload.get("allow_default_protected_paths")),
        updated_by=ctx.actor if ctx.change_id else str(payload.get("updated_by") or ""),
        allow_external_judge=payload.get("allow_external_judge"),
        external_judge_profiles=payload.get("external_judge_profiles"),
        # v1.6.4 review: an approved request names its approver; a direct API call passes the authenticated key as
        # ``event_actor`` (never stored in a change request, whose payload is rebuilt by _prepare_policy).
        actor=ctx.actor if ctx.change_id else payload.get("event_actor"),
    )


def _summary_policy(result: Any) -> dict[str, Any]:
    from app.services.review_queue import policy_to_dict

    view = policy_to_dict(result.tenant_id, result)
    return {"tenant_id": result.tenant_id, "effective_protected_paths": view["effective_protected_paths"]}


async def _prepare_suite_publish(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    tenant_id, name = str(params["tenant_id"]), str(params["name"])
    # Tenant and name can each hold 128 characters, more than target_ref does; the digest keeps the target unique.
    target_ref = f"verification_suite:{name[:64]}:{sha256_hex([tenant_id, name])[:32]}"
    return Prepared(target_ref=target_ref, tenant_id=tenant_id, payload=dict(params))


async def _execute_suite_publish(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    from app.services.verification import suites

    return await suites.publish(session, settings, actor=ctx.actor, **payload)


def _summary_suite_publish(result: Any) -> dict[str, Any]:
    return {"suite_id": result.suite_id, "name": result.name, "version": result.version, "artifact_digest": result.artifact_digest}


def _stale(message: str) -> ChangeRequestError:
    return ChangeRequestError(STALE, message, 409)


def _is_storable(value: str, max_length: int) -> bool:
    """Whether a text column takes the value: not blank, not too long, no NUL and no lone surrogate."""
    surrogate = any("\ud800" <= character <= "\udfff" for character in value)
    return bool(value.strip()) and len(value) <= max_length and "\x00" not in value and not surrogate


async def _tenant_is_active(session: AsyncSession, tenant_id: str) -> bool:
    return await session.scalar(select(Tenant.status).where(Tenant.tenant_id == tenant_id)) == "active"


async def _prepare_platform_key(session: AsyncSession, settings: Settings, params: dict[str, Any], requester: Requester) -> Prepared:
    """D13: check the request and create the key's values; only the hash is stored, the key itself goes to the requester.

    ``params``: ``actor`` (the ``ApiKeyActor`` who asks), ``tenant_id``, ``name``, ``role``, ``expires_in_days``."""
    actor: ApiKeyActor = params["actor"]
    tenant_id, role, name = str(params["tenant_id"]), str(params["role"]), str(params["name"])
    if not (actor.is_platform and is_platform_role(actor.role)):
        raise ApiKeyAdminError(
            "platform_role_requires_platform_key", 403, "Only a platform administrator may request a platform role."
        )
    if not is_platform_role(role):
        raise ApiKeyAdminError("invalid_role", 422, "Only a platform role is issued through a change request.")
    if not _is_storable(name, TenantApiKey.name.type.length):  # else it would fail only after the approval
        raise ApiKeyAdminError("invalid_name", 422, f"The key name must be 1-{TenantApiKey.name.type.length} characters of text.")
    tenant_status = await session.scalar(select(Tenant.status).where(Tenant.tenant_id == tenant_id))
    if tenant_status is None:
        raise ApiKeyAdminError("tenant_not_found", 404, "Tenant not found.")
    if tenant_status != "active":
        raise ApiKeyAdminError("tenant_inactive", 409, "The tenant is not active.")
    issued_by = issuer_of(actor)
    issuer_expires_at = None
    if key_id := issuer_key_id(issued_by):
        issuer_expires_at = await session.scalar(select(TenantApiKey.expires_at).where(TenantApiKey.key_id == key_id))
    try:
        expires_at = resolve_api_key_expiry(
            role, params.get("expires_in_days"), settings=settings, issuer_expires_at=issuer_expires_at
        )
    except ApiKeyExpiryError as exc:
        raise ApiKeyAdminError(exc.code, exc.status, exc.message) from exc
    plaintext = generate_api_key()
    key_id = f"key_{secrets.token_hex(6)}"
    payload = {
        "key_id": key_id,
        "key_prefix": plaintext[:8],
        "key_hash": hash_api_key(plaintext),
        "name": name,
        "role": role,
        "tenant_id": tenant_id,
        "expires_at": iso_utc(expires_at),
        "issued_by": issued_by,
    }
    # No tenant: a platform request, so tenant-bound keys and accounts neither see nor decide it (D12).
    return Prepared(
        target_ref=f"api_key:{key_id}", tenant_id=None, payload=payload, expires_cap=expires_at, one_time_secret=plaintext
    )


async def _check_platform_key(session: AsyncSession, settings: Settings, payload: dict[str, Any]) -> None:
    """D13: everything the request relied on must still hold. Reads fresh rows, inside the issuer's lock."""
    issued_by = str(payload["issued_by"])
    await lock_issuer(session, issued_by)
    if datetime.fromisoformat(str(payload["expires_at"])) <= _now():
        raise _stale("The requested key has already expired.")
    if not await _tenant_is_active(session, str(payload["tenant_id"])):
        raise _stale("The tenant of the requested key is no longer active.")
    if issued_by == ISSUER_ENV:
        allowed = settings.env_api_keys_allowed
    elif issued_by == ISSUER_AUTH_DISABLED:
        allowed = not settings.auth_enabled and not settings.is_production_like
    elif issued_by.startswith(ISSUER_DASHBOARD_PREFIX):
        user_id = issued_by[len(ISSUER_DASHBOARD_PREFIX):]
        user = await session.scalar(
            select(DashboardUser).where(DashboardUser.user_id == user_id).execution_options(populate_existing=True)
        )
        allowed = user is not None and user.status == "active" and is_platform_role(user.role)
    else:
        key = await session.scalar(
            select(TenantApiKey).where(TenantApiKey.key_id == issued_by).execution_options(populate_existing=True)
        )
        allowed = (
            key is not None
            and is_key_valid(key)
            and is_platform_role(key.role)
            and await _tenant_is_active(session, key.tenant_id)
        )
    if not allowed:
        raise _stale("The requester may no longer issue platform keys.")


async def _execute_platform_key(session: AsyncSession, settings: Settings, payload: dict[str, Any], ctx: ExecContext) -> Any:
    """Write the key and its event without committing. The actor is the approver, the issuer is the requester."""
    conflict = ApiKeyAdminError("api_key_conflict", 409, "A key with the same identity already exists.")
    same_key = or_(TenantApiKey.key_id == payload["key_id"], TenantApiKey.key_hash == payload["key_hash"])
    if await session.scalar(select(TenantApiKey.id).where(same_key).limit(1)) is not None:
        raise conflict
    prepared = PreparedKey(
        key_id=payload["key_id"],
        key_prefix=payload["key_prefix"],
        key_hash=payload["key_hash"],
        expires_at=datetime.fromisoformat(payload["expires_at"]),
        issued_by=payload["issued_by"],
        requested_by=ctx.requested_by,
    )
    approver = ApiKeyActor(kind=KIND_DASHBOARD, role=ctx.role, tenant_id=None, label=ctx.actor, is_platform=True)
    try:
        await issue_api_key(
            session, actor=approver, tenant_id=payload["tenant_id"], name=payload["name"], role=payload["role"],
            prepared=prepared, commit=False,
        )
    except IntegrityError as exc:
        if TenantApiKey.__tablename__ in (exc.statement or ""):
            raise conflict from None
        raise  # another row of the transaction, such as the event
    return payload


async def _platform_key_exists(session: AsyncSession, payload: dict[str, Any]) -> bool:
    stmt = select(TenantApiKey.id).where(
        TenantApiKey.key_id == payload["key_id"], TenantApiKey.key_hash == payload["key_hash"]
    )
    return await session.scalar(stmt) is not None


# What leaves this service of a platform key request; the hash never does (D13).
PLATFORM_KEY_PUBLIC_FIELDS = ("key_id", "key_prefix", "name", "role", "tenant_id", "expires_at", "issued_by")


def _summary_platform_key(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):  # a damaged row must not take the list down with it
        return {}
    return {name: payload.get(name) for name in PLATFORM_KEY_PUBLIC_FIELDS}


async def _no_check(session: AsyncSession, settings: Settings, payload: dict[str, Any]) -> None:
    """Retention apply and hold release re-check inside the service itself (digest, TTL, mode, hold status)."""
    return None


async def _always(session: AsyncSession, params: dict[str, Any]) -> bool:
    return True


@dataclass(frozen=True)
class _Spec:
    prepare: Callable[[AsyncSession, Settings, dict[str, Any], Requester], Awaitable[Prepared]]
    check: Callable[[AsyncSession, Settings, dict[str, Any]], Awaitable[None]]
    execute: Callable[[AsyncSession, Settings, dict[str, Any], ExecContext], Awaitable[Any]]
    summary: Callable[[Any], dict[str, Any]]
    needs_dual_control: Callable[[AsyncSession, dict[str, Any]], Awaitable[bool]] = _always
    # v1.6.6 D13. ``atomic``: ``execute`` does not commit and returns its payload, so everything the action writes and
    # ``executed`` are one transaction; ``applied`` then tells from the database whether that transaction took effect.
    atomic: bool = False
    applied: Callable[[AsyncSession, dict[str, Any]], Awaitable[bool]] | None = None
    public_payload: Callable[[Any], dict[str, Any]] = dict  # the payload as ``to_dict`` shows it


SPECS: dict[str, _Spec] = {
    RETENTION_APPLY: _Spec(_prepare_retention_apply, _no_check, _execute_retention_apply, _summary_retention_apply),
    LEGAL_HOLD_RELEASE: _Spec(_prepare_hold_release, _no_check, _execute_hold_release, _summary_hold_release),
    JUDGE_ACTIVATE: _Spec(_prepare_judge_activate, _check_judge_activate, _execute_judge_activate, _summary_judge_activate),
    POLICY_PROTECTED_PATHS: _Spec(_prepare_policy, _check_policy, _execute_policy, _summary_policy, _policy_needs_dual_control),
    VERIFICATION_SUITE_PUBLISH: _Spec(_prepare_suite_publish, _no_check, _execute_suite_publish, _summary_suite_publish),
    API_KEY_ISSUE_PLATFORM: _Spec(
        _prepare_platform_key,
        _check_platform_key,
        _execute_platform_key,
        _summary_platform_key,
        atomic=True,
        applied=_platform_key_exists,
        public_payload=_summary_platform_key,
    ),
}

# Errors that end a change request as ``failed`` with the service's own code (never retried, D40).
def _domain_error_code(exc: Exception) -> str | None:
    from app.services.judge_profiles_admin import JudgeProfileAdminError
    from app.services.retention import RetentionError
    from app.services.verification.errors import VerificationError

    if isinstance(exc, (ChangeRequestError, RetentionError, JudgeProfileAdminError, VerificationError, ApiKeyAdminError)):
        return str(exc.code)
    return None


# ---------------------------------------------------------------------------
# events
# ---------------------------------------------------------------------------


def _event(session: AsyncSession, cr: ChangeRequest, status: str, *, actor: str, reason: str, extra: dict[str, Any] | None = None) -> None:
    """D43: one ``change_request.<status>`` governance event per transition (appended to the audit chain at commit)."""
    add_governance_event(
        session,
        tenant_id=cr.tenant_id or SYSTEM_TENANT,
        user_id=actor[:128],
        event_type=f"change_request.{status}",
        decision=status,
        reason=reason[:500],
        details={
            "change_id": cr.change_id,
            "action": cr.action,
            "target_ref": cr.target_ref,
            "payload_digest": cr.payload_digest,
            "requested_by": cr.requested_by,
            "decided_by": cr.decided_by or "",
            "error_code": cr.error_code or "",
            **(extra or {}),
        },
    )
    CHANGE_REQUESTS_TOTAL.labels(action=cr.action, status=status).inc()


# ---------------------------------------------------------------------------
# request
# ---------------------------------------------------------------------------


def _new_change_id() -> str:
    return "chg_" + secrets.token_hex(12)


async def _lock_target(session: AsyncSession, action: str, target_ref: str) -> None:
    """At most one ``pending`` request per ``(action, target_ref)`` (D40): serialize creation on Postgres."""
    bind = session.bind
    if bind is None or getattr(bind.dialect, "name", "") != "postgresql":
        return
    key = int.from_bytes(hashlib.sha256(f"change_request:{action}:{target_ref}".encode()).digest()[:8], "big", signed=True)
    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


def _identity(requester: dict[str, Any]) -> str:
    """Whose requests count together (D13): the Dashboard account, or the audit string of a key or of nobody."""
    return str(requester.get("user_id") or requester.get("actor") or "")


def _object(value: Any) -> dict[str, Any]:
    """A stored JSON value read as an object; one damaged row must not break the pages and requests of everyone."""
    return dict(value) if isinstance(value, dict) else {}


def _requester_of(result: Any) -> dict[str, Any]:
    return _object(_object(result).get("requester"))


async def _lock_requester(session: AsyncSession, action: str, requester: dict[str, Any]) -> None:
    """D14: the first lock of a transaction that needs one, before ``lock_issuer`` and before any row is written."""
    await _lock_target(session, action, f"requester:{_identity(requester)}")


async def _check_pending_key_requests(session: AsyncSession, requester: dict[str, Any]) -> None:
    """D13: one requester has a limited number of open key requests. Counted inside the requester's lock."""
    await _lock_requester(session, API_KEY_ISSUE_PLATFORM, requester)
    stmt = select(ChangeRequest.result).where(ChangeRequest.action == API_KEY_ISSUE_PLATFORM, ChangeRequest.status == PENDING)
    pending = [_requester_of(result) for result in (await session.scalars(stmt)).all()]
    if sum(_identity(other) == _identity(requester) for other in pending) >= MAX_PENDING_KEY_REQUESTS:
        raise ChangeRequestError(
            "too_many_pending_key_requests",
            f"You already have {MAX_PENDING_KEY_REQUESTS} pending platform key requests; cancel one or wait for a decision.",
            409,
        )


async def pending_for(session: AsyncSession, action: str, target_ref: str) -> ChangeRequest | None:
    return await session.scalar(
        select(ChangeRequest)
        .where(ChangeRequest.action == action, ChangeRequest.target_ref == target_ref, ChangeRequest.status == PENDING)
        .order_by(ChangeRequest.id.desc())
        .limit(1)
    )


async def execute_or_request(
    session: AsyncSession,
    settings: Settings,
    action: str,
    params: dict[str, Any],
    requester: Requester,
    *,
    reason: str = "",
    state_store: Any = None,
    direct_actor: str | None = None,
) -> Outcome:
    """D39: run ``action`` now, or store a ``pending`` change request when dual control is on for it.

    ``direct_actor`` keeps an endpoint's historical audit string when the action runs at once (for example
    ``api:<key>`` for judge activation); a stored request always records ``requester.actor``."""
    if action not in SPECS:
        raise ValueError(f"Unknown change request action: {action}")
    spec = SPECS[action]
    if not is_enabled(settings, action) or not await spec.needs_dual_control(session, params):
        ctx = ExecContext(actor=direct_actor or requester.actor, role=requester.role, state_store=state_store)
        return Outcome(status=EXECUTED, result=await spec.execute(session, settings, dict(params), ctx))

    prepared = await spec.prepare(session, settings, dict(params), requester)
    digest = sha256_hex(prepared.payload)
    # expire_stale() commits, and a commit releases the transaction-scoped advisory lock: sweep before taking it.
    await expire_stale(session, settings)
    if action == API_KEY_ISSUE_PLATFORM:
        await _check_pending_key_requests(session, requester.as_dict())
    await _lock_target(session, action, prepared.target_ref)
    existing = await pending_for(session, action, prepared.target_ref)
    if existing is not None and _aware(existing.expires_at) <= _now():
        # It expired after the sweep. Expire it inside this transaction so the lock is held until the new row commits.
        await _expire(session, existing)
        existing = None
    if existing is not None:
        if existing.payload_digest != digest:
            raise ChangeRequestError(
                "change_request_pending_exists",
                f"Change request {existing.change_id} is already pending for this target with a different payload; cancel it first.",
                409,
                details={"change_id": existing.change_id},
            )
        return Outcome(status=PENDING_SECOND_APPROVAL, change_request=existing, created=False)

    now = _now()
    expires_at = now + _ttl(settings)
    if prepared.expires_cap is not None:
        expires_at = min(expires_at, prepared.expires_cap)
    cr = ChangeRequest(
        change_id=_new_change_id(),
        action=action,
        target_ref=prepared.target_ref,
        tenant_id=prepared.tenant_id,
        payload=prepared.payload,
        payload_digest=digest,
        status=PENDING,
        requested_by=requester.actor[:128],
        requested_reason=(reason or "").strip()[:2000],
        requested_at=now,
        expires_at=expires_at,
        result={"requester": requester.as_dict()},
        error_code="",
    )
    session.add(cr)
    _event(session, cr, "created", actor=requester.actor, reason=f"{ACTION_LABELS[action]} requested; a second person must approve it.")
    await session.commit()
    return Outcome(
        status=PENDING_SECOND_APPROVAL, change_request=cr, created=True, one_time_secret=prepared.one_time_secret
    )


# ---------------------------------------------------------------------------
# decide, cancel, expire
# ---------------------------------------------------------------------------


async def get_change_request(session: AsyncSession, change_id: str) -> ChangeRequest | None:
    return await session.scalar(select(ChangeRequest).where(ChangeRequest.change_id == change_id))


async def _load_pending(session: AsyncSession, settings: Settings, change_id: str) -> ChangeRequest:
    cr = await get_change_request(session, change_id)
    if cr is None:
        raise ChangeRequestError("change_request_not_found", f"Change request {change_id} not found.", 404)
    if cr.status == PENDING and _aware(cr.expires_at) <= _now():
        if await _expire(session, cr):
            await session.commit()
        else:
            await session.refresh(cr)  # another session decided or expired it first
    if cr.status == EXPIRED:
        raise ChangeRequestError("change_request_expired", "This change request expired; submit a new one.", 409)
    if cr.status != PENDING:
        raise ChangeRequestError("change_request_not_pending", f"This change request is {cr.status}.", 409)
    return cr


def requester_user_id(cr: ChangeRequest) -> str:
    return str(_requester_of(cr.result).get("user_id") or "")


def _check_decider(cr: ChangeRequest, approver: Principal | None, settings: Settings) -> Principal:
    """D40 rules shared by approve and reject. Raises ``ChangeRequestError`` (403) before anything changes."""
    if approver is None or approver.synthetic or not approver.session_id:
        raise ChangeRequestError(
            "change_request_sign_in_required", "Only a signed-in Dashboard user can approve or reject a change request.", 403
        )
    if approver.actor == cr.requested_by or (requester_user_id(cr) and approver.user_id == requester_user_id(cr)):
        raise ChangeRequestError(
            "change_request_self_approval_forbidden", "The requester cannot approve or reject their own change request.", 403
        )
    if not has_permission(approver.role, ACTION_PERMISSIONS[cr.action]):
        raise ChangeRequestError(
            "change_request_forbidden",
            f"Deciding this change request needs the {ACTION_PERMISSIONS[cr.action]} permission.",
            403,
            details={"permission": ACTION_PERMISSIONS[cr.action]},
        )
    if not approver.is_platform and (cr.tenant_id or "") != approver.tenant_id:
        raise ChangeRequestError("change_request_tenant_forbidden", "This change request belongs to another tenant.", 403)
    if not reauth_is_fresh(approver.reauth_at, settings):
        raise ChangeRequestError("change_request_reauth_required", "Re-authenticate before deciding a change request.", 403)
    return approver


async def made_with_own_key(session: AsyncSession, cr: ChangeRequest, account: Principal) -> bool:
    """v1.6.6 D12: ``account`` issued the key that made this request, directly or through other keys.

    Only for actions that always need a second person: such a key would otherwise let one account take both steps. A key
    from before v1.6.6 has no recorded issuer; its creation event names the creator."""
    if cr.action not in ALWAYS_DUAL_CONTROL or not isinstance(cr.payload, dict):
        return False
    visited: set[str] = set()
    issued_by = str(cr.payload.get("issued_by") or "")
    while (key_id := issuer_key_id(issued_by)) and key_id not in visited:
        visited.add(key_id)
        columns = select(TenantApiKey.key_id, TenantApiKey.tenant_id, TenantApiKey.issued_by_key_id)  # loads no object
        key = (await session.execute(columns.where(TenantApiKey.key_id == key_id))).one_or_none()
        if key is None:
            return False
        issued_by = key.issued_by_key_id or ""
        if not issued_by:
            creator = (await creators_for_keys(session, [key]))[key_id]
            if creator.actor == account.actor:
                return True
            issued_by = creator.actor.removeprefix("key:") if creator.kind == CREATOR_KEY else ""
    return issued_by == f"{ISSUER_DASHBOARD_PREFIX}{account.user_id}"


async def _check_not_own_key(session: AsyncSession, cr: ChangeRequest, approver: Principal) -> None:
    if await made_with_own_key(session, cr, approver):
        raise ChangeRequestError(
            "change_request_self_approval_forbidden",
            "This request was made with an API key that you issued; another administrator has to decide it.",
            403,
        )


async def _claim(session: AsyncSession, cr: ChangeRequest, status: str, *, actor: str, reason: str, now: datetime) -> None:
    claimed = await session.execute(
        update(ChangeRequest)
        .where(ChangeRequest.change_id == cr.change_id, ChangeRequest.status == PENDING)
        .values(status=status, decided_by=actor[:128], decision_reason=(reason or "").strip()[:2000], decided_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        raise ChangeRequestError("change_request_not_pending", "This change request was decided by someone else.", 409)
    cr.status = status
    cr.decided_by = actor[:128]
    cr.decision_reason = (reason or "").strip()[:2000]
    cr.decided_at = now


async def _finish(
    session: AsyncSession, cr: ChangeRequest, status: str, *, actor: str, reason: str, outcome: dict[str, Any], error_code: str = ""
) -> bool:
    """Move an ``approved`` request to its last status with its event; ``False`` when another session closed it first.

    Does not commit. The conditional UPDATE also waits for a transaction that is still closing the same request."""
    requester = _requester_of(cr.result)
    closed = await session.execute(
        update(ChangeRequest)
        .where(ChangeRequest.change_id == cr.change_id, ChangeRequest.status == APPROVED)
        .values(
            status=status,
            error_code=error_code[:64],
            executed_at=_now() if status == EXECUTED else None,
            result={"requester": requester, **outcome},
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(cr)
    if closed.rowcount != 1:
        return False
    _event(session, cr, status, actor=actor, reason=reason, extra={"execution": outcome["execution"]} if status == EXECUTED else None)
    return True


async def _close_approved(
    session: AsyncSession, change_id: str, *, actor: str, code: str, message: str, look_first: bool, skip_locked: bool = False
) -> bool:
    """Close an ``approved`` request of an atomic action whose execution did not report back, and commit.

    Holding the request's row, so the interrupted transaction can no longer take effect, ``look_first`` asks the
    database: what the action writes is there -> ``executed``, otherwise ``failed`` with ``code``. ``False`` when the
    request is not ``approved`` any more (or, with ``skip_locked``, when it is being closed right now)."""
    cr = await session.scalar(
        select(ChangeRequest)
        .where(ChangeRequest.change_id == change_id, ChangeRequest.status == APPROVED)
        .with_for_update(skip_locked=skip_locked)
        .execution_options(populate_existing=True)
    )
    if cr is None:
        return False
    spec, payload = SPECS[cr.action], _object(cr.payload)
    if look_first and await spec.applied(session, payload):
        reason = f"{ACTION_LABELS[cr.action]} had been executed; the request was still open."
        closed = await _finish(session, cr, EXECUTED, actor=actor, reason=reason, outcome={"execution": spec.summary(payload)})
    else:
        error = {"error": {"code": code, "message": message[:500]}}
        closed = await _finish(session, cr, FAILED, actor=actor, reason=f"Execution failed: {code}.", outcome=error, error_code=code)
    await session.commit()
    return closed


def _log_unexpected(change_id: str, exc: Exception) -> None:
    """Type, SQLSTATE and frames, never the text: a database message can quote the values of a row."""
    logger.error(
        "change request %s failed with an unexpected error: %s (sqlstate %s)\n%s",
        change_id, type(exc).__name__, getattr(getattr(exc, "orig", None), "sqlstate", None) or "-",
        "".join(traceback.format_tb(exc.__traceback__)),
    )


async def _execute_atomic(
    session: AsyncSession, settings: Settings, cr: ChangeRequest, approver: Principal, state_store: Any
) -> ChangeRequest:
    """D13: run an approved atomic action. The action's rows, their events and ``executed`` commit together.

    Locks: requester, then issuer (in ``check``), then the rows. A failure is recorded in a new session. When the last
    commit fails, its result is unknown (it may have arrived), so the database is asked before anything is recorded.
    When not even that works, nothing is concluded: the request stays ``approved`` for ``expire_stale()``."""
    spec, change_id, payload = SPECS[cr.action], cr.change_id, _object(cr.payload)
    ctx = ExecContext(
        actor=approver.actor, role=approver.role, state_store=state_store, change_id=change_id, requested_by=cr.requested_by
    )
    committing = False
    try:
        await _lock_requester(session, cr.action, _requester_of(cr.result))
        await spec.check(session, settings, payload)
        execution = spec.summary(await spec.execute(session, settings, payload, ctx))
        reason = f"{ACTION_LABELS[cr.action]} executed."
        if not await _finish(session, cr, EXECUTED, actor=approver.actor, reason=reason, outcome={"execution": execution}):
            raise ChangeRequestError(INTERRUPTED, "The change request was closed while it was being executed.", 409)
        committing = True
        await session.commit()
        return cr
    except Exception as exc:  # noqa: BLE001 - every failure is recorded (unexpected ones are also logged)
        code = _domain_error_code(exc)
        message = str(getattr(exc, "message", "")) if code else EXECUTION_ERROR_MESSAGE
        if code is None:
            _log_unexpected(change_id, exc)
    try:
        await session.rollback()
    except Exception:  # noqa: BLE001 - the connection is gone; the server ends the transaction
        with suppress(Exception):
            await session.invalidate()
    try:
        async with AsyncSession(session.bind, expire_on_commit=False) as fresh:
            if fresh.get_bind().dialect.name == "postgresql":  # the lost transaction may still hold the row for a while
                await fresh.execute(text("SET LOCAL lock_timeout = '5s'"))
            await _close_approved(
                fresh, change_id, actor=approver.actor, code=code or EXECUTION_ERROR, message=message, look_first=committing
            )
            closed = await get_change_request(fresh, change_id)
            if closed.status == EXECUTED and not await spec.applied(fresh, payload):
                raise RuntimeError("an executed change request has no effect in the database")
            return closed
    except Exception as exc:  # noqa: BLE001 - no conclusion without the database
        _log_unexpected(change_id, exc)
        raise ChangeRequestError(
            OUTCOME_UNKNOWN,
            "The result of this change request could not be recorded. It is checked again after 10 minutes; reload the list then.",
            503,
        ) from None


async def approve(
    session: AsyncSession,
    settings: Settings,
    change_id: str,
    approver: Principal | None,
    *,
    reason: str = "",
    state_store: Any = None,
) -> ChangeRequest:
    """D40: re-check, mark ``approved`` and run the stored action now; ends ``executed`` or ``failed``."""
    cr = await _load_pending(session, settings, change_id)
    approver = _check_decider(cr, approver, settings)
    await _check_not_own_key(session, cr, approver)
    now = _now()
    await _claim(session, cr, APPROVED, actor=approver.actor, reason=reason, now=now)
    _event(session, cr, "approved", actor=approver.actor, reason=f"Approved by {approver.actor}; executing now.")
    await session.commit()

    spec = SPECS[cr.action]
    if spec.atomic:
        return await _execute_atomic(session, settings, cr, approver, state_store)
    payload = _object(cr.payload)
    requester = _requester_of(cr.result)
    try:
        await spec.check(session, settings, payload)
        result = await spec.execute(session, settings, payload, ExecContext(actor=approver.actor, role=approver.role, state_store=state_store, change_id=cr.change_id))
    except Exception as exc:  # noqa: BLE001 - every failure is recorded (unexpected ones are also logged)
        code = _domain_error_code(exc)
        await session.rollback()
        cr = await get_change_request(session, change_id)
        cr.status = FAILED
        cr.error_code = (code or EXECUTION_ERROR)[:64]
        cr.executed_at = None
        # v1.6.6 D13: only a domain error has a text written for readers; anything else may quote stored values.
        message = str(getattr(exc, "message", "") or exc)[:500] if code else EXECUTION_ERROR_MESSAGE
        cr.result = {"requester": requester, "error": {"code": cr.error_code, "message": message}}
        _event(session, cr, "failed", actor=approver.actor, reason=f"Execution failed: {cr.error_code}.")
        await session.commit()
        if code is None:
            logger.exception("change request %s failed with an unexpected error", change_id)
        return cr

    summary = spec.summary(result)
    cr = await get_change_request(session, change_id)
    cr.status = EXECUTED
    cr.executed_at = _now()
    cr.result = {"requester": requester, "execution": summary}
    _event(session, cr, "executed", actor=approver.actor, reason=f"{ACTION_LABELS[cr.action]} executed.", extra={"execution": summary})
    await session.commit()
    return cr


async def reject(session: AsyncSession, settings: Settings, change_id: str, approver: Principal | None, *, reason: str = "") -> ChangeRequest:
    cr = await _load_pending(session, settings, change_id)
    approver = _check_decider(cr, approver, settings)
    await _check_not_own_key(session, cr, approver)
    await _claim(session, cr, REJECTED, actor=approver.actor, reason=reason, now=_now())
    _event(session, cr, "rejected", actor=approver.actor, reason=f"Rejected by {approver.actor}; nothing was executed.")
    await session.commit()
    return cr


def is_requester(cr: ChangeRequest, requester: Requester) -> bool:
    if requester.user_id and requester_user_id(cr):
        return requester.user_id == requester_user_id(cr)
    return requester.actor == cr.requested_by


async def cancel(session: AsyncSession, settings: Settings, change_id: str, requester: Requester, *, reason: str = "") -> ChangeRequest:
    """D40: only the requester can cancel a pending request (nothing is executed)."""
    cr = await _load_pending(session, settings, change_id)
    if not is_requester(cr, requester):
        raise ChangeRequestError("change_request_cancel_forbidden", "Only the requester can cancel a change request.", 403)
    await _claim(session, cr, CANCELLED, actor=requester.actor, reason=reason, now=_now())
    _event(session, cr, "cancelled", actor=requester.actor, reason="Cancelled by the requester; nothing was executed.")
    await session.commit()
    return cr


async def _expire(session: AsyncSession, cr: ChangeRequest) -> bool:
    """Claim a pending request as ``expired`` and record its event; ``False`` when another session got there first.

    Does not commit. The conditional UPDATE is what keeps concurrent sweepers to one event per request."""
    now = _now()
    claimed = await session.execute(
        update(ChangeRequest)
        .where(ChangeRequest.change_id == cr.change_id, ChangeRequest.status == PENDING)
        .values(status=EXPIRED, decided_by="", decided_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return False
    cr.status = EXPIRED
    cr.decided_at = now
    cr.decided_by = ""
    _event(session, cr, "expired", actor=SWEEPER, reason="Expired without a second approval; nothing was executed.")
    return True


async def _close_interrupted(session: AsyncSession, now: datetime) -> None:
    """D13: end the atomic requests that were approved but never finished (the process stopped, or the database did).

    A request that is being closed right now is locked and skipped. Each one has a session of its own: a row that cannot
    be concluded (damaged payload, failing lookup) stays ``approved``, is logged and does not keep the others open. The
    caller's connection goes back to the pool first: waiting for a second one while holding it could block everybody."""
    atomic = [action for action, spec in SPECS.items() if spec.atomic]
    stmt = select(ChangeRequest.change_id).where(
        ChangeRequest.action.in_(atomic), ChangeRequest.status == APPROVED, ChangeRequest.decided_at < now - INTERRUPTED_AFTER
    )
    change_ids = list((await session.scalars(stmt)).all())
    if change_ids:
        await session.commit()
    for change_id in change_ids:
        message = "The execution was interrupted and nothing was changed; submit a new request."
        try:
            async with AsyncSession(session.bind, expire_on_commit=False) as fresh:
                await _close_approved(
                    fresh, change_id, actor=SWEEPER, code=INTERRUPTED, message=message, look_first=True, skip_locked=True
                )
        except Exception as exc:  # noqa: BLE001 - nothing is concluded; the next sweep looks again
            _log_unexpected(change_id, exc)


async def expire_stale(session: AsyncSession, settings: Settings, *, now: datetime | None = None) -> int:
    """Mark pending requests past ``expires_at`` as ``expired`` (one event each) and return how many this call expired.

    Each expiry commits on its own, so a sweeper never holds one row lock while waiting for another. Never call this
    while holding ``_lock_target()``: the commit would release the lock. Also closes interrupted atomic requests (not
    counted in the return value)."""
    now = _aware(now) or _now()
    await _close_interrupted(session, now)
    rows = list((await session.scalars(select(ChangeRequest).where(ChangeRequest.status == PENDING))).all())
    expired = 0
    for row in [row for row in rows if _aware(row.expires_at) <= now]:
        if await _expire(session, row):
            await session.commit()
            expired += 1
    return expired


async def list_change_requests(
    session: AsyncSession, *, tenant_id: str | None = None, status: str | None = None, action: str | None = None, limit: int = 100
) -> list[ChangeRequest]:
    stmt = select(ChangeRequest).order_by(ChangeRequest.id.desc()).limit(max(1, min(int(limit), 500)))
    if tenant_id is not None:
        stmt = stmt.where(ChangeRequest.tenant_id == tenant_id)
    if status:
        stmt = stmt.where(ChangeRequest.status == status)
    if action:
        stmt = stmt.where(ChangeRequest.action == action)
    return list((await session.scalars(stmt)).all())


def to_dict(cr: ChangeRequest) -> dict[str, Any]:
    result = _object(cr.result)
    spec = SPECS.get(cr.action)
    return {
        "change_id": cr.change_id,
        "action": cr.action,
        "action_label": ACTION_LABELS.get(cr.action, cr.action),
        "required_permission": ACTION_PERMISSIONS.get(cr.action, ""),
        "target_ref": cr.target_ref,
        "tenant_id": cr.tenant_id,
        "payload": spec.public_payload(_object(cr.payload)) if spec is not None else {},
        "payload_digest": cr.payload_digest,
        "status": cr.status,
        "requested_by": cr.requested_by,
        "requested_reason": cr.requested_reason or "",
        "requested_at": iso_utc(cr.requested_at),
        "decided_by": cr.decided_by or "",
        "decision_reason": cr.decision_reason or "",
        "decided_at": iso_utc(cr.decided_at),
        "expires_at": iso_utc(cr.expires_at),
        "executed_at": iso_utc(cr.executed_at),
        "execution": _object(result.get("execution")),
        "error": _object(result.get("error")),
        "error_code": cr.error_code or "",
    }


def pending_response(outcome: Outcome) -> dict[str, Any]:
    """D39: the body the four API endpoints return with ``202`` when dual control applies."""
    assert outcome.change_request is not None
    return {"status": PENDING_SECOND_APPROVAL, "created": outcome.created, "change_request": to_dict(outcome.change_request)}


__all__ = [
    "ACTIONS",
    "ACTION_LABELS",
    "ACTION_PERMISSIONS",
    "ALWAYS_DUAL_CONTROL",
    "API_KEY_ISSUE_PLATFORM",
    "ChangeRequestError",
    "Outcome",
    "PENDING_SECOND_APPROVAL",
    "Requester",
    "STATUSES",
    "approve",
    "cancel",
    "configured_actions",
    "execute_or_request",
    "expire_stale",
    "get_change_request",
    "is_enabled",
    "made_with_own_key",
    "is_requester",
    "list_change_requests",
    "pending_response",
    "policy_digest",
    "reject",
    "to_dict",
]
