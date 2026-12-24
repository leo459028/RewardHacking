"""Dashboard: Governance (tenants, API keys, governance events).

v1.6.3 P2: moved from ``app/ui/routes.py`` under the Router Split Rule (``AGENTS.md`` §2.1); paths, permissions,
forms and pages are unchanged. New in v1.6.3 (plan D8): the API key table shows who created each key
(``app.services.api_key_provenance``), and a notice above it counts active keys an environment API key created,
the same number as the ``env_created_api_keys`` operations check (D7), and a second notice counts active keys
whose creator is unknown (``unattributed_api_keys``, D20). Seeing the column follows the ``api_keys.view``
permission; issuing and revoking need ``api_keys.manage``.

v1.6.6 D7: a tenant-bound ``tenant_admin`` manages the keys of its own tenant here. The page after a GET and the pages
that show a new key come from one function (``_governance_page``), which filters everything by the reader's identity.
Who may issue or revoke which key is decided by ``app.services.api_key_admin``, the same code the API uses.

v1.6.6 D12, D13: a platform role is never issued here. The form stores a change request
(``change_requests.execute_or_request``, as the API does), the ``202`` page shows the key once, and the key works after
a second administrator approved the request. Platform readers see the open requests above the key table (D17).

v1.6.6 D17: the key table also shows the expiry, the issuer and the keys each key issued, and a key can be revoked together
with those (D14). A tenant reader sees ``platform`` instead of the platform's keys and accounts
(``app.services.actor_projection``, as in the events API) and only issued keys of its own tenant.
"""

from __future__ import annotations

import logging
from urllib.parse import urlencode
from typing import Any, NoReturn

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infra.postgres import get_session
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_provenance, change_requests
from app.services.access.permissions import PLATFORM_VIEW, has_permission, tenant_rule_problem
from app.services.access.principal import Principal
from app.services.actor_projection import ActorView, Found, load_owners, sees_every_actor
from app.services.api_key_admin import (
    CASCADE_MAX_DEPTH,
    CASCADE_MAX_KEYS,
    PLATFORM_LABEL,
    ApiKeyActor,
    ApiKeyAdminError,
    issue_api_key,
    revoke_api_key,
)
from app.services.api_key_provenance import KeyCreator, creator_from_issuer
from app.services.audit_log import (
    create_tenant,
    get_tenant,
    get_tenant_api_key,
    governance_summary,
    list_governance_events,
    list_runs,
    list_tenant_api_keys,
    list_tenants,
    persist_governance_event,
    update_tenant,
)
from app.services.auth import (
    API_KEY_EXPIRED,
    API_KEY_ROLES,
    DASHBOARD_API_KEY_ROLES,
    TENANT_DELEGABLE_ROLES,
    api_key_problem,
    auth_error,
    is_platform_role,
)
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    REASON_TENANT_SCOPE,
    actor_for,
    csrf_protect,
    deny,
    ensure_permission,
    needs,
    principal_of,
    scoped_tenant,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])


def _key_actor(request: Request) -> ApiKeyActor:
    return ApiKeyActor.from_principal(principal_of(request), actor_for(request, "dashboard-admin"))


async def _governance_tenant(
    request: Request, session: AsyncSession, requested: str | None, *, permission: str = "dashboard.view"
) -> str | None:
    """``scoped_tenant``, and nothing at all for an account whose role and tenant do not fit together: without this a
    ``tenant_admin`` row that lost its tenant outside the application would read the keys of every tenant."""
    principal = principal_of(request)
    if tenant_rule_problem(principal.role, principal.tenant_id) is not None:
        await deny(request, session, principal, permission, REASON_TENANT_SCOPE)
    return await scoped_tenant(request, session, requested, permission=permission)


async def _actor_view(session: AsyncSession, reader: ApiKeyActor, found: Found) -> ActorView:
    """v1.6.6 D7, D17: the page as ``reader`` may see it, with one owner lookup for the whole page."""
    return ActorView(reader, found, {} if sees_every_actor(reader) else await load_owners(session, found.labels))


