"""Submission of a run in one transaction, and older runs whose submission left no budget decision (v1.6.7 D36, D40).

- ``persist_submission``: plan, run, audit rows, estimates, budget decision, lease and checkpoint are one commit, so a run
  that anyone can see has its decision. Redis and the judge follow the commit; the route publishes the message.
- ``require_submission``: what resume, requeue and approve do first. A run of v1.6.6 that stopped before its decision is
  decided now, in a transaction of its own, and the person repeats the action on the status they then see. A run whose
  ledger has rows but no decision waits for ``confirm_submission`` (``python -m app.jobs.run_submission``).

The three actions read the state before they lock the run: ``decided`` never changes back.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_run import AgentRun
from app.models.control_plane import ExecutionPlan
from app.observability.metrics import AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL
from app.schemas.agent import AgentRequest
from app.services.audit_log import persist_orchestration_result, triage_saved_review
from app.services.checkpoint import persist_run_checkpoint
from app.services.control_plane import (
    ControlPlanePlanner,
    list_execution_plan_steps,
    list_tool_definitions,
    list_workflow_definitions,
    persist_execution_plan,
)
from app.services.finops.leases import apply_lease_effects
from app.services.finops.recording import decide_budget_from_ledger, record_submit_usage
from app.services.governance_audit import add_governance_event
from app.services.mcp_gateway import McpGatewayContext, persist_preflight_audit
from app.services.orchestrator import OrchestrationResult
from app.services.review_queue import get_open_review
from app.services.run_state import RunStateStore
from app.services.run_transitions import (
    RUN_SUBMISSION_INCOMPLETE,
    RUN_SUBMISSION_UNVERIFIED,
    RUN_UNDER_REVIEW,
    STALLED_AFTER,
    Actor,
    RunTransitionError,
    _attempts,
    allowed_actions,
    budget_decision_marker,
    close_open_attempts,
    current_plan,
    lock_run,
    queued_state,
    record_budget_decision,
    review_hold,
    running_since,
    submission_state,
)

logger = logging.getLogger(__name__)

JOB_ACTOR = "job:run_submission"
SUBMISSION_CONFIRMED = "run.submission_confirmed"
OPEN_STATUSES = ("queued", "awaiting_approval", "failed", "running")  # of a run that can still be executed


async def show_run_state(state_store: RunStateStore, run_id: str, status: str) -> None:
    """Show a committed status in Redis. The commit stands and its message must still go out, so a failure is only
    logged and counted."""
    try:
        await state_store.set_run_state(run_id, status)
    except Exception:  # noqa: BLE001
        AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL.labels(action="state").inc()
        logger.exception("the state of run %s was not updated after the commit", run_id)


# ---------------------------------------------------------------------------
# new submissions
# ---------------------------------------------------------------------------


async def _attach_execution_plan(
    session: AsyncSession, *, planner: ControlPlanePlanner, request: AgentRequest, result: OrchestrationResult
) -> ExecutionPlan:
    plan = planner.plan(
        request=request,
        run_id=result.response.run_id,
        policy_snapshot=dict(result.evaluation_summary.get("policy", {})),
        trace_id=str(request.metadata.get("trace_id", "")),
        workflows=await list_workflow_definitions(session),
        tools=await list_tool_definitions(session),
    )
    result.evaluation_summary["execution_plan"] = plan.model_dump()
    if result.response.status == "queued" and plan.status != "planned":
        result.response.status = "awaiting_approval"
        result.response.decision_reason = "Control plane execution plan requires approval."
        if "control_plane_plan_requires_approval" not in result.response.policy_flags:
            result.response.policy_flags.append("control_plane_plan_requires_approval")
        result.evaluation_summary["run_state"] = {"status": "awaiting_approval"}
        result.evaluation_summary["approval"] = {
            "status": "pending",
            "reason": result.response.decision_reason,
        }
    return await persist_execution_plan(session, plan, commit=False)


def _resume_cursor_for_status(status: str) -> str:
    if status == "queued":
        return "worker_queue"
    if status == "awaiting_approval":
        return "approval_queue"
    return "completed_state"


async def persist_submission(
    session: AsyncSession,
    state_store: RunStateStore,
    *,
    request: AgentRequest,
    result: OrchestrationResult,
    planner: ControlPlanePlanner,
    mcp_context: McpGatewayContext,
    created_by: str,
) -> AgentRun:
    """Store a new run with everything that belongs to it in one commit, also what the caller added to the session.

    ``result`` shows the answer of the budget afterwards. The caller publishes the message of a ``queued`` run.
    """
    plan = await _attach_execution_plan(session, planner=planner, request=request, result=result)
    run = await persist_orchestration_result(session, request, result, commit=False)
    await session.refresh(run)  # its JSON apart from ``result``: a list changed in both would not count as a change
    run_id = run.run_id
    await persist_preflight_audit(session, run_id=run_id, request=request, context=mcp_context, commit=False)
    decision = "not_evaluated"  # the policy refused the run, which ends it
    if run.status != "denied":
        decision = (await record_submit_usage(session, run=run, plan=plan, result=result, commit=False)).decision
    await persist_run_checkpoint(
        session,
        run=run,
        plan=plan,
        steps=await list_execution_plan_steps(session, run_id),
        checkpoint_type="submit",
        resume_cursor=_resume_cursor_for_status(run.status),
        created_by=created_by,
        extra=budget_decision_marker(basis="submission", decision=decision),
        commit=False,
    )
    review = await get_open_review(session, run_id)
    review_id = review.review_id if review is not None else ""
    await session.commit()
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run_id, run.status)
    if review_id:
        await triage_saved_review(session, review_id)
    return run


# ---------------------------------------------------------------------------
# runs of older releases
# ---------------------------------------------------------------------------


async def _can_be_decided(session: AsyncSession, run: AgentRun) -> bool:
    """Whether the run can still be executed by someone's action: not while a worker has it, and not once it has ended."""
    if run.status != "running":
        return run.status in OPEN_STATUSES
    return datetime.now(timezone.utc) - running_since(run, await _attempts(session, run.run_id)) > STALLED_AFTER


