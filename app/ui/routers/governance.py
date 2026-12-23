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
"""

from __future__ import annotations

import re
from urllib.parse import urlencode
from typing import Any, Iterable, NoReturn

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.infra.postgres import get_session
from app.models.tenant import Tenant
from app.services import api_key_provenance
from app.services.access.permissions import PLATFORM_VIEW, has_permission, tenant_rule_problem
from app.services.access.principal import Principal
from app.services.api_key_admin import (
    KEY_LABEL_PREFIX,
    PLATFORM_LABEL,
    USER_LABEL_PREFIX,
    ApiKeyActor,
    ApiKeyAdminError,
    issue_api_key,
    load_actor_tenants,
    project_actor,
    revoke_api_key,
)
from app.services.api_key_provenance import KeyCreator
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
from app.services.auth import API_KEY_ROLES, DASHBOARD_API_KEY_ROLES, TENANT_DELEGABLE_ROLES, auth_error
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


async def _shown_actors(
    session: AsyncSession, reader: ApiKeyActor, labels: Iterable[str]
) -> tuple[dict[str, str], dict[str, str | None]]:
    """v1.6.6 D7: ``{actor: what the reader may see}`` (an actor outside a tenant reader's tenant is ``platform``) and
    the owners the projection used (``load_actor_tenants``; empty for a platform reader, who sees everything)."""
    wanted = set(labels)
    owners = {} if reader.is_platform else await load_actor_tenants(session, wanted)
    return {label: project_actor(reader, label, owners) for label in wanted}, owners


# The characters of key ids and usernames. A username may end in any of them, so only a trailing full stop is ambiguous.
_NAME = r"[A-Za-z0-9._@-]"
_LABEL_IN_TEXT = re.compile(rf"(?<!{_NAME})(?:key|user):{_NAME}+")


def _identities(values: Iterable[str | None]) -> set[str]:
    """The ``key:`` and ``user:`` values; anything else (end-user ids, free text) is not an actor to project."""
    return {value for value in values if value and value.startswith((KEY_LABEL_PREFIX, USER_LABEL_PREFIX))}


def _labels_in_text(text: str | None) -> set[str]:
    """Every label written in ``text``, with and without the full stops that may close the sentence."""
    found = _LABEL_IN_TEXT.findall(text or "")
    return {*found, *(label.rstrip(".") for label in found)}


def _foreign_key_ids(columns: Iterable[str], shown: dict[str, str], owners: dict[str, str | None]) -> set[str]:
    """Bare ids to hide in texts: only of keys that exist in another tenant and that a column names, never a text.

    Usernames are not in it: a tenant picks key names, so replacing a word would rewrite its own events ("admin") and
    tell which platform usernames exist."""
    return {
        label.removeprefix(KEY_LABEL_PREFIX)
        for label in columns
        if label.startswith(KEY_LABEL_PREFIX) and label in owners and shown[label] != label
    }


def _hide_identities(text: str, shown: dict[str, str], owners: dict[str, str | None], key_ids: set[str]) -> str:
    """``text`` with the hidden ones among its own labels, and the bare ``key_ids``, replaced by ``platform``."""

    def label_text(match: re.Match[str]) -> str:
        label = match.group()
        sentence = label.rstrip(".")
        # "user:anna." is either account; one that exists decides, and a hidden one is never shown.
        candidates = [name for name in (label, sentence) if name in owners] or [sentence]
        return label if all(shown[name] == name for name in candidates) else PLATFORM_LABEL + label[len(sentence):]

    text = _LABEL_IN_TEXT.sub(label_text, text or "")
    if key_ids:
        ids = "|".join(re.escape(key_id) for key_id in sorted(key_ids, key=len, reverse=True))
        text = re.sub(rf"(?<!{_NAME})(?:{ids})(?![A-Za-z0-9_@-]|\.[A-Za-z0-9])", PLATFORM_LABEL, text)
    return text


async def _key_provenance_context(
    session: AsyncSession, principal: Principal, creators: dict[str, KeyCreator], shown: dict[str, str]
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
            key_id: creator if shown[creator.actor] == creator.actor else hidden for key_id, creator in creators.items()
        },
        "env_created_keys": [key.key_id for key in env_keys],
        "unattributed_keys": [key.key_id for key, _ in unattributed],
        "env_key_label": api_key_provenance.ENV_LABEL,
        "runbook_section": api_key_provenance.RUNBOOK_SECTION,
        "runbook_url": api_key_provenance.RUNBOOK_URL,
    }


async def _visible_tenants(session: AsyncSession, principal: Principal) -> list[Tenant]:
    if principal.is_platform:
        return await list_tenants(session)
    own = await get_tenant(session, principal.tenant_id or "")  # list_tenants is limited; the own tenant may be behind it
    return [own] if own is not None else []


async def _governance_page(
    request: Request,
    session: AsyncSession,
    *,
    tenant_id: str | None,
    new_key: str = "",
    new_key_name: str = "",
    message: str = "",
    error: str = "",
) -> HTMLResponse:
    """v1.6.6 D7: the one Governance page, for the GET and for both POSTs that show a new key.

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
    # Policy editors and event users may also be free text or end-user ids: only identities among them are projected.
    identities = _identities([policy.updated_by for policy in evaluation_policies] + [event.user_id for event in events])
    columns = identities | {creator.actor for creator in creators.values()}
    in_reasons = {label for event in events for label in _labels_in_text(event.reason)}
    shown, owners = await _shown_actors(session, _key_actor(request), columns | in_reasons)
    foreign_key_ids = _foreign_key_ids(columns, shown, owners)
    return templates.TemplateResponse(
        request,
        "governance.html",
        {
            "evaluation_policies": evaluation_policies,
            "shown_identities": {label: shown[label] for label in identities},
            "selected_policy": policy_to_dict(selected_tenant, await get_evaluation_policy(session, selected_tenant)),
            "governance_message": message,
            "summary": await governance_summary(session, tenant_id=selected_tenant),
            "events": events,
            "event_reasons": {event.id: _hide_identities(event.reason, shown, owners, foreign_key_ids) for event in events},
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
            "governance_error": error,
            "active": "governance",
            **await _key_provenance_context(session, principal, creators, shown),
        },
    )


@router.get("/dashboard/governance", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="governance"))
async def dashboard_governance(
    request: Request,
    tenant_id: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    tenant_id = await _governance_tenant(request, session, tenant_id)
    error = request.query_params.get("error", "")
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


# v1.6.4 D10: the only error the Governance page echoes back from the query string.
GOVERNANCE_ERRORS = {"invalid_role"}


def _invalid_role(tenant_id: str) -> RedirectResponse:
    """An unknown role creates no key. Up to v1.6.3 it silently became operator (the form offered "approver")."""
    return RedirectResponse(f"/dashboard/governance?{urlencode({'tenant_id': tenant_id, 'error': 'invalid_role'})}", status_code=303)


def _refuse(exc: ApiKeyAdminError) -> NoReturn:
    raise auth_error(exc.status, exc.code, exc.message) from exc


async def _issue_and_render(request: Request, session: AsyncSession, *, tenant_id: str) -> HTMLResponse:
    """Issue the key the form describes for ``tenant_id`` (already checked) and show its plaintext once."""
    form = await request.form()
    name = str(form.get("name", "dashboard-key")).strip() or "dashboard-key"
    role = str(form.get("role", "operator")).strip() or "operator"
    principal = principal_of(request)
    # v1.6.4 D10: refuse an unknown role, never fall back to operator. The platform form has never issued super_admin;
    # a tenant administrator naming a role it may not give gets the service's own refusal.
    if role not in (DASHBOARD_API_KEY_ROLES if principal.is_platform else API_KEY_ROLES):
        return _invalid_role(tenant_id)
    if principal.is_platform and await get_tenant(session, tenant_id) is None:
        settings = get_settings()
        await create_tenant(
            session,
            tenant_id=tenant_id,
            display_name=tenant_id,
            request_limit_per_minute=settings.tenant_request_limit_per_minute,
            high_risk_limit_per_hour=settings.tenant_high_risk_limit_per_hour,
        )
    try:
        issued = await issue_api_key(session, actor=_key_actor(request), tenant_id=tenant_id, name=name, role=role)
    except ApiKeyAdminError as exc:
        _refuse(exc)
    response = await _governance_page(request, session, tenant_id=tenant_id, new_key=issued.plaintext, new_key_name=name)
    response.headers["Cache-Control"] = "no-store"
    return response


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
    try:
        await revoke_api_key(session, actor=_key_actor(request), key_id=api_key.key_id)
    except ApiKeyAdminError as exc:
        _refuse(exc)
    return RedirectResponse(f"/dashboard/governance?tenant_id={tenant_id}", status_code=303)