async def _key_provenance_context(
    session: AsyncSession, principal: Principal, creators: dict[str, KeyCreator], view: ActorView
) -> dict[str, Any]:
    """D8: creators for the listed keys and the D7 notice (platform users: every tenant; tenant-bound: their own)."""
    if not has_permission(principal.role, "api_keys.view"):
        return {"api_key_creators": {}, "env_created_keys": [], "unattributed_keys": []}
    scope = None if principal.is_platform else principal.tenant_id
    hidden = KeyCreator(kind=PLATFORM_LABEL, label=PLATFORM_LABEL, actor=PLATFORM_LABEL)
    env_keys = await api_key_provenance.active_env_created_keys(session, tenant_id=scope)
    unattributed = await api_key_provenance.active_unattributed_keys(session, tenant_id=scope)
    return {
        "api_key_creators": {
            key_id: creator if view.identity(creator.actor) == creator.actor else hidden for key_id, creator in creators.items()
        },
        "env_created_keys": [key.key_id for key in env_keys],
        "unattributed_keys": [key.key_id for key, _ in unattributed],
        "env_key_label": api_key_provenance.ENV_LABEL,
        "runbook_section": api_key_provenance.RUNBOOK_SECTION,
        "runbook_url": api_key_provenance.RUNBOOK_URL,
    }


async def _key_columns(session: AsyncSession, principal: Principal, keys: list[TenantApiKey], view: ActorView) -> dict[str, Any]:
    """v1.6.6 D17: expiry, issuer and issued keys of the listed keys, by ``key_id``.

    ``issued_keys`` holds the keys a key issued itself; a tenant reader gets those of its own tenant only."""
    issued_keys: dict[str, list[TenantApiKey]] = {}
    if keys:
        issuers = select(TenantApiKey.key_id).where(TenantApiKey.tenant_id == keys[0].tenant_id)  # the page lists one tenant
        stmt = select(TenantApiKey).where(TenantApiKey.issued_by_key_id.in_(issuers)).order_by(TenantApiKey.id)
        if not principal.is_platform:
            stmt = stmt.where(TenantApiKey.tenant_id == principal.tenant_id)
        for issued in await session.scalars(stmt):
            issued_keys.setdefault(issued.issued_by_key_id, []).append(issued)
    issuer_labels = {key.key_id: _issuer_label(key) for key in keys}
    problems = {key.key_id: api_key_problem(key) for key in (*keys, *(item for items in issued_keys.values() for item in items))}
    return {
        "key_issuers": {
            key.key_id: key.issued_by_key_id if view.identity(issuer_labels[key.key_id]) == issuer_labels[key.key_id] else PLATFORM_LABEL
            for key in keys
        },
        "issued_keys": issued_keys,
        "issued_keys_shown": ISSUED_KEYS_SHOWN,
        "expired_key_ids": {key_id for key_id, problem in problems.items() if problem == API_KEY_EXPIRED},
        "unlimited_platform_key_ids": {
            key.key_id for key in keys if key.expires_at is None and is_platform_role(key.role) and problems[key.key_id] is None
        },
    }


def _issuer_label(key: TenantApiKey) -> str:
    """The recorded issuer as an actor (``project_actor``); blank for a key issued before v1.6.6."""
    return creator_from_issuer(key.issued_by_key_id, None).actor if key.issued_by_key_id else ""


async def _visible_tenants(session: AsyncSession, principal: Principal) -> list[Tenant]:
    if principal.is_platform:
        return await list_tenants(session)
    own = await get_tenant(session, principal.tenant_id or "")  # list_tenants is limited; the own tenant may be behind it
    return [own] if own is not None else []


def _sees_key_requests(principal: Principal) -> bool:
    """v1.6.6 D12, D17: a request for a platform key belongs to the platform, whatever tenant the key is for."""
    return principal.is_platform and has_permission(principal.role, "api_keys.view")