async def _end_stalled_execution(session: AsyncSession, run: AgentRun) -> None:
    """A budget decision never moves a running run, so a stalled one is queued first, as a resume does. It has no
    message: a person still has to resume it."""
    if run.status != "running":
        return
    await close_open_attempts(session, run.run_id)
    run.status = "queued"
    summary = {**(run.evaluation_summary or {}), "run_state": queued_state(datetime.now(timezone.utc))}
    run.evaluation_summary = summary
    result = dict(run.result or {})
    run.result = {**result, "response": {**(result.get("response") or {}), "status": "queued"}, "evaluation_summary": summary}


async def _saved(session: AsyncSession, state_store: RunStateStore, run: AgentRun) -> str:
    run_id, status = run.run_id, run.status
    await session.commit()
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run_id, status)
    return status


async def finish_submission(session: AsyncSession, state_store: RunStateStore, run_id: str) -> str | None:
    """Make the budget decision an ``undecided`` run never got, in a transaction of its own; the run's status after it.

    None = there was nothing to decide, or not any more. That is the usual case and does not roll back, so rows the caller has loaded
    stay usable. The status is also returned when someone else made the decision while this call waited for the run.
    """
    run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
    if run is None or await submission_state(session, run) != "undecided" or not await _can_be_decided(session, run):
        return None
    run = await lock_run(session, run_id)
    if run is None:
        return None
    state = await submission_state(session, run)
    if state != "undecided" or not await _can_be_decided(session, run):
        status = run.status
        await session.rollback()
        return status if state == "decided" else None
    await _end_stalled_execution(session, run)
    outcome = await record_submit_usage(session, run=run, plan=await current_plan(session, run_id), commit=False)
    await record_budget_decision(session, run, basis="completed_later", decision=outcome.decision, created_by="system")
    return await _saved(session, state_store, run)


async def confirmation_problem(session: AsyncSession, run: AgentRun) -> str:
    """Why the run cannot be confirmed; "" when it can, ``decided`` when that is not needed (any more)."""
    state = await submission_state(session, run)
    if state == "decided":
        return state
    if not await _can_be_decided(session, run):
        return "run_not_open"
    if await review_hold(session, run.run_id) is not None:
        return RUN_UNDER_REVIEW
    return "" if state == "unverified" else state


async def confirm_submission(
    session: AsyncSession, state_store: RunStateStore, run_id: str, *, reviewer: str, reason: str
) -> str | None:
    """A person has checked the ledger of an ``unverified`` run: decide its budget on the rows it has and record that.

    Returns the run's status, or None when the run is not ``unverified`` (any more), has ended, is being executed or is
    held by its review. The answer may also be that the run needs an approval, or is denied.
    """
    run = await lock_run(session, run_id)
    if run is None or await confirmation_problem(session, run):
        await session.rollback()
        return None
    from_status = run.status
    await _end_stalled_execution(session, run)
    outcome = await decide_budget_from_ledger(session, run=run, plan=await current_plan(session, run_id))
    await record_budget_decision(session, run, basis="operator_confirmed", decision=outcome.decision, created_by=reviewer)
    _add_event(
        session, SUBMISSION_CONFIRMED, run=run, action="confirm", actor=Actor(key_id=JOB_ACTOR, claimed_by=reviewer),
        from_status=from_status, decision=outcome.decision, reason=reason,
    )
    return await _saved(session, state_store, run)


async def require_submission(session: AsyncSession, state_store: RunStateStore, run_id: str, action: str, *, actor: Actor) -> None:
    """Call it before ``resume``, ``requeue`` or ``approve_once``, once the tenant is checked.

    Raises ``RunTransitionError`` when the budget decision had to be made first or cannot be verified. A run the action
    does not apply to is left to the action's own refusal.
    """
    run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
    if run is None or not await _applies(session, run, action):
        return
    finished = await finish_submission(session, state_store, run_id) is not None
    run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id).execution_options(populate_existing=True))
    if run is None or not finished and await submission_state(session, run) != "unverified":
        return
    code, status = RUN_SUBMISSION_INCOMPLETE if finished else RUN_SUBMISSION_UNVERIFIED, run.status
    _add_event(
        session, "run.transition_refused", run=run, action=action, actor=actor, from_status=status, decision="refused",
        reason=code, code=code,
    )
    await session.commit()
    raise RunTransitionError(code, status)


async def _applies(session: AsyncSession, run: AgentRun, action: str) -> bool:
    if action == "approve_once":
        return run.status == "awaiting_approval"
    hold = await review_hold(session, run.run_id)
    return not allowed_actions(run, await _attempts(session, run.run_id), hold=hold)[action]


def _add_event(
    session: AsyncSession, event_type: str, *, run: AgentRun, action: str, actor: Actor, from_status: str, decision: str,
    reason: str, code: str = "",
) -> None:
    details: dict[str, Any] = {
        "action": action, "from_status": from_status, "to_status": run.status, "code": code,
        "actor": actor.key_id, "claimed_by": actor.claimed_by,
    }
    add_governance_event(
        session, tenant_id=run.tenant_id or "default", user_id=actor.key_id, run_id=run.run_id, event_type=event_type,
        decision=decision, reason=reason, details=details,
    )
