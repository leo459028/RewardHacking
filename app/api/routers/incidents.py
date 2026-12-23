"""Incidents (moved from ``app/api/routes.py`` in v1.6.5 D5, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant, raise_if_purged
from app.infra.postgres import get_session
from app.schemas.audit import IncidentRecord
from app.services.audit_log import get_run, incidents_for_run, list_incidents
from app.services.auth import AuthContext, get_auth_context, is_platform, require_role

router = APIRouter(prefix="/v1", tags=["agent"])


@router.get("/incidents", response_model=list[IncidentRecord])
async def get_incidents(
    severity: str | None = None,
    tenant_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")  # v1.6.4 D11: end_user keys get 403
    tenant_id = _query_tenant(tenant_id, auth_context)
    return await list_incidents(
        session,
        severity=severity,
        tenant_id=tenant_id,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/{run_id}/incidents", response_model=list[IncidentRecord])
async def get_run_incidents(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is not None:
        _query_tenant(run.tenant_id, auth_context)
    else:
        await raise_if_purged(session, run_id, auth_context)
        if not is_platform(auth_context):
            return []  # v1.6.6: without a run nothing tells which tenant the rows belong to
    return await incidents_for_run(session, run_id)