async def _pending_key_requests(session: AsyncSession) -> list[dict[str, Any]]:
    """The open platform key requests of every tenant, with the public payload fields only (``to_dict``)."""
    rows = await change_requests.list_change_requests(
        session, status=change_requests.PENDING, action=change_requests.API_KEY_ISSUE_PLATFORM, limit=500
    )
    return [change_requests.to_dict(row) for row in rows]


async def _governance_page(
    request: Request,
    session: AsyncSession,
    *,
    tenant_id: str | None,
    new_key: str = "",
    new_key_name: str = "",
    key_request: dict[str, Any] | None = None,
    message: str = "",
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    """v1.6.6 D7: the one Governance page, for the GET and for both POSTs that show a new key.

    With ``key_request`` (a change request as ``to_dict`` shows it) ``new_key`` is not active yet.

    ``tenant_id`` comes from ``_governance_tenant``: a tenant-bound reader's own tenant, never ``None`` for one."""
    from app.services.review_queue import get_evaluation_policy, policy_to_dict
    from app.ui.routers.reviews import list_evaluation_policies

    principal = principal_of(request)
    runs = await list_runs(session, tenant_id=tenant_id or None, limit=100)
    tenants = await _visible_tenants(session, principal)
    tenant_ids = [tenant.tenant_id for tenant in tenants]
    if not tenant_ids:
        tenant_ids = sorted({run.tenant_id for run in await list_runs(session, tenant_id=tenant_id or None, limit=200)})
    selected_tenant = tenant_id or (tenant_ids[0] if tenant_ids else "default")
    api_keys = await list_tenant_api_keys(session, tenant_id=selected_tenant) if has_permission(principal.role, "api_keys.view") else []
    evaluation_policies = [
        policy for policy in await list_evaluation_policies(session) if principal.is_platform or policy.tenant_id == principal.tenant_id
    ]
    events = await list_governance_events(session, tenant_id=tenant_id or None, limit=25)
    creators = await api_key_provenance.creators_for_keys(session, api_keys)
    found = Found(columns={creator.actor for creator in creators.values()} | {_issuer_label(key) for key in api_keys})
    for policy in evaluation_policies:
        found.add_document(policy.updated_by, "updated_by")
    for event in events:
        found.add_actor(event.user_id)
        found.add_text(event.reason)
    view = await _actor_view(session, _key_actor(request), found)
    return templates.TemplateResponse(
        request,
        "governance.html",
        {
            "evaluation_policies": evaluation_policies,
            "policy_editors": {policy.tenant_id: view.document(policy.updated_by, "updated_by") for policy in evaluation_policies},
            "selected_policy": policy_to_dict(selected_tenant, await get_evaluation_policy(session, selected_tenant)),
            "governance_message": message,
            "summary": await governance_summary(session, tenant_id=selected_tenant),
            "events": events,
            "event_users": {event.id: view.actor(event.user_id) for event in events},
            "event_reasons": {event.id: view.text(event.reason) for event in events},
            "runs": runs,
            "tenants": tenants,
            "api_keys": api_keys,
            "revocable_key_ids": {key.key_id for key in api_keys if principal.is_platform or key.role in TENANT_DELEGABLE_ROLES},
            "tenant_ids": tenant_ids,
            "tenant_id": tenant_id or "",
            "selected_tenant": selected_tenant,
            "newly_created_key": new_key,
            "newly_created_key_name": new_key_name,
            "api_key_roles": DASHBOARD_API_KEY_ROLES if principal.is_platform else TENANT_DELEGABLE_ROLES,
            "key_request": key_request,
            "shows_key_requests": _sees_key_requests(principal),
            "pending_key_requests": await _pending_key_requests(session) if _sees_key_requests(principal) else [],
            "sign_in_off": principal.synthetic,
            "key_name_max_length": KEY_NAME_MAX_LENGTH,
            "governance_error": error,
            "governance_error_text": GOVERNANCE_ERRORS.get(error, ""),
            "active": "governance",
            **await _key_columns(session, principal, api_keys, view),
            **await _key_provenance_context(session, principal, creators, view),
        },
        status_code=status_code,
    )


@router.get("/dashboard/governance", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="governance"))
async def dashboard_governance(
    request: Request,
    tenant_id: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    tenant_id = await _governance_tenant(request, session, tenant_id)
    error = request.query_params.get("error", "")
    if _sees_key_requests(principal_of(request)):  # only here: a POST that shows a new key does as little else as possible
        await change_requests.expire_stale(session, get_settings())
    return await _governance_page(
        request,
        session,
        tenant_id=tenant_id,
        message=request.query_params.get("message", ""),
        error=error if error in GOVERNANCE_ERRORS else "",
    )


@router.post("/dashboard/governance/tenants", response_class=HTMLResponse, dependencies=needs("tenants.manage", view=PLATFORM_VIEW))
async def dashboard_governance_tenant_upsert(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    tenant_id = str(form.get("tenant_id", "default")).strip() or "default"
    display_name = str(form.get("display_name", "")).strip() or tenant_id
    status = str(form.get("status", "active")).strip() or "active"
    try:
        req_limit = max(1, int(str(form.get("request_limit_per_minute", "60")).strip() or "60"))
    except ValueError:
        req_limit = 60
    try:
        hr_limit = max(1, int(str(form.get("high_risk_limit_per_hour", "10")).strip() or "10"))
    except ValueError:
        hr_limit = 10
    if status != "active":
        await ensure_permission(request, session, "tenants.disable")

    existing = await get_tenant(session, tenant_id)
    if existing is None:
        await create_tenant(
            session,
            tenant_id=tenant_id,
            display_name=display_name,
            request_limit_per_minute=req_limit,
            high_risk_limit_per_hour=hr_limit,
        )
        if status != "active":
            created_tenant = await get_tenant(session, tenant_id)
            await update_tenant(
                session,
                created_tenant,
                display_name=display_name,
                status=status,
                request_limit_per_minute=req_limit,
                high_risk_limit_per_hour=hr_limit,
            )
        await persist_governance_event(
            session,
            tenant_id=tenant_id,
            user_id=actor_for(request, "dashboard-admin"),
            event_type="tenant.created",
            decision="created",
            reason=f"Tenant {tenant_id} created from Governance Dashboard.",
            limit_value=req_limit,
            used=0,
            remaining=req_limit,
            details={"high_risk_limit_per_hour": hr_limit, "status": status},
        )
    else:
        await update_tenant(
            session,
            existing,
            display_name=display_name,
            status=status,
            request_limit_per_minute=req_limit,
            high_risk_limit_per_hour=hr_limit,
        )
        await persist_governance_event(
            session,
            tenant_id=tenant_id,
            user_id=actor_for(request, "dashboard-admin"),
            event_type="tenant.updated",
            decision="updated",
            reason=f"Tenant {tenant_id} updated from Governance Dashboard.",
            limit_value=req_limit,
            used=0,
            remaining=req_limit,
            details={"high_risk_limit_per_hour": hr_limit, "status": status},
        )
    return RedirectResponse(f"/dashboard/governance?tenant_id={tenant_id}", status_code=303)


ISSUED_KEYS_SHOWN = 50  # per key; the count is always complete
KEY_NAME_MAX_LENGTH: int = TenantApiKey.__table__.c.name.type.length  # the API has the same limit

# v1.6.4 D10: the only errors the Governance page takes from the query string, with the text it shows for them.
GOVERNANCE_ERRORS = {
    "invalid_role": "choose one of the listed roles; no key was created. | 角色無效，未建立金鑰。",
    "key_name_too_long": (
        f"a key name has at most {KEY_NAME_MAX_LENGTH} characters; no key was created. "
        f"| 金鑰名稱最多 {KEY_NAME_MAX_LENGTH} 個字元，未建立金鑰。"
    ),
    "invalid_name": "the key name holds a character that cannot be stored; no key was created. | 金鑰名稱含有無法儲存的字元，未建立金鑰。",
    "tenant_not_found": (
        "a platform key needs a tenant that exists; create the tenant first. Nothing was requested. "
        "| 平台金鑰的租戶必須已存在，請先建立租戶；未送出申請。"
    ),
    "tenant_inactive": "the tenant is not active; nothing was requested. | 租戶未啟用，未送出申請。",
    "too_many_pending_key_requests": (
        f"you already have {change_requests.MAX_PENDING_KEY_REQUESTS} open platform key requests; cancel one or wait for a "
        f"decision. | 你已有 {change_requests.MAX_PENDING_KEY_REQUESTS} 筆待核准的平台金鑰申請，請先取消一筆或等待核准。"
    ),
    # v1.6.6 D14: a cascade is all or nothing.
    "cascade_too_large": (
        f"there are more than {CASCADE_MAX_KEYS} keys or {CASCADE_MAX_DEPTH} levels of keys below this key; nothing was "
        f"revoked. Revoke keys further down first. | 這把金鑰之下超過 {CASCADE_MAX_KEYS} 把或 {CASCADE_MAX_DEPTH} 層金鑰，"
        "未撤銷任何金鑰，請先撤銷較下層的金鑰。"
    ),
    "cascade_scope_conflict": (
        "a key below this key is managed by the platform; nothing was revoked. Revoke this key alone, or ask a platform "
        "administrator. | 這把金鑰之下有由平台管理的金鑰，未撤銷任何金鑰；請只撤銷這一把，或洽平台管理者。"
    ),
}


def _back_with_error(tenant_id: str, code: str) -> RedirectResponse:
    """Nothing was stored; the page explains ``code`` (``GOVERNANCE_ERRORS``)."""
    return RedirectResponse(f"/dashboard/governance?{urlencode({'tenant_id': tenant_id, 'error': code})}", status_code=303)


def _refuse(exc: ApiKeyAdminError) -> NoReturn:
    raise auth_error(exc.status, exc.code, exc.message) from exc


async def _show_new_key(
    request: Request, session: AsyncSession, *, tenant_id: str, plaintext: str, name: str, key_request: dict[str, Any] | None = None
) -> Response:
    """The one page with the plaintext. The key or its request is committed: whatever fails now must not hide it.

    The page for that case asks the database nothing. No rollback: it would expire the account and session it renders."""
    status_code = 202 if key_request else 200
    try:
        response = await _governance_page(
            request,
            session,
            tenant_id=tenant_id,
            new_key=plaintext,
            new_key_name=name,
            key_request=key_request,
            status_code=status_code,
        )
    except Exception:  # noqa: BLE001 - the page is not worth a key that nobody holds
        logger.exception("Governance page failed after a key was stored; showing the key alone")
        context = {
            "active": "governance",
            "selected_tenant": tenant_id,
            "newly_created_key": plaintext,
            "newly_created_key_name": name,
            "key_request": key_request,
        }
        response = templates.TemplateResponse(request, "governance_new_key.html", context, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    return response


async def _request_platform_key(request: Request, session: AsyncSession, *, tenant_id: str, name: str, role: str) -> Response:
    """v1.6.6 D12, D13: store a change request and show the key once; it does not work before the approval.

    The tenant has to exist: a request that is refused or never approved must not leave one behind."""
    actor = _key_actor(request)
    params = {"actor": actor, "tenant_id": tenant_id, "name": name, "role": role, "expires_in_days": None}
    requester = change_requests.Requester.from_principal(principal_of(request), actor.label)
    try:
        outcome = await change_requests.execute_or_request(
            session, get_settings(), change_requests.API_KEY_ISSUE_PLATFORM, params, requester
        )
    except (ApiKeyAdminError, change_requests.ChangeRequestError) as exc:
        if exc.code in GOVERNANCE_ERRORS:
            return _back_with_error(tenant_id, exc.code)
        if isinstance(exc, ApiKeyAdminError):
            _refuse(exc)
        raise
    assert outcome.change_request is not None
    key_request = change_requests.to_dict(outcome.change_request)
    return await _show_new_key(request, session, tenant_id=tenant_id, plaintext=outcome.one_time_secret, name=name, key_request=key_request)


async def _add_missing_tenant(session: AsyncSession, tenant_id: str) -> None:
    """Add the tenant of a new key without committing: ``issue_api_key`` commits both, or neither is stored."""
    if await get_tenant(session, tenant_id) is not None:
        return
    settings = get_settings()
    session.add(
        Tenant(
            tenant_id=tenant_id,
            display_name=tenant_id,
            status="active",
            request_limit_per_minute=settings.tenant_request_limit_per_minute,
            high_risk_limit_per_hour=settings.tenant_high_risk_limit_per_hour,
        )
    )
    await session.flush()


async def _issue_and_render(request: Request, session: AsyncSession, *, tenant_id: str) -> Response:
    """Issue the key the form describes for ``tenant_id`` (already checked) and show its plaintext once. A platform role
    is only requested."""
    form = await request.form()
    name = str(form.get("name", "dashboard-key")).strip() or "dashboard-key"
    role = str(form.get("role", "operator")).strip() or "operator"
    principal = principal_of(request)
    # v1.6.4 D10: refuse an unknown role, never fall back to operator. The platform form has never issued super_admin;
    # a tenant administrator naming a role it may not give gets the service's own refusal.
    if role not in (DASHBOARD_API_KEY_ROLES if principal.is_platform else API_KEY_ROLES):
        return _back_with_error(tenant_id, "invalid_role")
    if len(name) > KEY_NAME_MAX_LENGTH:
        return _back_with_error(tenant_id, "key_name_too_long")
    if is_platform_role(role):  # whoever asks: the request refuses everyone but a platform administrator
        return await _request_platform_key(request, session, tenant_id=tenant_id, name=name, role=role)
    try:
        if principal.is_platform:
            await _add_missing_tenant(session, tenant_id)
        issued = await issue_api_key(session, actor=_key_actor(request), tenant_id=tenant_id, name=name, role=role)
    except ApiKeyAdminError as exc:
        await session.rollback()
        _refuse(exc)
    return await _show_new_key(request, session, tenant_id=tenant_id, plaintext=issued.plaintext, name=name)


@router.post("/dashboard/governance/api-keys", response_class=HTMLResponse, dependencies=needs("api_keys.manage", view="governance"))
async def dashboard_governance_api_key_create_form(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    tenant_id = await _governance_tenant(request, session, str(form.get("tenant_id", "")), permission="api_keys.manage")
    return await _issue_and_render(request, session, tenant_id=tenant_id or "default")


@router.post("/dashboard/governance/tenants/{tenant_id}/api-keys", response_class=HTMLResponse, dependencies=needs("api_keys.manage", view="governance"))
async def dashboard_governance_api_key_create(
    tenant_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    form_tenant = str(form.get("tenant_id", "")).strip()
    for named in (tenant_id, form_tenant):
        await _governance_tenant(request, session, named, permission="api_keys.manage")
    if form_tenant and form_tenant != tenant_id:  # v1.6.6 D7: up to v1.6.5 the form silently won
        raise auth_error(422, "tenant_path_mismatch", "The form names a different tenant than the path; no key was created.")
    return await _issue_and_render(request, session, tenant_id=tenant_id)


@router.post("/dashboard/governance/tenants/{tenant_id}/api-keys/{key_id}/revoke", response_class=HTMLResponse, dependencies=needs("api_keys.manage", view="governance"))
async def dashboard_governance_api_key_revoke(
    request: Request,
    tenant_id: str,
    key_id: str,
    session: AsyncSession = Depends(get_session),
):
    await _governance_tenant(request, session, tenant_id, permission="api_keys.manage")
    api_key = await get_tenant_api_key(session, tenant_id=tenant_id, key_id=key_id)
    if api_key is None:
        raise auth_error(404, "api_key_not_found", "API key not found.")
    cascade = (await request.form()).get("cascade") == "true"
    try:
        await revoke_api_key(session, actor=_key_actor(request), key_id=api_key.key_id, cascade=cascade)
    except ApiKeyAdminError as exc:
        if exc.code in GOVERNANCE_ERRORS:
            return _back_with_error(tenant_id, exc.code)
        _refuse(exc)
    return RedirectResponse(f"/dashboard/governance?tenant_id={tenant_id}", status_code=303)
