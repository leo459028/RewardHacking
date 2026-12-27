from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.agent_run import AgentRun
from app.models.checkpoint import ReplayAttempt, RunCheckpoint
from app.models.control_plane import ExecutionPlan, ExecutionPlanStep
from app.services.run_transitions import (
    Actor,
    add_transition_event,
    close_open_attempts,
    current_plan,
    keep_legacy_decision,
    lock_for,
    queued_state,
)
from app.services.sandbox import gate
from app.services.verification import sampling
from app.services.verification.errors import VerificationError

SANDBOX_RERUN_UNAVAILABLE = "sandbox_rerun_unavailable"


def checkpoint_to_dict(checkpoint: RunCheckpoint) -> dict:
    return {
        "checkpoint_id": checkpoint.checkpoint_id,
        "run_id": checkpoint.run_id,
        "tenant_id": checkpoint.tenant_id,
        "trace_id": checkpoint.trace_id,
        "checkpoint_type": checkpoint.checkpoint_type,
        "status": checkpoint.status,
        "resume_cursor": checkpoint.resume_cursor,
        "state_payload": checkpoint.state_payload,
        "created_by": checkpoint.created_by,
        "created_at": checkpoint.created_at,
    }


def replay_attempt_to_dict(attempt: ReplayAttempt) -> dict:
    return {
        "replay_id": attempt.replay_id,
        "source_run_id": attempt.source_run_id,
        "tenant_id": attempt.tenant_id,
        "trace_id": attempt.trace_id,
        "mode": attempt.mode,
        "status": attempt.status,
        "result_payload": attempt.result_payload,
        "limitations": attempt.limitations,
        "created_by": attempt.created_by,
        "created_at": attempt.created_at,
    }


def _checkpoint_payload(
    *,
    run: AgentRun,
    plan: ExecutionPlan | None,
    steps: list[ExecutionPlanStep],
    extra: dict | None = None,
) -> dict:
    payload = {
        "request_payload": run.request_payload,
        "policy_decision": dict(run.evaluation_summary.get("policy", {})),
        "execution_plan": {
            "plan_id": plan.plan_id,
            "workflow_id": plan.workflow_id,
            "workflow_version": plan.workflow_version,
            "status": plan.status,
            "selected_tools": plan.selected_tools,
        }
        if plan is not None
        else {},
        "step_count": len(steps),
        "replay_ready": plan is not None,
    }
    if extra:
        payload.update(extra)
    return payload


async def persist_run_checkpoint(
    session: AsyncSession,
    *,
    run: AgentRun,
    plan: ExecutionPlan | None,
    steps: list[ExecutionPlanStep],
    checkpoint_type: str,
    resume_cursor: str,
    created_by: str,
    extra: dict | None = None,
    commit: bool = True,
) -> RunCheckpoint:
    """Store a checkpoint; with ``commit=False`` it only joins the caller's transaction (v1.6.7 D36)."""
    checkpoint = RunCheckpoint(
        checkpoint_id=f"ckpt_{uuid4().hex}",
        run_id=run.run_id,
        tenant_id=run.tenant_id,
        trace_id=(plan.trace_id if plan is not None else run.request_payload.get("metadata", {}).get("trace_id", "")),
        checkpoint_type=checkpoint_type,
        status=run.status,
        resume_cursor=resume_cursor,
        state_payload=_checkpoint_payload(run=run, plan=plan, steps=steps, extra=extra),
        created_by=created_by,
    )
    session.add(checkpoint)
    if not commit:
        await session.flush()
        return checkpoint
    await session.commit()
    await session.refresh(checkpoint)
    return checkpoint


async def list_run_checkpoints(session: AsyncSession, *, run_id: str) -> list[RunCheckpoint]:
    stmt = select(RunCheckpoint).where(RunCheckpoint.run_id == run_id).order_by(RunCheckpoint.id.asc())
    return list((await session.scalars(stmt)).all())


