"""Tenants and tenant API keys (moved from ``app/api/routes.py`` in v1.6.5 D5, router split rule).

Paths and response models are unchanged. v1.6.6 D6: the three key endpoints also admit ``tenant_admin`` for its own
tenant; ``app/services/api_key_admin.py`` decides which roles it may issue and revoke. v1.6.6 D12: a platform role is
never issued here at once, but answered with ``202`` and a change request that a second person approves.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _event_actor
from app.api.routers.change_requests import api_requester
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.models.tenant import TenantApiKey
from app.schemas.audit import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyPendingResponse,
    ApiKeyRecord,
    TenantCreateRequest,
    TenantRecord,
    TenantUpdateRequest,
)
from app.services import change_requests
from app.services.api_key_admin import (
    ApiKeyActor,
    ApiKeyAdminError,
    issue_api_key,
    issuer_of,
    project_issuers,
    revoke_api_key,
)
from app.services.audit_log import (
    create_tenant,
    get_tenant,
    get_tenant_api_key,
    list_tenant_api_keys,
    list_tenants,
    persist_governance_event,
    update_tenant,
)
from app.services.auth import (
    AuthContext,
    auth_error,
    get_auth_context,
    is_platform,
    is_platform_role,
    require_role,
    require_tenant_scope,
)

router = APIRouter(prefix="/v1", tags=["agent"])

NO_STORE = {"Cache-Control": "no-store"}  # v1.6.6 D13: an answer that holds a new key is never cached


class ApiKeyRevokeRequest(BaseModel):
    """Optional body of the revoke endpoint (v1.6.6 D14). Strict: a misspelt request must not revoke only one key."""

    cascade: StrictBool = False  # also revoke every key that this key issued, directly or through other keys

    model_config = ConfigDict(extra="forbid")


def _key_admin_error(exc: ApiKeyAdminError) -> HTTPException:
    if exc.status == 404:  # plain text, as before v1.6.6
        return HTTPException(status_code=404, detail=exc.message)
    return auth_error(exc.status, exc.code, exc.message)


async def _key_records(
    session: AsyncSession, auth_context: AuthContext, keys: list[TenantApiKey]
) -> list[ApiKeyRecord]:
    """The keys as the caller may see them (v1.6.6 D7, D11). The projection is on copies: the rows are in the session."""
    records = [ApiKeyRecord.model_validate(key) for key in keys]
    shown = await project_issuers(session, ApiKeyActor.from_auth(auth_context), (r.issued_by_key_id for r in records))
    return [record.model_copy(update={"issued_by_key_id": shown[record.issued_by_key_id]}) for record in records]


@router.get("/tenants", response_model=list[TenantRecord])
async def get_tenants(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    if not is_platform(auth_context):  # v1.6.6 D2: super_admin sees every tenant, like admin
        tenant = await get_tenant(session, auth_context.tenant_id or "default")
        return [tenant] if tenant is not None else []
    return await list_tenants(session)


@router.post("/tenants", response_model=TenantRecord)
async def post_tenant(
    payload: TenantCreateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    settings = get_settings()
    tenant = await create_tenant(
        session,
        tenant_id=payload.tenant_id,
        display_name=payload.display_name,
        request_limit_per_minute=(
            payload.request_limit_per_minute
            if payload.request_limit_per_minute is not None
            else settings.tenant_request_limit_per_minute
        ),
        high_risk_limit_per_hour=(
            payload.high_risk_limit_per_hour
            if payload.high_risk_limit_per_hour is not None
            else settings.tenant_high_risk_limit_per_hour
        ),
    )
    await persist_governance_event(
        session,
        tenant_id=tenant.tenant_id,
        user_id=_event_actor(auth_context),
        event_type="tenant.created",
        decision="created",
        reason=f"Tenant {tenant.tenant_id} created.",
        limit_value=tenant.request_limit_per_minute,
        details={"display_name": tenant.display_name, "actor_key_id": auth_context.key_id},
    )
    return tenant


@router.patch("/tenants/{tenant_id}", response_model=TenantRecord)
async def patch_tenant(
    tenant_id: str,
    payload: TenantUpdateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    tenant = await get_tenant(session, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    tenant = await update_tenant(
        session,
        tenant,
        display_name=payload.display_name,
        status=payload.status,
        request_limit_per_minute=payload.request_limit_per_minute,
        high_risk_limit_per_hour=payload.high_risk_limit_per_hour,
    )
    await persist_governance_event(
        session,
        tenant_id=tenant.tenant_id,
        user_id=_event_actor(auth_context),
        event_type="tenant.updated",
        decision="updated",
        reason=f"Tenant {tenant.tenant_id} updated.",
        limit_value=tenant.request_limit_per_minute,
        details={"status": tenant.status, "actor_key_id": auth_context.key_id},
    )
    return tenant


@router.get("/tenants/{tenant_id}/api-keys", response_model=list[ApiKeyRecord])
async def get_tenant_api_keys(
    tenant_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "tenant_admin", "admin")
    require_tenant_scope(auth_context, tenant_id, platform_may_cross=True, code="cross_tenant_denied")
    return await _key_records(session, auth_context, await list_tenant_api_keys(session, tenant_id=tenant_id))


async def _request_platform_key(
    session: AsyncSession, auth_context: AuthContext, tenant_id: str, payload: ApiKeyCreateRequest
) -> JSONResponse:
    """v1.6.6 D12 / D13: store the request and answer ``202`` with the key, which does not work before the approval."""
    outcome = await change_requests.execute_or_request(
        session,
        get_settings(),
        change_requests.API_KEY_ISSUE_PLATFORM,
        {**payload.model_dump(), "actor": ApiKeyActor.from_auth(auth_context), "tenant_id": tenant_id},
        api_requester(auth_context),
    )
    view = change_requests.pending_response(outcome)
    key = {**view["change_request"]["payload"], "plaintext_key": outcome.one_time_secret, "active": False}
    body = ApiKeyPendingResponse.model_validate({**view, "api_key": key})
    return JSONResponse(status_code=202, content=body.model_dump(mode="json"), headers=NO_STORE)


@router.post(
    "/tenants/{tenant_id}/api-keys",
    response_model=ApiKeyCreateResponse,
    responses={202: {"model": ApiKeyPendingResponse, "description": "Platform role: a second person must approve it."}},
)
async def post_tenant_api_key(
    tenant_id: str,
    payload: ApiKeyCreateRequest,
    response: Response,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "tenant_admin", "admin")
    require_tenant_scope(auth_context, tenant_id, platform_may_cross=True, code="cross_tenant_denied")
    actor = ApiKeyActor.from_auth(auth_context)
    issuer = issuer_of(actor)
    shown = await project_issuers(session, actor, [issuer])  # first: once the key is committed no query may fail
    try:
        if is_platform_role(payload.role):
            return await _request_platform_key(session, auth_context, tenant_id, payload)
        issued = await issue_api_key(
            session,
            actor=actor,
            tenant_id=tenant_id,
            name=payload.name,
            role=payload.role,
            expires_in_days=payload.expires_in_days,
        )
    except ApiKeyAdminError as exc:
        raise _key_admin_error(exc) from exc
    response.headers.update(NO_STORE)
    record = ApiKeyRecord.model_validate(issued.record).model_copy(update={"issued_by_key_id": shown[issuer]})
    return ApiKeyCreateResponse(**record.model_dump(), plaintext_key=issued.plaintext)


@router.post("/tenants/{tenant_id}/api-keys/{key_id}/revoke", response_model=ApiKeyRecord)
async def post_revoke_tenant_api_key(
    tenant_id: str,
    key_id: str,
    payload: ApiKeyRevokeRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "tenant_admin", "admin")
    require_tenant_scope(auth_context, tenant_id, platform_may_cross=True, code="cross_tenant_denied")
    api_key = await get_tenant_api_key(session, tenant_id=tenant_id, key_id=key_id)
    if api_key is None:
        raise HTTPException(status_code=404, detail="API key not found.")
    try:  # the path may hold the row ID; the service knows key_id only
        await revoke_api_key(
            session,
            actor=ApiKeyActor.from_auth(auth_context),
            key_id=api_key.key_id,
            cascade=payload is not None and payload.cascade,
        )
    except ApiKeyAdminError as exc:
        raise _key_admin_error(exc) from exc
    [record] = await _key_records(session, auth_context, [api_key])  # the same row object, refreshed by the service
    return record
