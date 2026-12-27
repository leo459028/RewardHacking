"""Dashboard worker attempts and dead-letter queue (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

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
from app.services.operations import StalledRun, stalled_runs
from app.services.run_state import RunStateStore
from app.services.run_submission import require_submission, show_run_state
from app.services.run_transitions import (
    RUN_SUBMISSION_INCOMPLETE,
    RUN_SUBMISSION_UNVERIFIED,
    RunTransitionError,
    allowed_actions,
    review_holds,
    submission_states,
)
from app.ui.routers.runs import REFUSAL_REASONS, refusal_page, transition_actor
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    csrf_protect,
    needs,
)
from app.workers.producer import make_event

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])


# v1.6.7 D29: why a run is in the list of stalled runs.
STALLED_CAUSES = {
    "message_lost": "Queued, but no worker has taken it; its message may be lost. | 已排入佇列但沒有 worker 領取，訊息可能遺失。",
    "retry_overdue": "Its automatic retry is due and was not sent. | 自動重試已到期但未送出。",
    "retry_lost": "Its automatic retry was sent, but no worker has taken it. | 自動重試已送出，但沒有 worker 領取。",
    "retry_expired": "Its automatic retry is more than 24 hours late and is not executed any more. | "
    "自動重試已逾期超過 24 小時，不再自動執行。",
    "interrupted": "Its worker has not finished for more than 15 minutes and was probably interrupted. | "
    "worker 超過 15 分鐘沒有完成，可能已中斷。",
}
# What to do about a run without a verified budget decision (D40): resuming it is refused first.
STALLED_HELP = {
    RUN_SUBMISSION_INCOMPLETE: "This run has no budget decision. Open it and choose Resume: that makes the decision first; then "
    "act on its new status. | 此執行沒有預算判定。請開啟該執行並按 Resume，系統會先補做判定，再依新狀態操作。",
    RUN_SUBMISSION_UNVERIFIED: REFUSAL_REASONS[RUN_SUBMISSION_UNVERIFIED],
}


def _duration(value: timedelta) -> str:
    hours, minutes = divmod(int(value.total_seconds()) // 60, 60)
    if hours >= 24:
        return f"{hours // 24} d {hours % 24} h"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


async def _stalled_rows(session: AsyncSession, items: list[StalledRun]) -> list[dict[str, Any]]:
    """The listed runs with their cause, and why they cannot be resumed ("" = they can). The number of queries is fixed."""
    if not items:
        return []
    holds = await review_holds(session, [item.run_id for item in items])
    states = await submission_states(session, [item.run for item in items])
    undecided = {"decided": "", "undecided": RUN_SUBMISSION_INCOMPLETE, "unverified": RUN_SUBMISSION_UNVERIFIED}
    rows = []
    for item in items:
        refusal = allowed_actions(item.run, item.attempts, hold=holds[item.run_id])["resume"] or undecided[states[item.run_id]]
        rows.append({
            "run_id": item.run_id,
            "status": item.run.status,
            "since": item.since.strftime("%Y-%m-%d %H:%M:%S UTC"),
            "stalled_for": _duration(item.stalled_for),
            "cause": STALLED_CAUSES[item.cause],
            "refusal": refusal,
            "help": STALLED_HELP.get(refusal) or REFUSAL_REASONS.get(refusal, ""),
        })
    return rows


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
    stalled = await stalled_runs(session)
    return templates.TemplateResponse(
        request,
        "worker.html",
        {
            "stalled_count": stalled.count,
            "stalled": await _stalled_rows(session, stalled.runs),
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
