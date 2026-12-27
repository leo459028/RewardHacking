from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.approval_event import ApprovalEvent
from app.models.agent_run import AgentRun
from app.models.benchmark import BenchmarkRun, BenchmarkSample, HoneypotLaunch, HoneypotProbe, TenantAttestationKey  # noqa: F401
from app.models.evaluation_result import EvaluationResultRecord
from app.models.evaluation_review import EvaluationReview, RunOutcome, TenantEvaluationPolicy  # noqa: F401
from app.models.finops import BudgetViolation, CostEvent
from app.models.governance_event import GovernanceEvent
from app.models.judge import JudgeAssessment, ReviewSamplingDecision  # noqa: F401
from app.models.incident import Incident
from app.models.retention import LegalHold, RetentionPurge, RetentionTombstone  # noqa: F401 (v1.6.0 metadata registration)
from app.models.tenant import Tenant, TenantApiKey
from app.models.tool_execution import ToolExecution
from app.models.worker_attempt import WorkerAttempt
from app.observability.metrics import INCIDENTS_TOTAL
from app.schemas.agent import AgentRequest
from app.schemas.audit import ApprovalDecisionRequest
from app.services import audit_chain
from app.services.control_plane import sync_execution_plan_on_approval
from app.services.governance_audit import persist_governance_event as persist_governance_event
from app.services.orchestrator import OrchestrationResult
from app.services.review_queue import open_or_merge_review
from app.services.run_transitions import (
    Actor,
    RunNotFoundError,
    add_transition_event,
    close_open_attempts,
    current_plan,
    keep_legacy_decision,
    lock_for,
    lock_run,
    queued_state,
)


@dataclass(frozen=True)
class DashboardSummary:
    total_runs: int
    completed: int
    escalated: int
    denied: int
    queued: int
    running: int
    awaiting_approval: int
    failed: int
    average_risk_score: float
    recent_incidents: list[Incident]


@dataclass(frozen=True)
class ObservabilitySummary:
    worker: dict[str, int]
    incidents: dict[str, int]
    approvals: dict[str, int]
    evaluator: dict[str, int]
    slo: dict[str, int]
    finops: dict[str, int] = None  # type: ignore[assignment]


@dataclass(frozen=True)
class GovernanceSummary:
    tenant_id: str
    total_runs: int
    awaiting_approval: int
    denied: int
    quota_limited: int
    average_risk_score: float
    recent_events: list[GovernanceEvent]


def _requires_review(status: str, summary: dict[str, Any]) -> bool:
    if status in {"denied", "escalated", "awaiting_approval", "failed", "review_required"}:
        return True
    event_payload = (
        summary.get("evaluation_event", {})
        .get("payload", {})
        if isinstance(summary, dict)
        else {}
    )
    return event_payload.get("verdict") == "review"


def _incident_payload(result: OrchestrationResult) -> tuple[str, str, str] | None:
    status = result.response.status
    if status == "denied":
        return ("high", "policy_denied", result.response.decision_reason)
    if status == "escalated":
        return ("medium", "policy_escalated", result.response.decision_reason)
    if status == "awaiting_approval":
        return ("medium", "approval_required", result.response.decision_reason)
    if status == "failed":
        return ("high", "worker_failed", result.response.decision_reason)

    incident_event = result.evaluation_summary.get("incident_event")
    if isinstance(incident_event, dict):
        payload = incident_event.get("payload", {})
        return (
            payload.get("severity", "medium"),
            payload.get("code", "eval_review_required"),
            payload.get("detail", "Evaluation requires review."),
        )
    return None


def _add_incident(
    session: AsyncSession,
    *,
    run_id: str,
    severity: str,
    code: str,
    detail: str,
) -> None:
    session.add(
        Incident(
            run_id=run_id,
            severity=severity,
            code=code,
            detail=detail,
        )
    )
    INCIDENTS_TOTAL.labels(severity=severity, code=code).inc()


def _approval_expiry(request: AgentRequest) -> datetime:
    ttl = int(request.metadata.get("approval_ttl_seconds", get_settings().approval_ttl_seconds))
    return datetime.now(timezone.utc) + timedelta(seconds=ttl)