async def resume_run_from_checkpoint(
    session: AsyncSession,
    *,
    run: AgentRun,
    plan: ExecutionPlan | None,
    steps: list[ExecutionPlanStep],
    resume_reason: str,
    resume_cursor: str,
    created_by: str,
    actor: Actor | None = None,
) -> RunCheckpoint:
    """Queue the run again. Run, attempts, checkpoint, its usage, lease and governance event are one commit.

    ``run`` only names the run: it is locked and read again here, and so is ``plan`` (v1.6.7 D26). ``actor`` is who was
    authenticated; ``created_by`` may be a name the client filled in. Raises ``RunTransitionError`` when refused.
    """
    from app.services.finops import acquire_run_budget_lease, record_checkpoint_usage

    actor = actor or Actor(claimed_by=created_by)
    run = await lock_for(session, run.run_id, "resume", actor=actor)
    previous_status = run.status
    plan = await current_plan(session, run.run_id)
    await keep_legacy_decision(session, run)
    await close_open_attempts(session, run.run_id)
    summary = dict(run.evaluation_summary or {})
    events = list(summary.get("event_timeline", []))
    events.append(
        {
            "event_type": "run.resume_requested",
            "status": "queued",
            "reason": resume_reason,
            "resume_cursor": resume_cursor,
        }
    )
    summary["event_timeline"] = events
    summary["run_state"] = {**queued_state(datetime.now(timezone.utc)), "resume_cursor": resume_cursor}
    summary["resume"] = {
        "status": "queued",
        "reason": resume_reason,
        "created_by": created_by,
        "resume_cursor": resume_cursor,
    }
    run.status = "queued"
    run.requires_human_review = False
    run.decision_reason = f"Resumed by {created_by}: {resume_reason}"
    run.evaluation_summary = summary
    checkpoint = await persist_run_checkpoint(
        session,
        run=run,
        plan=plan,
        steps=steps,
        checkpoint_type="resume",
        resume_cursor=resume_cursor,
        created_by=created_by,
        extra={"resume_reason": resume_reason},
        commit=False,
    )
    await record_checkpoint_usage(session, run=run, plan=plan, checkpoint=checkpoint, commit=False)
    await acquire_run_budget_lease(session, None, run=run, plan=plan)
    run.result = {  # after the lease, which updates the summary
        "response": {
            "run_id": run.run_id,
            "status": run.status,
            "decision_reason": run.decision_reason,
            "risk_score": run.risk_score,
            "policy_flags": run.policy_flags,
        },
        "execution_output": run.execution_output,
        "evaluation_summary": run.evaluation_summary,
    }
    add_transition_event(
        session, "run.resumed", run=run, action="resume", actor=actor, from_status=previous_status, reason=resume_reason
    )
    await session.commit()
    await session.refresh(checkpoint)
    await session.refresh(run)
    return checkpoint


def _replay_attempt(
    *,
    run: AgentRun,
    plan: ExecutionPlan,
    steps: list[ExecutionPlanStep],
    mode: str,
    created_by: str,
    status: str = "completed",
    extra: dict | None = None,
) -> ReplayAttempt:
    return ReplayAttempt(
        replay_id=f"replay_{uuid4().hex}",
        source_run_id=run.run_id,
        tenant_id=run.tenant_id,
        trace_id=plan.trace_id or run.request_payload.get("metadata", {}).get("trace_id", ""),
        mode=mode,
        status=status,
        result_payload={
            "source_status": run.status,
            "replayed_policy": dict(run.evaluation_summary.get("policy", plan.policy_snapshot)),
            "workflow_id": plan.workflow_id,
            "step_count": len(steps),
            "automatic_external_execution": False,
            **(extra or {}),
        },
        limitations={
            "external_tool_calls": False,
            "state_mutation": False,
            "automatic_external_execution": False,
            "note": "V1.4 replay rebuilds auditable execution context without external side effects.",
        },
        created_by=created_by,
    )


async def persist_replay_attempt(
    session: AsyncSession,
    *,
    run: AgentRun,
    plan: ExecutionPlan,
    steps: list[ExecutionPlanStep],
    mode: str,
    created_by: str,
) -> ReplayAttempt:
    attempt = _replay_attempt(run=run, plan=plan, steps=steps, mode=mode, created_by=created_by)
    session.add(attempt)
    await session.commit()
    await session.refresh(attempt)
    return attempt


async def persist_sandbox_replay(
    session: AsyncSession,
    settings: Settings,
    *,
    run: AgentRun,
    plan: ExecutionPlan,
    steps: list[ExecutionPlanStep],
    mode: str,
    created_by: str,
    requested_by: str,
) -> ReplayAttempt:
    """A dry-run replay that also re-runs the tests in the sandbox (v1.6.2 D33).

    Only the platform's tests run again: the agent's tool calls are not repeated, nothing is dispatched or published,
    and no token lease is touched. A new re-run is committed with its attempt, and a running one stays locked until the
    attempt is committed, so the runner cannot finish a re-run before the attempt that waits for it exists.
    """
    suite_id = sampling.bound_suite_id(run)
    outcome = await sampling.latest_outcome(session, run.run_id)
    if not suite_id or outcome is None or not (await gate.evaluate(session, settings)).ready:
        raise VerificationError(
            SANDBOX_RERUN_UNAVAILABLE, "A sandbox re-run needs an open execution gate, a bound suite and an outcome.", 409
        )
    await sampling.lock_new_reruns(session, run.tenant_id)
    row = await sampling.active_for_outcome(session, outcome.outcome_id, lock=True) or await sampling.stage(
        session, settings, run=run, outcome=outcome, suite_id=suite_id, trigger=sampling.TRIGGER_REPLAY, requested_by=requested_by
    )
    waiting = row.status in sampling.ACTIVE_STATUSES
    attempt = _replay_attempt(
        run=run, plan=plan, steps=steps, mode=mode, created_by=created_by, status="queued" if waiting else "completed",
        extra={"verification_id": row.verification_id, "verification_status": row.status, "skip_reason": row.skip_reason},
    )
    session.add(attempt)
    await session.commit()
    await session.refresh(attempt)
    return attempt


async def list_replay_attempts(session: AsyncSession, *, run_id: str) -> list[ReplayAttempt]:
    stmt = select(ReplayAttempt).where(ReplayAttempt.source_run_id == run_id).order_by(ReplayAttempt.id.asc())
    return list((await session.scalars(stmt)).all())
