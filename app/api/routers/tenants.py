"""Tenants and tenant API keys (moved from ``app/api/routes.py`` in v1.6.5 D5, router split rule).

Paths, response models and role checks are unchanged; ``tests/test_v164_*`` role contracts cover them.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _event_actor
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.schemas.audit import (
    ApiKeyCreateRequest,
    ApiKeyCreateResponse,
    ApiKeyRecord,
    TenantCreateRequest,
    TenantRecord,
    TenantUpdateRequest,
)
from app.services.audit_log import (
    create_tenant,
    create_tenant_api_key,
    get_tenant,
    get_tenant_api_key,
    list_tenant_api_keys,
    list_tenants,
    persist_governance_event,
    revoke_tenant_api_key,
    update_tenant,
)
from app.services.auth import (
    API_KEY_ROLES,
    AuthContext,
    auth_error,
    generate_api_key,
    get_auth_context,
    hash_api_key,
    is_platform,
    require_role,
)

router = APIRouter(prefix="/v1", tags=["agent"])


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
    require_role(auth_context, "admin")
    return await list_tenant_api_keys(session, tenant_id=tenant_id)


@router.post("/tenants/{tenant_id}/api-keys", response_model=ApiKeyCreateResponse)
async def post_tenant_api_key(
    tenant_id: str,
    payload: ApiKeyCreateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    if payload.role not in API_KEY_ROLES:  # v1.6.4 D10: one list for the API, the CLI and the Dashboard
        raise auth_error(422, "invalid_role", "Role must be a supported RBAC role.")
    tenant = await get_tenant(session, tenant_id)
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    plaintext_key = generate_api_key()
    api_key = await create_tenant_api_key(
        session,
        tenant_id=tenant.tenant_id,
        key_id=f"key_{uuid.uuid4().hex[:12]}",
        name=payload.name,
        key_prefix=plaintext_key[:8],
        key_hash=hash_api_key(plaintext_key),
        role=payload.role,
    )
    await persist_governance_event(
        session,
        tenant_id=tenant.tenant_id,
        user_id=_event_actor(auth_context),
        event_type="api_key.created",
        decision="created",
        reason=f"API key {api_key.key_id} created.",
        details={"key_id": api_key.key_id, "role": api_key.role, "actor_key_id": auth_context.key_id},
    )
    key_payload = ApiKeyRecord.model_validate(api_key).model_dump()
    return ApiKeyCreateResponse(**key_payload, plaintext_key=plaintext_key)


@router.post("/tenants/{tenant_id}/api-keys/{key_id}/revoke", response_model=ApiKeyRecord)
async def post_revoke_tenant_api_key(
    tenant_id: str,
    key_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    api_key = await get_tenant_api_key(session, tenant_id=tenant_id, key_id=key_id)
    if api_key is None:
        raise HTTPException(status_code=404, detail="API key not found.")
    api_key = await revoke_tenant_api_key(session, api_key)
    await persist_governance_event(
        session,
        tenant_id=tenant_id,
        user_id=_event_actor(auth_context),
        event_type="api_key.revoked",
        decision="revoked",
        reason=f"API key {key_id} revoked.",
        details={"actor_key_id": auth_context.key_id},
    )
    return api_key
