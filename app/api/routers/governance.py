"""Governance events and summary (moved from ``app/api/routes.py`` in v1.6.5 D5, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant
from app.infra.postgres import get_session
from app.schemas.audit import GovernanceEventRecord, GovernanceSummaryResponse
from app.services.audit_log import governance_summary, list_governance_events
from app.services.auth import AuthContext, get_auth_context, require_role

router = APIRouter(prefix="/v1", tags=["agent"])


@router.get("/governance/events", response_model=list[GovernanceEventRecord])
async def get_governance_events(
    tenant_id: str | None = None,
    event_type: str | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")  # v1.6.1 D21 (Gap 16)
    tenant_id = _query_tenant(tenant_id, auth_context)
    return await list_governance_events(
        session,
        tenant_id=tenant_id,
        event_type=event_type,
    )


@router.get("/governance/summary", response_model=GovernanceSummaryResponse)
async def get_governance_summary(
    tenant_id: str | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")  # v1.6.4 D11: same roles as /governance/events
    tenant_id = _query_tenant(tenant_id, auth_context) or "default"
    summary = await governance_summary(session, tenant_id=tenant_id)
    return GovernanceSummaryResponse(
        tenant_id=summary.tenant_id,
        total_runs=summary.total_runs,
        awaiting_approval=summary.awaiting_approval,
        denied=summary.denied,
        quota_limited=summary.quota_limited,
        average_risk_score=summary.average_risk_score,
        recent_events=summary.recent_events,
    )
