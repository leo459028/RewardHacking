"""Dashboard pre-execution approvals (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_event_publisher,
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.schemas.audit import ApprovalDecisionRequest
from app.services.events import EventPublisher
from app.services.audit_log import (
    ApprovalStateError,
    apply_approval_decision,
    expire_stale_approvals,
    get_run,
    list_approvals,
)
from app.services.control_plane import get_execution_plan_for_run
from app.services.finops import acquire_run_budget_lease
from app.services.run_state import RunStateStore
from app.services.access.permissions import PLATFORM_VIEW
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    actor_for,
    csrf_protect,
    ensure_tenant_access,
    needs,
    scoped_tenant,
)
from app.workers.producer import make_event

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])


@router.get("/dashboard/approvals", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="approvals"))
async def dashboard_approvals(request: Request, session: AsyncSession = Depends(get_session)):
    approvals = await list_approvals(session, tenant_id=await scoped_tenant(request, session, None))
    return templates.TemplateResponse(
        request,
        "approvals.html",
        {
            "approvals": approvals,
            "active": "approvals",
        },
    )


@router.post("/dashboard/approvals/expire-stale", response_class=HTMLResponse, dependencies=needs("approvals.expire", view=PLATFORM_VIEW))
async def dashboard_expire_stale_approvals(
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    expired_run_ids = await expire_stale_approvals(session)
    for rid in expired_run_ids:
        exp_run = await get_run(session, rid)
        await state_store.release_token_lease(
            exp_run.tenant_id if exp_run else "default",
            rid,
            status="released",
            reason="Approval TTL expired without reviewer decision.",
        )
        await state_store.set_run_state(rid, "denied")
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard/approvals">'
        '<a href="/dashboard/approvals">Back to approvals</a>'
    )


@router.post("/dashboard/approvals/{run_id}/decision", response_class=HTMLResponse, dependencies=needs("approvals.decide"))
async def dashboard_approval_decision(
    request: Request,
    run_id: str,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    form = await request.form()
    target = await get_run(session, run_id)
    if target is not None:
        await ensure_tenant_access(request, session, target.tenant_id, permission="approvals.decide")
    decision = ApprovalDecisionRequest(
        decision=str(form.get("decision", "")),
        reviewer=actor_for(request, str(form.get("reviewer", "dashboard-operator"))),
        reason=str(form.get("reason", "Dashboard decision")),
    )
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
    await state_store.set_run_state(run.run_id, run.status)
    if run.status == "queued":
        event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
        await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard/approvals">'
        '<a href="/dashboard/approvals">Back to approvals</a>'
    )
