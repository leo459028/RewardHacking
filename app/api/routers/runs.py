"""Runs and their execution records (moved from ``app/api/routes.py`` in v1.6.6 D4a, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant, _transition_actor, raise_if_purged, run_missing
from app.api.deps import get_event_publisher, get_state_store
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.schemas.audit import RunRecord, ToolExecutionRecord, WorkerAttemptRecord
from app.schemas.checkpoint import ResumeRunRequest, ResumeRunResponse, RunCheckpointRecord
from app.schemas.control_plane import (
    ExecutionPlanRecord,
    ExecutionPlanStepRecord,
    ReplayBundleResponse,
    RunTraceResponse,
)
from app.services.audit_log import get_run, list_runs, list_tool_executions, list_worker_attempts
from app.services.auth import AuthContext, get_auth_context, is_platform, require_role, require_tenant_scope
from app.services.checkpoint import checkpoint_to_dict, list_run_checkpoints, resume_run_from_checkpoint
from app.services.control_plane import get_execution_plan_for_run, list_execution_plan_steps, step_to_dict
from app.services.events import EventPublisher
from app.services.finops.leases import apply_lease_effects
from app.services.run_state import RunStateStore
from app.services.run_submission import require_submission, show_run_state
from app.services.run_transitions import RunNotFoundError, RunTransitionError
from app.workers.producer import make_event

router = APIRouter(prefix="/v1", tags=["agent"])


def _execution_plan_record(plan) -> ExecutionPlanRecord:
    return ExecutionPlanRecord(
        plan_id=plan.plan_id,
        run_id=plan.run_id,
        tenant_id=plan.tenant_id,
        trace_id=plan.trace_id,
        workflow_id=plan.workflow_id,
        workflow_version=plan.workflow_version,
        status=plan.status,
        model_route=plan.model_route,
        selected_tools=plan.selected_tools,
        steps=plan.steps,
        approval_gates=plan.approval_gates,
        policy_snapshot=plan.policy_snapshot,
        trace_metadata=plan.trace_metadata,
        created_at=plan.created_at,
        updated_at=plan.updated_at,
    )


def _execution_plan_step_record(step) -> ExecutionPlanStepRecord:
    return ExecutionPlanStepRecord(**step_to_dict(step))


def _checkpoint_record(checkpoint) -> RunCheckpointRecord:
    return RunCheckpointRecord(**checkpoint_to_dict(checkpoint))


@router.get("/runs", response_model=list[RunRecord])
async def get_runs(
    status: str | None = None,
    task_type: str | None = None,
    tenant_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    tenant_id = _query_tenant(tenant_id, auth_context)
    return await list_runs(
        session,
        status=status,
        task_type=task_type,
        tenant_id=tenant_id,
        limit=limit,
        offset=offset,
    )


@router.get("/runs/{run_id}/execution-plan", response_model=ExecutionPlanRecord)
async def get_run_execution_plan(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    plan = await get_execution_plan_for_run(session, run_id)
    if plan is None:
        await raise_if_purged(session, run_id, auth_context)
        raise HTTPException(status_code=404, detail="Execution plan not found.")
    # v1.6.6 D5a: the plan names its own tenant, so the check also holds when the run row no longer exists.
    require_tenant_scope(auth_context, plan.tenant_id, platform_may_cross=True, code="tenant_mismatch")
    return _execution_plan_record(plan)


@router.get("/runs/{run_id}/trace", response_model=RunTraceResponse)
async def get_run_trace(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    plan = await get_execution_plan_for_run(session, run_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Execution plan not found.")
    steps = await list_execution_plan_steps(session, run_id)
    return RunTraceResponse(
        trace_id=plan.trace_id or run.request_payload.get("metadata", {}).get("trace_id", ""),
        trace_metadata=plan.trace_metadata,
        run={
            "run_id": run.run_id,
            "tenant_id": run.tenant_id,
            "status": run.status,
            "task_type": run.task_type,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
        },
        execution_plan=_execution_plan_record(plan).model_dump(),
        steps=[_execution_plan_step_record(step) for step in steps],
    )


@router.get("/runs/{run_id}/replay-bundle", response_model=ReplayBundleResponse)
async def get_run_replay_bundle(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    plan = await get_execution_plan_for_run(session, run_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Execution plan not found.")
    steps = await list_execution_plan_steps(session, run_id)
    trace_id = plan.trace_id or run.request_payload.get("metadata", {}).get("trace_id", "")
    return ReplayBundleResponse(
        trace_context={
            "trace_id": trace_id,
            **plan.trace_metadata,
        },
        run={
            "run_id": run.run_id,
            "tenant_id": run.tenant_id,
            "user_id": run.user_id,
            "task_type": run.task_type,
            "status": run.status,
            "request_payload": run.request_payload,
            "execution_output": run.execution_output,
            "evaluation_summary": run.evaluation_summary,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
        },
        policy_decision=dict(run.evaluation_summary.get("policy", plan.policy_snapshot)),
        execution_plan=_execution_plan_record(plan).model_dump(),
        step_audit=[_execution_plan_step_record(step) for step in steps],
        tool_references=plan.selected_tools,
        limitations={
            "automatic_replay": False,
            "external_export": False,
            "note": "V1.4 keeps the auditable replay bundle and adds dry-run replay attempts without re-executing real tools.",
        },
    )


@router.get("/runs/{run_id}/checkpoints", response_model=list[RunCheckpointRecord])
async def get_run_checkpoints(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    return [_checkpoint_record(item) for item in await list_run_checkpoints(session, run_id=run_id)]


@router.post("/runs/{run_id}/resume", response_model=ResumeRunResponse)
async def post_run_resume(
    run_id: str,
    payload: ResumeRunRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    require_role(auth_context, "operator", "admin")
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    actor = _transition_actor(auth_context, claimed_by=payload.created_by)
    try:
        await require_submission(session, state_store, run_id, "resume", actor=actor)
        plan = await get_execution_plan_for_run(session, run_id)
        steps = await list_execution_plan_steps(session, run_id)
        checkpoint = await resume_run_from_checkpoint(
            session,
            run=run,
            plan=plan,
            steps=steps,
            resume_reason=payload.resume_reason,
            resume_cursor=payload.resume_cursor,
            created_by=payload.created_by,
            actor=actor,
        )
    except RunTransitionError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    except RunNotFoundError as exc:
        raise await run_missing(session, run_id, auth_context) from exc
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run.run_id, run.status)
    event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
    await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return ResumeRunResponse(run=RunRecord.model_validate(run), checkpoint=_checkpoint_record(checkpoint))


@router.get("/runs/{run_id}", response_model=RunRecord)
async def get_run_by_id(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    return run


@router.get("/runs/{run_id}/worker-attempts", response_model=list[WorkerAttemptRecord])
async def get_run_worker_attempts(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is not None:
        _query_tenant(run.tenant_id, auth_context)
    else:
        await raise_if_purged(session, run_id, auth_context)
        if not is_platform(auth_context):
            return []  # v1.6.6: without a run nothing tells which tenant the rows belong to
    return await list_worker_attempts(session, run_id=run_id)


@router.get("/runs/{run_id}/tool-executions", response_model=list[ToolExecutionRecord])
async def get_run_tool_executions(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    run = await get_run(session, run_id)
    if run is not None:
        _query_tenant(run.tenant_id, auth_context)
    else:
        await raise_if_purged(session, run_id, auth_context)
        if not is_platform(auth_context):
            return []  # v1.6.6: without a run nothing tells which tenant the rows belong to
    return await list_tool_executions(session, run_id=run_id)
