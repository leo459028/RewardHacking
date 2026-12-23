"""Metrics and the dashboard summary (moved from ``app/api/routes.py`` in v1.6.6 D4a, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from prometheus_client import generate_latest
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

from app.infra.postgres import get_session
from app.schemas.audit import DashboardSummaryResponse
from app.services.audit_log import dashboard_summary
from app.services.auth import AuthContext, get_auth_context, require_role, require_tenant_scope
from app.services.verification.metrics import refresh as refresh_sandbox_metrics

router = APIRouter(prefix="/v1", tags=["agent"])


@router.get("/metrics")
async def metrics(
    request: Request, auth_context: AuthContext = Depends(get_auth_context), session: AsyncSession = Depends(get_session)
):
    # v1.6.6 D5a: the series cover the whole installation, so only platform roles and the auditor read them.
    require_role(auth_context, "admin", "auditor")
    await refresh_sandbox_metrics(session)  # v1.6.2: sandbox-runner has no metrics endpoint of its own
    # v1.6.0 D8: OpenMetrics (with trace exemplars) on request; the default text format is unchanged.
    if "application/openmetrics-text" in request.headers.get("accept", ""):
        from prometheus_client import REGISTRY
        from prometheus_client.openmetrics.exposition import CONTENT_TYPE_LATEST, generate_latest as generate_openmetrics

        return Response(generate_openmetrics(REGISTRY), media_type=CONTENT_TYPE_LATEST)
    return Response(generate_latest(), media_type="text/plain; version=0.0.4")


@router.get("/dashboard/summary", response_model=DashboardSummaryResponse)
async def get_dashboard_summary(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    # v1.6.6 D5a: every tenant for a platform caller, the caller's own tenant for everyone else.
    tenant_id = require_tenant_scope(auth_context, None, platform_may_cross=True, code="tenant_mismatch")
    summary = await dashboard_summary(session, tenant_id=tenant_id)
    return DashboardSummaryResponse(
        total_runs=summary.total_runs,
        completed=summary.completed,
        escalated=summary.escalated,
        denied=summary.denied,
        queued=summary.queued,
        running=summary.running,
        awaiting_approval=summary.awaiting_approval,
        failed=summary.failed,
        average_risk_score=summary.average_risk_score,
        recent_incidents=summary.recent_incidents,
    )
