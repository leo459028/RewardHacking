"""Governance events and summary (moved from ``app/api/routes.py`` in v1.6.5 D5, router split rule).

v1.6.6 D17: a tenant reader sees ``platform`` instead of the keys and accounts of the platform, in the fields and in the
texts of every event (``app.services.actor_projection``). Stored events never change.
"""

from __future__ import annotations

from typing import Any, Sequence

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant
from app.infra.postgres import get_session
from app.models.governance_event import GovernanceEvent
from app.schemas.audit import GovernanceEventRecord, GovernanceSummaryResponse
from app.services.actor_projection import project_documents
from app.services.api_key_admin import ApiKeyActor
from app.services.audit_log import governance_summary, list_governance_events
from app.services.auth import AuthContext, get_auth_context, is_platform, require_role

router = APIRouter(prefix="/v1", tags=["agent"])


async def _event_records(
    session: AsyncSession, auth_context: AuthContext, events: Sequence[GovernanceEvent]
) -> Sequence[GovernanceEvent] | list[dict[str, Any]]:
    if is_platform(auth_context):
        return events
    records = [GovernanceEventRecord.model_validate(event).model_dump() for event in events]
    return await project_documents(session, ApiKeyActor.from_auth(auth_context), records)


@router.get("/governance/events", response_model=list[GovernanceEventRecord])
async def get_governance_events(
    tenant_id: str | None = None,
    event_type: str | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")  # v1.6.1 D21 (Gap 16)
    tenant_id = _query_tenant(tenant_id, auth_context)
    events = await list_governance_events(
        session,
        tenant_id=tenant_id,
        event_type=event_type,
    )
    return await _event_records(session, auth_context, events)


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
        recent_events=await _event_records(session, auth_context, summary.recent_events),
    )
