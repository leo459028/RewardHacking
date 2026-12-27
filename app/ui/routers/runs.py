"""Dashboard run list, run detail and resume (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from markupsafe import escape
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_event_publisher,
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.services.events import EventPublisher
from app.services.audit_log import (
    get_run,
    incidents_for_run,
    list_runs,
    list_tool_executions,
    list_worker_attempts,
)
from app.services.control_plane import (
    get_execution_plan_for_run,
    list_execution_plan_steps,
)
from app.services.verification import panel as verification_panel
from app.services.checkpoint import (
    list_replay_attempts,
    list_run_checkpoints,
    resume_run_from_checkpoint,
)
from app.services.finops import run_cost_summary
from app.services.finops.leases import apply_lease_effects
from app.services.run_state import RunStateStore
from app.services.run_submission import require_submission, show_run_state
from app.services.run_transitions import (
    RUN_SUBMISSION_UNVERIFIED,
    Actor,
    RunNotFoundError,
    RunTransitionError,
    allowed_actions,
    review_hold,
    submission_state,
)
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    actor_for,
    csrf_protect,
    ensure_tenant_access,
    needs,
    principal_of,
    scoped_tenant,
)
from app.workers.producer import make_event

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])

# v1.6.7 D6: why an action is not offered, or why a form post was refused.
REFUSAL_FALLBACK = "This action is not available now. | 目前無法執行此操作。"
REFUSAL_REASONS = {
    "run_under_review": "The run is held by its post-execution review; see its review page. | "
    "此執行受事後審查限制，請查看審查頁面。",
    "run_not_resumable": "Only a failed or queued run, or one that has been running for more than 15 minutes, can be resumed. | 只有失敗、排隊中，或執行超過 15 分鐘的執行可以恢復。",
    "run_not_in_dlq": "The run has no dead-letter entry that this action applies to. | "
    "此執行沒有可套用此操作的死信紀錄。",
    "run_submission_incomplete": "The budget decision of the submission was missing and was made now; look at the current "
    "status and repeat the action if it still applies. | 此執行提交時尚未完成預算判定，現在已補上；請依目前狀態確認後重新操作。",
    "run_submission_unverified": "It cannot be verified that the budget of this run was decided; an operator has to check "
    "and confirm it on the command line. | 無法確認此執行是否做過預算判定，須由維運人員以命令列查核並確認。",
    "run_missing": "The run no longer exists. | 此執行已不存在。",
    "run_currently_running": "The lease of a running run cannot be released. | 執行中的 run 無法釋放租約。",
    "run_not_awaiting_approval": "Only a run that awaits approval can be decided. | 只有等待核准的執行可以決定。",
}


def refusal_page(code: str, status: str, back_url: str) -> HTMLResponse:
    """The 409 answer to a form post as a page to read. It loads nothing: a refusal has rolled the session back."""
    reason = REFUSAL_REASONS.get(code, REFUSAL_FALLBACK)
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Action refused | 操作遭拒</title></head>'
        '<body style="font-family: sans-serif; margin: 32px;"><h1>Action refused | 操作遭拒</h1>'
        f'<p role="alert" data-testid="refusal-reason">{escape(reason)}</p>'
        f'<p><code data-testid="refusal-code">{escape(code)}</code> · status | 狀態 <code>{escape(status)}</code></p>'
        f'<p><a href="{escape(back_url)}">Back | 返回</a></p></body></html>',
        status_code=409,
    )


def transition_actor(request: Request, claimed_by: str = "") -> Actor:
    """v1.6.7 D7: the signed-in account; ``auth_disabled`` without a sign-in. The form's name is only a claim."""
    principal = principal_of(request)
    return Actor(key_id="auth_disabled" if principal.synthetic else principal.actor, claimed_by=claimed_by.strip()[:128])


