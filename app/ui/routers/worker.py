"""Dashboard worker attempts and dead-letter queue (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_event_publisher,
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.models.agent_run import AgentRun
from app.services.events import EventPublisher
from app.services.audit_log import (
    list_worker_attempts,
    requeue_dlq_run,
    resolve_dlq_run,
)
from app.services.finops.leases import apply_lease_effects
from app.services.run_state import RunStateStore
from app.services.run_submission import require_submission, show_run_state
from app.services.run_transitions import RunTransitionError, allowed_actions, review_holds
from app.ui.routers.runs import REFUSAL_REASONS, refusal_page, transition_actor
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    csrf_protect,
    needs,
)
from app.workers.producer import make_event

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])


@router.get("/dashboard/worker", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="worker"))
async def dashboard_worker(request: Request, session: AsyncSession = Depends(get_session)):
    attempts = await list_worker_attempts(session)
    dlq = await list_worker_attempts(session, status="dlq")
    entries: dict[str, list] = {}
    for item in dlq:
        entries.setdefault(item.run_id, []).append(item)
    columns = select(AgentRun.run_id, AgentRun.status, AgentRun.updated_at)  # what the rules read, without the stored JSON
    runs = {row.run_id: row for row in await session.execute(columns.where(AgentRun.run_id.in_(list(entries))))}
    holds = await review_holds(session, runs)
    dlq_actions = {  # of a missing run only the leftover entry can still be closed
        run_id: allowed_actions(runs[run_id], items, hold=holds[run_id]) if run_id in runs else {"requeue": "run_missing", "resolve": ""}
        for run_id, items in entries.items()
    }
    return templates.TemplateResponse(
        request,
        "worker.html",
        {
            "attempts": attempts,
            "dlq": dlq,
            "dlq_actions": dlq_actions,
            "refusal_reasons": REFUSAL_REASONS,
            "active": "worker",
        },
    )


@router.post("/dashboard/worker/dlq/{run_id}/requeue", response_class=HTMLResponse, dependencies=needs("worker.manage", view="worker"))
async def dashboard_worker_dlq_requeue(
    request: Request,
    run_id: str,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    form = await request.form()
    actor = transition_actor(request, str(form.get("created_by", "")))
    try:
        await require_submission(session, state_store, run_id, "requeue", actor=actor)
        run = await requeue_dlq_run(session, run_id, actor)
    except RunTransitionError as exc:
        return refusal_page(exc.code, exc.status, "/dashboard/worker")
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run.run_id, run.status)
    event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
    await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard/worker">'
        '<a href="/dashboard/worker">Back to worker</a>'
    )


@router.post("/dashboard/worker/dlq/{run_id}/resolve", response_class=HTMLResponse, dependencies=needs("worker.manage", view="worker"))
async def dashboard_worker_dlq_resolve(
    request: Request,
    run_id: str,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    reason = str(form.get("reason", "Resolved from dashboard"))
    actor = transition_actor(request, str(form.get("created_by", "")))
    try:
        await resolve_dlq_run(session, run_id, reason=reason, actor=actor)
    except RunTransitionError as exc:
        return refusal_page(exc.code, exc.status, "/dashboard/worker")
    await apply_lease_effects(session, state_store)
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard/worker">'
        '<a href="/dashboard/worker">Back to worker</a>'
    )