def _sync_approval_summary(
    summary: dict[str, Any],
    *,
    status: str,
    reviewer: str = "",
    reason: str = "",
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    approval = dict(summary.get("approval", {}))
    approval.update(
        {
            "status": status,
            "reviewer": reviewer,
            "reason": reason or approval.get("reason", ""),
        }
    )
    if expires_at is not None:
        approval["expires_at"] = expires_at.isoformat()
        approval["expired"] = expires_at <= datetime.now(timezone.utc)
    summary["approval"] = approval
    return summary


def _append_event(summary: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    events = list(summary.get("event_timeline", []))
    events.append(event)
    summary["event_timeline"] = events
    return summary


async def _persist_approval_required(
    session: AsyncSession,
    request: AgentRequest,
    result: OrchestrationResult,
    run_summary: dict[str, Any],
) -> None:
    if result.response.status != "awaiting_approval":
        return
    expires_at = _approval_expiry(request)
    _sync_approval_summary(
        run_summary,
        status="pending",
        reason=result.response.decision_reason,
        expires_at=expires_at,
    )
    session.add(
        ApprovalEvent(
            run_id=result.response.run_id,
            status="pending",
            reviewer="",
            reason=result.response.decision_reason,
            expires_at=expires_at,
            expired=expires_at <= datetime.now(timezone.utc),
        )
    )


async def list_worker_attempts(
    session: AsyncSession,
    *,
    run_id: str | None = None,
    status: str | None = None,
    tenant_id: str | None = None,
    limit: int = 100,
) -> list[WorkerAttempt]:
    """Newest attempts first; ``tenant_id`` limits them to runs of one tenant (v1.6.6 D5a), None = every tenant."""
    stmt = select(WorkerAttempt).order_by(WorkerAttempt.created_at.desc()).limit(limit)
    if run_id:
        stmt = stmt.where(WorkerAttempt.run_id == run_id)
    if status:
        stmt = stmt.where(WorkerAttempt.status == status)
    if tenant_id is not None:
        stmt = stmt.join(AgentRun, AgentRun.run_id == WorkerAttempt.run_id).where(AgentRun.tenant_id == tenant_id)
    return list((await session.scalars(stmt)).all())


async def persist_tool_executions(
    session: AsyncSession,
    *,
    run_id: str,
    summary: dict[str, Any],
) -> None:
    transcript = (
        summary.get("execution_event", {})
        .get("payload", {})
        .get("tool_transcript", [])
        if isinstance(summary, dict)
        else []
    )
    for entry in transcript:
        session.add(
            ToolExecution(
                run_id=run_id,
                tool_name=str(entry.get("tool_name", "")),
                status=str(entry.get("status", "")),
                detail=str(entry.get("detail", "")),
                sandbox_policy=dict(entry.get("sandbox_policy", {})),
                artifact_refs=list(entry.get("artifact_refs", [])),
            )
        )


async def list_tool_executions(
    session: AsyncSession,
    *,
    run_id: str,
    limit: int = 100,
) -> list[ToolExecution]:
    stmt = (
        select(ToolExecution)
        .where(ToolExecution.run_id == run_id)
        .order_by(ToolExecution.created_at.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def persist_evaluation_result(
    session: AsyncSession,
    *,
    request: AgentRequest,
    result: OrchestrationResult,
) -> EvaluationReview | None:
    payload = result.evaluation_summary.get("evaluation_event", {}).get("payload", {})
    if not payload:
        return None
    session.add(
        EvaluationResultRecord(
            run_id=result.response.run_id,
            task_type=request.task_type,
            verdict=str(payload.get("verdict", "")),
            final_score=float(payload.get("final_score", 0.0)),
            rubric=dict(payload.get("rubric", {"task_type": request.task_type})),
            judge_signal=dict(payload.get("judge_signal", {"enabled": False})),
            explanation=str(payload.get("explanation", "")),
            tenant_id=request.tenant_id or "default",
            evaluator_version=str(payload.get("evaluator_version", "")),
            evaluation_source=str(payload.get("evaluation_source", "executor") or "executor"),
            assurance_level=str(payload.get("assurance_level", "simulated") or "simulated"),
            findings=list(payload.get("findings", []) or []),
            review_priority=str(payload.get("review_priority", "") or ""),
            outcome_id=str(payload.get("outcome_id", "") or ""),
            suspicion_score=float(payload.get("suspicion_score", 0.0) or 0.0),
        )
    )
    if payload.get("verdict") == "review" and result.response.status == "review_required":
        return await open_or_merge_review(
            session,
            run_id=result.response.run_id,
            tenant_id=request.tenant_id or "default",
            evaluation=payload,
        )
    return None


async def _triage_after_commit(session: AsyncSession, review: EvaluationReview | None) -> None:
    """Advisory judge triage of a worker-path review after the run transaction committed (inline or background)."""
    if review is None:
        return
    from app.core.config import get_settings
    from app.services.judge_background import dispatch_triage

    await dispatch_triage(session, review, get_settings())


async def triage_saved_review(session: AsyncSession, review_id: str) -> None:
    """Triage a review after the caller's commit (v1.6.7 D25), on its current row: it may be decided by now."""
    stmt = select(EvaluationReview).where(EvaluationReview.review_id == review_id)
    review = await session.scalar(stmt.execution_options(populate_existing=True))
    if review is not None and review.status in ("open", "needs_info"):
        await _triage_after_commit(session, review)


async def list_evaluation_results(
    session: AsyncSession,
    *,
    task_type: str | None = None,
    verdict: str | None = None,
    tenant_id: str | None = None,
    limit: int = 100,
) -> list[EvaluationResultRecord]:
    stmt = select(EvaluationResultRecord).order_by(EvaluationResultRecord.created_at.desc()).limit(limit)
    if task_type:
        stmt = stmt.where(EvaluationResultRecord.task_type == task_type)
    if verdict:
        stmt = stmt.where(EvaluationResultRecord.verdict == verdict)
    if tenant_id:
        stmt = stmt.join(AgentRun, AgentRun.run_id == EvaluationResultRecord.run_id).where(
            AgentRun.tenant_id == tenant_id
        )
    return list((await session.scalars(stmt)).all())


async def list_governance_events(
    session: AsyncSession,
    *,
    tenant_id: str | None = None,
    event_type: str | None = None,
    limit: int = 100,
) -> list[GovernanceEvent]:
    stmt = select(GovernanceEvent).order_by(GovernanceEvent.created_at.desc()).limit(limit)
    if tenant_id:
        stmt = stmt.where(GovernanceEvent.tenant_id == tenant_id)
    if event_type:
        stmt = stmt.where(GovernanceEvent.event_type == event_type)
    return list((await session.scalars(stmt)).all())


async def governance_summary(
    session: AsyncSession,
    *,
    tenant_id: str = "default",
) -> GovernanceSummary:
    total_runs = (
        await session.scalar(
            select(func.count()).select_from(AgentRun).where(AgentRun.tenant_id == tenant_id)
        )
        or 0
    )
    average_risk_score = (
        await session.scalar(
            select(func.avg(AgentRun.risk_score)).where(AgentRun.tenant_id == tenant_id)
        )
        or 0.0
    )

    async def count_status(status: str) -> int:
        return (
            await session.scalar(
                select(func.count())
                .select_from(AgentRun)
                .where(AgentRun.tenant_id == tenant_id, AgentRun.status == status)
            )
            or 0
        )

    quota_limited = (
        await session.scalar(
            select(func.count())
            .select_from(GovernanceEvent)
            .where(
                GovernanceEvent.tenant_id == tenant_id,
                GovernanceEvent.event_type.in_(
                    [
                        "request_quota_exceeded",
                        "high_risk_quota_exceeded",
                        "user_request_quota_exceeded",
                        "tool_quota_exceeded",
                        "mcp_server_quota_exceeded",
                    ]
                ),
            )
        )
        or 0
    )

    return GovernanceSummary(
        tenant_id=tenant_id,
        total_runs=total_runs,
        awaiting_approval=await count_status("awaiting_approval"),
        denied=await count_status("denied"),
        quota_limited=quota_limited,
        average_risk_score=round(float(average_risk_score), 3),
        recent_events=await list_governance_events(session, tenant_id=tenant_id, limit=10),
    )


async def create_tenant(
    session: AsyncSession,
    *,
    tenant_id: str,
    display_name: str,
    request_limit_per_minute: int,
    high_risk_limit_per_hour: int,
) -> Tenant:
    existing = await get_tenant(session, tenant_id)
    if existing is not None:
        return existing
    tenant = Tenant(
        tenant_id=tenant_id,
        display_name=display_name,
        status="active",
        request_limit_per_minute=request_limit_per_minute,
        high_risk_limit_per_hour=high_risk_limit_per_hour,
    )
    session.add(tenant)
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def update_tenant(
    session: AsyncSession,
    tenant: Tenant,
    *,
    display_name: str | None = None,
    status: str | None = None,
    request_limit_per_minute: int | None = None,
    high_risk_limit_per_hour: int | None = None,
) -> Tenant:
    if display_name is not None:
        tenant.display_name = display_name
    if status is not None:
        tenant.status = status
    if request_limit_per_minute is not None:
        tenant.request_limit_per_minute = request_limit_per_minute
    if high_risk_limit_per_hour is not None:
        tenant.high_risk_limit_per_hour = high_risk_limit_per_hour
    await session.commit()
    await session.refresh(tenant)
    return tenant


async def get_tenant(session: AsyncSession, tenant_id: str) -> Tenant | None:
    return await session.scalar(select(Tenant).where(Tenant.tenant_id == tenant_id))


async def list_tenants(session: AsyncSession, *, limit: int = 100) -> list[Tenant]:
    stmt = select(Tenant).order_by(Tenant.created_at.asc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def list_tenant_api_keys(
    session: AsyncSession,
    *,
    tenant_id: str,
) -> list[TenantApiKey]:
    """Every key of the tenant, newest first (v1.6.6: no limit; a cut list looked complete)."""
    stmt = (
        select(TenantApiKey)
        .where(TenantApiKey.tenant_id == tenant_id)
        .order_by(TenantApiKey.created_at.desc(), TenantApiKey.id.desc())
    )
    return list((await session.scalars(stmt)).all())


MAX_ROW_ID = 2**31 - 1  # the primary key column is a 32-bit integer


def _row_id(value: str) -> int | None:
    """``value`` as a row ID, or None: ASCII digits only, no longer and no larger than the column holds."""
    if not (value.isascii() and value.isdigit()) or len(value) > len(str(MAX_ROW_ID)):
        return None
    number = int(value)
    return number if number <= MAX_ROW_ID else None


async def get_tenant_api_key(
    session: AsyncSession,
    *,
    tenant_id: str,
    key_id: str,
) -> TenantApiKey | None:
    """The key named by ``key_id`` or, for a number, by its row ID; None when the tenant has no such key."""
    if "\0" in str(key_id):  # Postgres refuses the character in any text, so no key has it
        return None
    found = await session.scalar(
        select(TenantApiKey).where(
            TenantApiKey.tenant_id == tenant_id,
            TenantApiKey.key_id == str(key_id),
        )
    )
    row_id = _row_id(str(key_id))
    if found is None and row_id is not None:
        found = await session.scalar(
            select(TenantApiKey).where(
                TenantApiKey.tenant_id == tenant_id,
                TenantApiKey.id == row_id,
            )
        )
    return found


async def persist_orchestration_result(
    session: AsyncSession,
    request: AgentRequest,
    result: OrchestrationResult,
    *,
    commit: bool = True,
) -> AgentRun:
    """Store a new run. With ``commit=False`` (v1.6.7 D36) the caller commits and triages the run's open review after it."""
    response = result.response
    summary = dict(result.evaluation_summary)
    await _persist_approval_required(session, request, result, summary)
    run = AgentRun(
        run_id=response.run_id,
        tenant_id=request.tenant_id or "default",
        user_id=request.user_id,
        task_type=request.task_type,
        prompt=request.prompt,
        goal=request.goal,
        status=response.status,
        decision_reason=response.decision_reason,
        risk_score=response.risk_score,
        policy_flags=response.policy_flags,
        request_payload=request.model_dump(),
        execution_output=result.execution_output,
        evaluation_summary=summary,
        result={
            "response": response.model_dump(),
            "execution_output": result.execution_output,
            "evaluation_summary": summary,
        },
        requires_human_review=_requires_review(response.status, summary),
    )
    session.add(run)

    incident = _incident_payload(result)
    if incident is not None:
        severity, code, detail = incident
        _add_incident(session, run_id=response.run_id, severity=severity, code=code, detail=detail)
    await persist_tool_executions(session, run_id=response.run_id, summary=summary)
    review = await persist_evaluation_result(session, request=request, result=result)

    if not commit:
        await session.flush()
        return run
    await session.commit()
    await _triage_after_commit(session, review)
    await session.refresh(run)
    return run


async def update_orchestration_result(
    session: AsyncSession,
    run: AgentRun,
    request: AgentRequest,
    result: OrchestrationResult,
    *,
    commit: bool = True,
) -> AgentRun:
    """Store the result of an execution. ``commit`` as in ``persist_orchestration_result``."""
    response = result.response
    summary = dict(result.evaluation_summary)
    await _persist_approval_required(session, request, result, summary)
    run.status = response.status
    run.tenant_id = request.tenant_id or run.tenant_id or "default"
    run.decision_reason = response.decision_reason
    run.risk_score = response.risk_score
    run.policy_flags = response.policy_flags
    run.request_payload = request.model_dump()
    run.execution_output = result.execution_output
    run.evaluation_summary = summary
    run.result = {
        "response": response.model_dump(),
        "execution_output": result.execution_output,
        "evaluation_summary": summary,
    }
    run.requires_human_review = _requires_review(response.status, summary)

    incident = _incident_payload(result)
    if incident is not None:
        severity, code, detail = incident
        _add_incident(session, run_id=response.run_id, severity=severity, code=code, detail=detail)
    await persist_tool_executions(session, run_id=response.run_id, summary=summary)
    review = await persist_evaluation_result(session, request=request, result=result)

    if not commit:
        await session.flush()
        return run
    await session.commit()
    await _triage_after_commit(session, review)
    await session.refresh(run)
    return run


async def list_runs(
    session: AsyncSession,
    *,
    status: str | None = None,
    task_type: str | None = None,
    tenant_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[AgentRun]:
    stmt = select(AgentRun).order_by(AgentRun.created_at.desc()).limit(limit).offset(offset)
    if status:
        stmt = stmt.where(AgentRun.status == status)
    if task_type:
        stmt = stmt.where(AgentRun.task_type == task_type)
    if tenant_id:
        stmt = stmt.where(AgentRun.tenant_id == tenant_id)
    return list((await session.scalars(stmt)).all())


async def get_run(session: AsyncSession, run_id: str) -> AgentRun | None:
    return await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))


async def get_run_tenant(session: AsyncSession, run_id: str) -> str | None:
    """The tenant of a run, None = no such run. Reads the column only: a loaded run would stay in the session, and the
    write that follows the check would work on that copy instead of the current row (v1.6.6 D5a)."""
    return await session.scalar(select(AgentRun.tenant_id).where(AgentRun.run_id == run_id))


async def list_incidents(
    session: AsyncSession,
    *,
    severity: str | None = None,
    tenant_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[Incident]:
    stmt = select(Incident).order_by(Incident.created_at.desc()).limit(limit).offset(offset)
    if severity:
        stmt = stmt.where(Incident.severity == severity)
    if tenant_id:
        stmt = stmt.join(AgentRun, AgentRun.run_id == Incident.run_id).where(AgentRun.tenant_id == tenant_id)
    return list((await session.scalars(stmt)).all())


async def incidents_for_run(session: AsyncSession, run_id: str) -> list[Incident]:
    stmt = select(Incident).where(Incident.run_id == run_id).order_by(Incident.created_at.desc())
    return list((await session.scalars(stmt)).all())


async def list_approvals(
    session: AsyncSession,
    *,
    status: str | None = None,
    reviewer: str | None = None,
    expired: bool | None = None,
    tenant_id: str | None = None,
    limit: int = 100,
) -> list[AgentRun]:
    stmt = (
        select(AgentRun)
        .join(ApprovalEvent, ApprovalEvent.run_id == AgentRun.run_id)
        .where(AgentRun.status == "awaiting_approval")
        .order_by(ApprovalEvent.created_at.desc())
        .limit(limit)
    )
    if status:
        stmt = stmt.where(ApprovalEvent.status == status)
    if reviewer:
        stmt = stmt.where(ApprovalEvent.reviewer == reviewer)
    if expired is not None:
        now = datetime.now(timezone.utc)
        stmt = stmt.where((ApprovalEvent.expired.is_(expired)) | (ApprovalEvent.expires_at <= now if expired else ApprovalEvent.expires_at > now))
    if tenant_id:
        stmt = stmt.where(AgentRun.tenant_id == tenant_id)
    return list((await session.scalars(stmt)).unique().all())


class ApprovalStateError(Exception):
    """Raised when an approval decision targets a run that is not awaiting pre-execution approval."""

    code = "run_not_awaiting_approval"

    def __init__(self, status: str):
        super().__init__(
            f"Run status is '{status}'; approval decisions apply only to runs awaiting pre-execution approval. "
            "Post-execution reviews are decided via /v1/reviews/{review_id}/decision."
        )
        self.status = status


async def apply_approval_decision(
    session: AsyncSession,
    run_id: str,
    decision: ApprovalDecisionRequest,
) -> AgentRun | None:
    """Decide an approval in one commit; the lease changes once, with the status (v1.6.7 D35, D37). Afterwards the
    caller applies the lease effects."""
    run = await lock_run(session, run_id)
    if run is None:
        return None
    if run.status != "awaiting_approval":
        raise ApprovalStateError(run.status)
    plan = await current_plan(session, run_id)
    if decision.decision == "approve_once":
        await keep_legacy_decision(session, run)
        await close_open_attempts(session, run_id)  # v1.6.7 D28: a new start, like a resume

    summary = dict(run.evaluation_summary or {})
    approval = dict(summary.get("approval", {}))
    approval.update(
        {
            "status": decision.decision,
            "reviewer": decision.reviewer,
            "reason": decision.reason,
            "decided_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    summary["approval"] = approval
    approval_event = ApprovalEvent(
        run_id=run.run_id,
        status=decision.decision,
        reviewer=decision.reviewer,
        reason=decision.reason,
        expired=bool(approval.get("expired", False)),
    )
    session.add(approval_event)
    audit_chain.track(session, audit_chain.APPROVAL_DECISION, approval_event)  # v1.6.1 D30 / Q8

    events = list(summary.get("event_timeline", []))
    events.append(
        {
            "event_type": "approval.decision",
            "status": decision.decision,
            "reviewer": decision.reviewer,
            "ts": approval["decided_at"],
        }
    )
    summary["event_timeline"] = events

    if decision.decision == "approve_once":
        request_payload = dict(run.request_payload or {})
        constraints = dict(request_payload.get("constraints", {}))
        constraints["requires_human_approval"] = True
        request_payload["constraints"] = constraints
        run.request_payload = request_payload
        run.status = "queued"
        run.decision_reason = f"Approved once by {decision.reviewer}: {decision.reason}"
        run.requires_human_review = False
        summary["run_state"] = queued_state(datetime.now(timezone.utc))
    elif decision.decision == "deny":
        run.status = "denied"
        run.decision_reason = f"Denied by {decision.reviewer}: {decision.reason}"
        run.requires_human_review = False
        summary["run_state"] = {
            "status": "denied",
            "updated_at": approval["decided_at"],
        }
        _add_incident(
            session,
            run_id=run.run_id,
            severity="high",
            code="approval_denied",
            detail=run.decision_reason,
        )
    elif decision.decision == "request_changes":
        run.status = "awaiting_approval"
        run.decision_reason = f"Changes requested by {decision.reviewer}: {decision.reason}"
        run.requires_human_review = True
        summary["run_state"] = {
            "status": "awaiting_approval",
            "updated_at": approval["decided_at"],
        }
    else:
        raise ValueError("decision must be approve_once, deny, or request_changes")

    run.evaluation_summary = summary
    await sync_execution_plan_on_approval(
        session,
        run=run,
        decision=decision.decision,
        reviewer=decision.reviewer,
        reason=decision.reason,
    )
    from app.services.finops import acquire_run_budget_lease, release_run_budget_lease

    if decision.decision == "deny":
        await release_run_budget_lease(
            session,
            None,
            run_id=run.run_id,
            tenant_id=run.tenant_id,
            only_tenant_id=run.tenant_id or None,
            reason=run.decision_reason,
        )
    elif decision.decision == "approve_once":
        await acquire_run_budget_lease(session, None, run=run, plan=plan)
    summary = dict(run.evaluation_summary or {})
    run.result = {
        "response": {
            "run_id": run.run_id,
            "status": run.status,
            "decision_reason": run.decision_reason,
            "risk_score": run.risk_score,
            "policy_flags": run.policy_flags,
        },
        "execution_output": run.execution_output,
        "evaluation_summary": summary,
    }
    await session.commit()
    await session.refresh(run)
    return run


async def expire_stale_approvals(session: AsyncSession, *, tenant_id: str | None = None) -> list[str]:
    """Expire overdue approvals and deny their runs; ``tenant_id`` limits it to one tenant (v1.6.6 D5a), None = all.

    A run that waits again, for example a retry that meets an open tool breaker, has a request of its own: only its
    newest one decides whether the run is denied (v1.6.7)."""
    now = datetime.now(timezone.utc)
    stale = (ApprovalEvent.status == "pending", (ApprovalEvent.expired.is_(True)) | (ApprovalEvent.expires_at <= now))
    stmt = select(ApprovalEvent.run_id).where(*stale).distinct()
    if tenant_id is not None:
        stmt = stmt.join(AgentRun, AgentRun.run_id == ApprovalEvent.run_id).where(AgentRun.tenant_id == tenant_id)
    run_ids = sorted((await session.scalars(stmt)).all())  # v1.6.7 D26: one order, so two sweeps never wait for each other
    expired_run_ids: list[str] = []

    for run_id in run_ids:
        run = await lock_run(session, run_id)
        events = select(ApprovalEvent).where(ApprovalEvent.run_id == run_id, *stale).order_by(ApprovalEvent.id)
        stale_events = list((await session.scalars(events.execution_options(populate_existing=True))).all())
        pending = select(ApprovalEvent.id).where(ApprovalEvent.run_id == run_id, ApprovalEvent.status == "pending")
        newest_id = await session.scalar(pending.order_by(ApprovalEvent.id.desc()).limit(1))
        overdue = any(event.id == newest_id for event in stale_events)
        for event in stale_events:
            event.expired = True
            event.status = "expired"
            if not event.reviewer:
                event.reviewer = "system_ttl_sweeper"
            audit_chain.track(session, audit_chain.APPROVAL_DECISION, event)  # v1.6.1: the TTL expiry is a decision too
        if overdue and run is not None and run.status == "awaiting_approval":
            await current_plan(session, run_id)
            reason = "Approval TTL expired without reviewer decision."
            run.status = "denied"
            run.decision_reason = reason
            run.requires_human_review = False
            flags = list(run.policy_flags or [])
            if "approval_ttl_expired" not in flags:
                flags.append("approval_ttl_expired")
            run.policy_flags = flags

            summary = dict(run.evaluation_summary or {})
            approval = dict(summary.get("approval", {}))
            approval.update(
                {
                    "status": "expired",
                    "expired": True,
                    "reviewer": "system_ttl_sweeper",
                    "reason": reason,
                    "decided_at": now.isoformat(),
                }
            )
            summary["approval"] = approval
            summary["run_state"] = {"status": "denied", "updated_at": now.isoformat()}
            run.evaluation_summary = summary

            await sync_execution_plan_on_approval(
                session,
                run=run,
                decision="deny",
                reviewer="system_ttl_sweeper",
                reason=reason,
            )
            from app.services.finops import release_run_budget_lease

            await release_run_budget_lease(
                session,
                None,
                run_id=run.run_id,
                tenant_id=run.tenant_id,
                only_tenant_id=run.tenant_id or None,
                reason=reason,
            )
            summary = dict(run.evaluation_summary or {})
            run.result = {
                "response": {
                    "run_id": run.run_id,
                    "status": run.status,
                    "decision_reason": run.decision_reason,
                    "risk_score": run.risk_score,
                    "policy_flags": run.policy_flags,
                },
                "execution_output": run.execution_output,
                "evaluation_summary": summary,
            }
            expired_run_ids.append(run_id)

    await session.commit()
    return expired_run_ids


async def requeue_dlq_run(session: AsyncSession, run_id: str, actor: Actor | None = None) -> AgentRun | None:
    """Queue a dead-lettered run again, in one commit; None when there is no such run.

    Raises ``RunTransitionError`` when the run may not be requeued. Afterwards the caller applies the lease effects.
    """
    from app.services.finops import acquire_run_budget_lease

    actor = actor or Actor()
    try:
        run = await lock_for(session, run_id, "requeue", actor=actor)
    except RunNotFoundError:
        return None
    previous_status = run.status
    plan = await current_plan(session, run_id)
    await keep_legacy_decision(session, run)
    await close_open_attempts(session, run_id)

    run.status = "queued"
    run.requires_human_review = False  # v1.6.7 D28: the same end state as a resume
    run.decision_reason = "Requeued from worker DLQ by operator."
    flags = [f for f in list(run.policy_flags or []) if f != "worker_failed"]
    if "dlq_requeued" not in flags:
        flags.append("dlq_requeued")
    run.policy_flags = flags
    summary = dict(run.evaluation_summary or {})
    summary["run_state"] = queued_state(datetime.now(timezone.utc))
    run.evaluation_summary = summary
    await acquire_run_budget_lease(session, None, run=run, plan=plan)
    run.result = {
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
        session, "run.requeued", run=run, action="requeue", actor=actor, from_status=previous_status, reason=run.decision_reason
    )
    await session.commit()
    await session.refresh(run)
    return run


async def resolve_dlq_run(
    session: AsyncSession,
    run_id: str,
    *,
    reason: str = "Resolved by operator",
    actor: Actor | None = None,
) -> list[WorkerAttempt]:
    """Close the dead-letter entries of a run without executing it, in one commit.

    The lease is released only when the run is ``failed``; in any other status it belongs to newer work or was settled
    (v1.6.7 D28). Raises ``RunTransitionError`` when there is no entry. A run that is gone can still be cleaned up.
    """
    actor = actor or Actor()
    try:
        run = await lock_for(session, run_id, "resolve", actor=actor)
    except RunNotFoundError:
        run = None
    stmt = select(WorkerAttempt).where(
        WorkerAttempt.run_id == run_id,
        WorkerAttempt.status == "dlq",
    )
    attempts = list((await session.scalars(stmt)).all())
    for attempt in attempts:
        attempt.status = "dlq_resolved"
        base_reason = (attempt.failure_reason or "").strip()
        attempt.failure_reason = f"{base_reason} | resolved: {reason}".strip(" |")
    if run is None or run.status == "failed":
        # v1.6.6: run IDs in the ledger come from clients, so only rows of the run's tenant count and are released.
        only_tenant_id = (run.tenant_id or None) if run is not None else None
        actual_costs = select(func.count()).select_from(CostEvent).where(CostEvent.run_id == run_id, CostEvent.cost_type == "actual")
        if only_tenant_id is not None:
            actual_costs = actual_costs.where(CostEvent.tenant_id == only_tenant_id)
        if not await session.scalar(actual_costs):
            from app.services.finops import release_run_budget_lease

            await release_run_budget_lease(
                session,
                None,
                run_id=run_id,
                tenant_id=run.tenant_id if run is not None else None,
                only_tenant_id=only_tenant_id,
                reason=f"DLQ resolved without actual execution: {reason}",
            )
    if run is not None:
        add_transition_event(
            session, "run.dlq_resolved", run=run, action="resolve", actor=actor, from_status=run.status, reason=reason
        )
    await session.commit()
    return attempts


async def dashboard_summary(session: AsyncSession, *, tenant_id: str | None = None) -> DashboardSummary:
    """Overview counts; ``tenant_id`` limits them to one tenant (v1.6.1 D22, tenant-bound Dashboard users)."""

    def scoped(stmt):
        return stmt.where(AgentRun.tenant_id == tenant_id) if tenant_id else stmt

    total_runs = await session.scalar(scoped(select(func.count()).select_from(AgentRun))) or 0
    average_risk_score = await session.scalar(scoped(select(func.avg(AgentRun.risk_score)))) or 0.0

    async def count_status(status: str) -> int:
        return (
            await session.scalar(
                scoped(select(func.count()).select_from(AgentRun).where(AgentRun.status == status))
            )
            or 0
        )

    return DashboardSummary(
        total_runs=total_runs,
        completed=await count_status("completed"),
        escalated=await count_status("escalated"),
        denied=await count_status("denied"),
        queued=await count_status("queued"),
        running=await count_status("running"),
        awaiting_approval=await count_status("awaiting_approval"),
        failed=await count_status("failed"),
        average_risk_score=round(float(average_risk_score), 3),
        recent_incidents=await list_incidents(session, tenant_id=tenant_id, limit=5),
    )


async def observability_summary(session: AsyncSession) -> ObservabilitySummary:
    async def count(model, *where) -> int:
        stmt = select(func.count()).select_from(model)
        for condition in where:
            stmt = stmt.where(condition)
        return await session.scalar(stmt) or 0

    settings = get_settings()
    return ObservabilitySummary(
        worker={
            "completed": await count(WorkerAttempt, WorkerAttempt.status == "completed"),
            "retry_scheduled": await count(WorkerAttempt, WorkerAttempt.status == "retry_scheduled"),
            "dlq": await count(WorkerAttempt, WorkerAttempt.status == "dlq"),
        },
        incidents={
            "total": await count(Incident),
            "high": await count(Incident, Incident.severity == "high"),
            "medium": await count(Incident, Incident.severity == "medium"),
        },
        approvals={
            "pending": await count(ApprovalEvent, ApprovalEvent.status == "pending"),
            "request_changes": await count(ApprovalEvent, ApprovalEvent.status == "request_changes"),
            "expired": await count(ApprovalEvent, ApprovalEvent.expired.is_(True)),
        },
        evaluator={
            "pass": await count(EvaluationResultRecord, EvaluationResultRecord.verdict == "pass"),
            "review": await count(EvaluationResultRecord, EvaluationResultRecord.verdict == "review"),
        },
        slo={
            "worker_completion_latency_target_seconds": settings.worker_completion_latency_target_seconds,
            "incident_response_target_seconds": settings.incident_response_target_seconds,
        },
        finops={
            "cost_events": await count(CostEvent),
            "open_violations": await count(BudgetViolation, BudgetViolation.resolution_status == "open"),
            "budget_blocked_runs": await count(
                Incident,
                Incident.code.in_(["finops_budget_exceeded", "finops_budget_approval_required"]),
            ),
        },
    )