@router.get("/dashboard/runs", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="runs"))
async def dashboard_runs(
    request: Request,
    status: str | None = None,
    task_type: str | None = None,
    tenant_id: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    tenant_id = await scoped_tenant(request, session, tenant_id)
    runs = await list_runs(
        session,
        status=status or None,
        task_type=task_type or None,
        tenant_id=tenant_id or None,
        limit=100,
    )
    return templates.TemplateResponse(
        request,
        "runs.html",
        {
            "runs": runs,
            "status": status or "",
            "task_type": task_type or "",
            "tenant_id": tenant_id or "",
            "active": "runs",
        },
    )


@router.get("/dashboard/runs/{run_id}", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="run_detail"))
async def dashboard_run_detail(
    request: Request,
    run_id: str,
    session: AsyncSession = Depends(get_session),
):
    from app.core import tracing
    from app.services import retention

    run = await get_run(session, run_id)
    if run is None:
        # v1.6.0 D17: a purged run renders its tombstone with 200 (the API answers 410 run_purged).
        tombstone = await retention.tombstone_for(session, run_id)
        if tombstone is None:
            if not principal_of(request).is_platform:
                await ensure_tenant_access(request, session, None)  # no existence oracle for tenant-bound users
            raise HTTPException(status_code=404, detail="Run not found.")
        await ensure_tenant_access(request, session, tombstone.tenant_id)
        return templates.TemplateResponse(
            request, "run_purged.html", {"tombstone": retention.tombstone_summary(tombstone), "active": "runs"}
        )
    await ensure_tenant_access(request, session, run.tenant_id)
    incidents = await incidents_for_run(session, run_id)
    attempts = await list_worker_attempts(session, run_id=run_id)
    tool_executions = await list_tool_executions(session, run_id=run_id)
    execution_plan = await get_execution_plan_for_run(session, run_id)
    execution_plan_steps = await list_execution_plan_steps(session, run_id)
    checkpoints = await list_run_checkpoints(session, run_id=run_id)
    replay_attempts = await list_replay_attempts(session, run_id=run_id)
    # v1.6.6 D5a: run IDs in the ledger come from clients; a tenant-bound user sees only the rows of the run's tenant.
    cost_summary = await run_cost_summary(session, run_id=run_id, tenant_id=None if principal_of(request).is_platform else run.tenant_id)
    actions = allowed_actions(run, attempts, hold=await review_hold(session, run_id))
    if not actions["resume"] and await submission_state(session, run) == "unverified":  # v1.6.7 D40
        actions["resume"] = RUN_SUBMISSION_UNVERIFIED
    from app.services.outcomes import list_outcomes
    from app.services.review_queue import list_reviews

    outcomes = await list_outcomes(session, run_id)
    run_reviews = await list_reviews(session, run_id=run_id, limit=20)
    executor_eval = dict((run.evaluation_summary or {}).get("evaluation_event", {}).get("payload", {}) or {})
    latest_outcome = outcomes[-1] if outcomes else None
    platform = await verification_panel.for_run(session, get_settings(), run)
    trace_id = (execution_plan.trace_id if execution_plan else "") or (run.request_payload or {}).get("metadata", {}).get("trace_id", "")
    legal_holds = [retention.hold_to_dict(hold) for hold in await retention.active_holds_for_run(session, run.run_id, run.tenant_id)]
    return templates.TemplateResponse(
        request,
        "run_detail.html",
        {
            "run": run,
            "actions": actions,
            "refusal_reasons": REFUSAL_REASONS,
            "outcomes": outcomes,
            "latest_outcome": latest_outcome,
            "run_reviews": run_reviews,
            "executor_eval": executor_eval,
            "outcome_max_submissions": get_settings().evaluation_outcome_max_submissions,
            "message": request.query_params.get("message", ""),
            "error": request.query_params.get("error", ""),
            "incidents": incidents,
            "attempts": attempts,
            "tool_executions": tool_executions,
            "execution_plan": execution_plan,
            "execution_plan_steps": execution_plan_steps,
            "checkpoints": checkpoints,
            "replay_attempts": replay_attempts,
            "cost_summary": cost_summary,
            "trace_id": trace_id,
            "trace_ui_url": tracing.trace_ui_url(get_settings(), trace_id),
            "legal_holds": legal_holds,
            "platform": platform if verification_panel.visible_to(principal_of(request)) else None,
            "sandbox_rerun_ready": platform["replay_ready"],
            "active": "runs",
        },
    )


@router.post("/dashboard/runs/{run_id}/resume", response_class=HTMLResponse, dependencies=needs("runs.resume"))
async def dashboard_run_resume(
    request: Request,
    run_id: str,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    form = await request.form()
    run = await get_run(session, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    await ensure_tenant_access(request, session, run.tenant_id, permission="runs.resume")
    actor = transition_actor(request, str(form.get("created_by", "")))
    try:
        await require_submission(session, state_store, run_id, "resume", actor=actor)
        plan = await get_execution_plan_for_run(session, run_id)
        steps = await list_execution_plan_steps(session, run_id)
        await resume_run_from_checkpoint(
            session,
            run=run,
            plan=plan,
            steps=steps,
            resume_reason=str(form.get("resume_reason", "Resumed from dashboard")),
            resume_cursor=str(form.get("resume_cursor", "worker_queue")),
            created_by=actor_for(request, "dashboard-operator"),
            actor=actor,
        )
    except RunTransitionError as exc:
        return refusal_page(exc.code, exc.status, f"/dashboard/runs/{run_id}")
    except RunNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Run not found.") from exc
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run.run_id, run.status)
    event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
    await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return HTMLResponse(
        f'<meta http-equiv="refresh" content="0; url=/dashboard/runs/{run_id}">'
        f'<a href="/dashboard/runs/{run_id}">Back to run detail</a>'
    )
