"""Pre-execution approvals (moved from ``app/api/routes.py`` in v1.6.6 D4a, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant
from app.api.deps import get_event_publisher, get_state_store
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.schemas.audit import ApprovalDecisionRequest, ExpireStaleApprovalsResponse, RunRecord
from app.services.audit_log import (
    ApprovalStateError,
    apply_approval_decision,
    expire_stale_approvals,
    get_run,
    get_run_tenant,
    list_approvals,
)
from app.services.auth import AuthContext, get_auth_context, require_role, require_tenant_scope
from app.services.control_plane import get_execution_plan_for_run
from app.services.events import EventPublisher
from app.services.finops import acquire_run_budget_lease
from app.services.run_state import RunStateStore
from app.workers.producer import make_event

router = APIRouter(prefix="/v1", tags=["agent"])


@router.get("/approvals", response_model=list[RunRecord])
async def get_approvals(
    status: str | None = None,
    reviewer: str | None = None,
    expired: bool | None = None,
    tenant_id: str | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    tenant_id = _query_tenant(tenant_id, auth_context)
    return await list_approvals(
        session,
        status=status,
        reviewer=reviewer,
        expired=expired,
        tenant_id=tenant_id,
    )


@router.post("/approvals/{run_id}/decision", response_model=RunRecord)
async def decide_approval(
    run_id: str,
    decision: ApprovalDecisionRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    require_role(auth_context, "operator", "admin")
    # v1.6.6 D5a: the tenant before the decision, because the decision commits.
    target_tenant = await get_run_tenant(session, run_id)
    if target_tenant is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    _query_tenant(target_tenant, auth_context)
    try:
        run = await apply_approval_decision(session, run_id, decision)
    except ApprovalStateError as exc:
        raise HTTPException(status_code=409, detail={"code": exc.code, "message": str(exc), "status": exc.status}) from exc
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    if decision.decision == "deny":
        await state_store.release_token_lease(
            run.tenant_id,
            run.run_id,
            status="released",
            reason=run.decision_reason,
        )
    elif decision.decision == "approve_once":
        await acquire_run_budget_lease(
            session,
            state_store,
            run=run,
            plan=await get_execution_plan_for_run(session, run.run_id),
        )
        await session.commit()
        await session.refresh(run)
    await state_store.set_run_state(run.run_id, run.status)
    if run.status == "queued":
        event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
        await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return run


@router.post("/approvals/expire-stale", response_model=ExpireStaleApprovalsResponse)
async def post_expire_stale_approvals(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "operator", "admin")
    # v1.6.6 D5a: a platform caller sweeps every tenant, everyone else only their own.
    tenant_id = require_tenant_scope(auth_context, None, platform_may_cross=True, code="tenant_mismatch")
    expired_run_ids = await expire_stale_approvals(session, tenant_id=tenant_id)
    for rid in expired_run_ids:
        exp_run = await get_run(session, rid)
        await state_store.release_token_lease(
            exp_run.tenant_id if exp_run else "default",
            rid,
            status="released",
            reason="Approval TTL expired without reviewer decision.",
        )
        await state_store.set_run_state(rid, "denied")
    return ExpireStaleApprovalsResponse(
        expired_count=len(expired_run_ids),
        run_ids=expired_run_ids,
    )
