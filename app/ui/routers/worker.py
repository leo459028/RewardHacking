"""Dashboard worker attempts and dead-letter queue (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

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
from app.services.events import EventPublisher
from app.services.audit_log import (
    list_worker_attempts,
    requeue_dlq_run,
    resolve_dlq_run,
)
from app.services.control_plane import get_execution_plan_for_run
from app.services.finops import acquire_run_budget_lease
from app.services.run_state import RunStateStore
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
    return templates.TemplateResponse(
        request,
        "worker.html",
        {
            "attempts": attempts,
            "dlq": dlq,
            "active": "worker",
        },
    )


@router.post("/dashboard/worker/dlq/{run_id}/requeue", response_class=HTMLResponse, dependencies=needs("worker.manage", view="worker"))
async def dashboard_worker_dlq_requeue(
    run_id: str,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    run = await requeue_dlq_run(session, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    await acquire_run_budget_lease(
        session,
        state_store,
        run=run,
        plan=await get_execution_plan_for_run(session, run.run_id),
    )
    await session.commit()
    await state_store.set_run_state(run.run_id, run.status)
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
):
    form = await request.form()
    reason = str(form.get("reason", "Resolved from dashboard"))
    await resolve_dlq_run(session, run_id, reason=reason)
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard/worker">'
        '<a href="/dashboard/worker">Back to worker</a>'
    )
