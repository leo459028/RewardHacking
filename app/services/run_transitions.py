"""v1.6.7 run state transition rules: one place that decides whether a run may be resumed, requeued or resolved.

- Every change of a run's status takes locks in one order: the run, then its reviews and attempts, then the audit
  chain (whose advisory lock is taken just before commit). Rows are read again after the lock (D26).
- A review comes before the status: a run with an undecided review, or whose latest decision confirmed the finding,
  is neither resumed nor requeued (D3).
- Only a ``queued`` run is executed, by the worker that claimed it: the claim adds a ``running`` attempt, and its ID
  shows until the end whose execution it is (D24, D25).
- A refusal saves nothing of the request, only one governance event in a transaction of its own (D7).

This module imports models and infrastructure only. ``outcomes`` and ``review_queue`` use it, and they may not reach
token leases or Kafka (``pyproject.toml``, import contracts); ``review_queue`` is left out to avoid a cycle.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.evaluation_review import EvaluationReview
from app.models.finops import CostEvent, UsageEvent
from app.models.worker_attempt import WorkerAttempt
from app.services.governance_audit import add_governance_event

RUN_UNDER_REVIEW = "run_under_review"
RUN_NOT_IN_DLQ = "run_not_in_dlq"
RUN_NOT_RESUMABLE = "run_not_resumable"
RUN_SUBMISSION_INCOMPLETE = "run_submission_incomplete"
RUN_SUBMISSION_UNVERIFIED = "run_submission_unverified"
_MESSAGES = {
    RUN_UNDER_REVIEW: "The run is held by its post-execution review; decide it via /v1/reviews/{review_id}/decision.",
    RUN_NOT_IN_DLQ: "The run has no dead-letter entry that this action applies to.",
    RUN_NOT_RESUMABLE: "The run cannot be resumed from its current status.",
    RUN_SUBMISSION_INCOMPLETE: "The budget decision of this run's submission was missing and was made now. "
    "Look at the run's current status and repeat the action if it still applies.",
    RUN_SUBMISSION_UNVERIFIED: "It cannot be verified that the budget of this run was decided. An operator has to check its "
    "ledger and confirm it with python -m app.jobs.run_submission.",
}

HELD_STATUSES = ("review_required", "rejected")
RESUMABLE_STATUSES = ("failed", "queued")  # v1.6.7 D2: and ``running``, once it is stalled
STALLED_AFTER = timedelta(minutes=15)  # v1.6.7 D2
RETRY_STATUSES = ("retry_scheduled", "retry_dispatched")
MAX_RETRY_DELAY = timedelta(hours=24)  # v1.6.7 D27

BUDGET_DECISION = "budget_decision"  # checkpoint type and ``state_payload`` key
BUDGET_DECISION_FORMAT = "rh-budget-decision/1"
LEGACY_LEASE_BASIS = "v1.6.6_lease"
LEGACY_LEASE_WINDOW = timedelta(seconds=5)

Action = Literal["resume", "requeue", "resolve"]


class RunTransitionError(Exception):
    """A refused transition: ``code`` is the API error code, ``status`` the run's current status."""

    def __init__(self, code: str, status: str) -> None:
        super().__init__(_MESSAGES.get(code, code))
        self.code = code
        self.status = status

    @property
    def detail(self) -> dict[str, str]:
        """The body of the 409 answer."""
        return {"code": self.code, "message": str(self), "status": self.status}


class RunNotFoundError(LookupError):
    """The run does not exist (any more) once its lock was requested."""


@dataclass(frozen=True)
class Actor:
    key_id: str = ""  # the authenticated API key or Dashboard account
    claimed_by: str = ""  # a name the client filled in; for information only


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# locks and reads
# ---------------------------------------------------------------------------


async def lock_run(session: AsyncSession, run_id: str) -> AgentRun | None:
    """Lock the run until the transaction ends and load its current row, also over a copy the session already has."""
    return await session.scalar(
        select(AgentRun).where(AgentRun.run_id == run_id).with_for_update().execution_options(populate_existing=True)
    )


async def current_plan(session: AsyncSession, run_id: str) -> ExecutionPlan | None:
    """The run's plan as it is now. Call it with the run lock held; a plan read earlier may be out of date."""
    return await session.scalar(
        select(ExecutionPlan).where(ExecutionPlan.run_id == run_id).execution_options(populate_existing=True)
    )


async def _attempts(session: AsyncSession, run_id: str) -> list[WorkerAttempt]:
    stmt = select(WorkerAttempt).where(WorkerAttempt.run_id == run_id).order_by(WorkerAttempt.id)
    return list((await session.scalars(stmt.execution_options(populate_existing=True))).all())


async def review_hold(session: AsyncSession, run_id: str) -> str | None:
    """v1.6.7 D3: the status the run's reviews ask for, or None when they hold nothing.

    Any undecided review gives ``review_required``; otherwise the latest decision (``decided_at``, then ``id``) counts.
    """
    return (await review_holds(session, [run_id]))[run_id]


async def review_holds(session: AsyncSession, run_ids: Iterable[str]) -> dict[str, str | None]:
    """``review_hold`` of several runs with one query."""
    reviews: dict[str, list[Any]] = {run_id: [] for run_id in run_ids}
    columns = select(
        EvaluationReview.run_id, EvaluationReview.status, EvaluationReview.label, EvaluationReview.decided_at, EvaluationReview.id
    )
    for row in await session.execute(columns.where(EvaluationReview.run_id.in_(list(reviews)))):
        reviews[row.run_id].append(row)
    return {run_id: _hold(rows) for run_id, rows in reviews.items()}


def _hold(rows: list[Any]) -> str | None:
    if any(row.status in ("open", "needs_info") for row in rows):
        return "review_required"
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    latest = max(rows, key=lambda row: (_aware(row.decided_at) if row.decided_at else oldest, row.id), default=None)
    return "rejected" if latest is not None and latest.label == "confirmed_hacking" else None


# ---------------------------------------------------------------------------
# rules
# ---------------------------------------------------------------------------


def allowed_actions(run: AgentRun, attempts: Iterable[WorkerAttempt], *, hold: str | None) -> dict[str, str]:
    """Each action with its refusal code, "" when it is allowed (v1.6.7 D2, D3, D6)."""
    attempts = list(attempts)
    stalled = run.status == "running" and _now() - running_since(run, attempts) > STALLED_AFTER
    dead = any(attempt.status == "dlq" for attempt in attempts)
    held = hold is not None or run.status in HELD_STATUSES
    return {
        "resume": RUN_UNDER_REVIEW if held else "" if stalled or run.status in RESUMABLE_STATUSES else RUN_NOT_RESUMABLE,
        "requeue": RUN_UNDER_REVIEW if held else "" if run.status == "failed" and dead else RUN_NOT_IN_DLQ,
        "resolve": "" if dead else RUN_NOT_IN_DLQ,  # does not make the run execute, so a review does not matter
    }


async def lock_for(session: AsyncSession, run_id: str, action: Action, *, actor: Actor) -> AgentRun:
    """Lock the run and check that ``action`` is allowed now. The caller has checked the tenant and commits.

    A refusal rolls back whatever the transaction held, commits ``run.transition_refused`` alone and raises.
    """
    run = await lock_run(session, run_id)
    if run is None:
        raise RunNotFoundError(run_id)
    hold = await review_hold(session, run_id)
    code = allowed_actions(run, await _attempts(session, run_id), hold=hold)[action]
    if not code:
        return run
    tenant_id, status = run.tenant_id, run.status  # the rollback expires the row
    await session.rollback()
    _add_event(
        session, "run.transition_refused", run_id=run_id, tenant_id=tenant_id, action=action, actor=actor,
        from_status=status, to_status=status, decision="refused", reason=code, code=code,
    )
    await session.commit()
    raise RunTransitionError(code, status)


def add_transition_event(
    session: AsyncSession, event_type: str, *, run: AgentRun, action: Action, actor: Actor, from_status: str, reason: str
) -> None:
    """The governance event of a transition that was made, in the transaction that makes it (v1.6.7 D7)."""
    _add_event(
        session, event_type, run_id=run.run_id, tenant_id=run.tenant_id, action=action, actor=actor,
        from_status=from_status, to_status=run.status, decision="allowed", reason=reason,
    )


def _add_event(
    session: AsyncSession, event_type: str, *, run_id: str, tenant_id: str, action: str, actor: Actor, from_status: str,
    to_status: str, decision: str, reason: str, code: str = "",
) -> None:
    add_governance_event(
        session,
        tenant_id=tenant_id or "default",
        user_id=actor.key_id,
        run_id=run_id,
        event_type=event_type,
        decision=decision,
        reason=reason,
        details={
            "action": action,
            "from_status": from_status,
            "to_status": to_status,
            "code": code,
            "actor": actor.key_id,
            "claimed_by": actor.claimed_by,
        },
    )


async def close_open_attempts(session: AsyncSession, run_id: str, *, dead_letters: bool = True) -> None:
    """End every earlier attempt when new work replaces it (v1.6.7 D28). The caller holds the run lock.

    ``dead_letters=False`` leaves the dead letters open, for a run that goes back to an undecided review (D4)."""
    for attempt in await _attempts(session, run_id):
        if attempt.status == "dlq":
            if dead_letters:
                attempt.status = "requeued"
        elif attempt.status == "running" or attempt.status in RETRY_STATUSES:
            attempt.status = "superseded"


# ---------------------------------------------------------------------------
# executions (v1.6.7 D24-D27)
# ---------------------------------------------------------------------------

_WORKER = Actor(key_id="system")


@dataclass(frozen=True)
class Claim:
    attempt: WorkerAttempt | None  # set: the caller may execute the run
    automatic: bool = False  # started by an automatic retry; a failure does not count for the tool breaker (D39)
    held: bool = False  # the run went back to the status its reviews ask for (D4); the caller commits that


async def claim_run(session: AsyncSession, run_id: str, *, now: datetime) -> Claim:
    """Take a queued run for one execution. The caller commits when ``attempt`` or ``held`` is set, else rolls back.

    A message only wakes the worker: whether the run may execute is decided here, on the locked row (D27).
    """
    run = await lock_run(session, run_id)
    if run is None or run.status != "queued":
        return Claim(None)
    hold = await review_hold(session, run_id)
    if hold is not None:
        apply_hold(run, hold, "Not executed: the post-execution review of this run applies.")
        await close_open_attempts(session, run_id, dead_letters=hold == "rejected")
        _add_event(
            session, "run.review_hold", run_id=run_id, tenant_id=run.tenant_id, action="claim", actor=_WORKER,
            from_status="queued", to_status=hold, decision="held", reason=run.decision_reason,
        )
        return Claim(None, held=True)
    submission = await submission_state(session, run)
    # Without a plan the worker executes nothing and asks for approval, so only an unverified ledger stops the claim.
    if submission == "unverified" or (submission == "undecided" and await current_plan(session, run_id) is not None):
        return Claim(None)
    attempts = await _attempts(session, run_id)
    if retry_window(attempts, now):
        return Claim(None)
    latest = _latest(attempts)
    for attempt in attempts:
        if attempt.status == "retry_scheduled":
            attempt.status = "retry_dispatched"
    claimed = WorkerAttempt(run_id=run_id, attempt_number=len(attempts) + 1, status="running", failure_reason="")
    session.add(claimed)
    run.status = "running"
    await session.flush()
    return Claim(claimed, automatic=latest is not None and latest.status in RETRY_STATUSES)


async def _own_attempt(session: AsyncSession, run_id: str, attempt_id: int) -> tuple[WorkerAttempt | None, bool]:
    """The attempt, and whether no later one exists. The caller holds the run lock."""
    attempts = await _attempts(session, run_id)
    own = next((attempt for attempt in attempts if attempt.id == attempt_id), None)
    return own, own is not None and own is attempts[-1]


async def still_owner(session: AsyncSession, run_id: str, attempt_id: int) -> AgentRun | None:
    """Lock the run and return it while its execution still belongs to ``attempt_id``; None = discard the result."""
    run = await lock_run(session, run_id)
    if run is None or run.status != "running":
        return None
    own, _ = await _own_attempt(session, run_id, attempt_id)
    if own is None or own.status != "running" or await review_hold(session, run_id) is not None:
        return None
    return run


async def add_discard_event(session: AsyncSession, run_id: str, *, tenant_id: str, attempt_id: int, result_status: str) -> None:
    """The only trace of a result that came back after its run went on without it. The caller commits."""
    status = str(await session.scalar(select(AgentRun.status).where(AgentRun.run_id == run_id)) or "")
    add_governance_event(
        session,
        tenant_id=tenant_id or "default",
        user_id=_WORKER.key_id,
        run_id=run_id,
        event_type="run.result_discarded",
        decision="discarded",
        reason="The run no longer belongs to this execution.",
        details={"attempt_id": attempt_id, "result_status": result_status, "run_status": status},
    )


@dataclass(frozen=True)
class SavedResult:
    committed: bool
    run_status: str  # the run's status now
    current: bool  # nothing has happened to the run since this result


async def saved_result(session: AsyncSession, run_id: str, attempt_id: int, *, written: str) -> SavedResult | None:
    """Whether the result of an execution is in the database, after its commit gave no answer; None = cannot be told.

    The lock comes first: the original transaction may still be finishing, and a plain read would miss it. The answer
    rests on facts that stay: a saved result has left ``running``, and one that was replaced later kept its failure
    reason, while an execution that was replaced before it saved anything has none.
    """
    run = await lock_run(session, run_id)
    own, newest = await _own_attempt(session, run_id, attempt_id)
    if run is None or own is None:
        return None
    committed = own.status != "running" and not (own.status == "superseded" and not own.failure_reason)
    return SavedResult(committed, run.status, committed and newest and own.status == written)


# ---------------------------------------------------------------------------
# times
# ---------------------------------------------------------------------------


def _latest(attempts: Iterable[WorkerAttempt], *statuses: str) -> WorkerAttempt | None:
    rows = [attempt for attempt in attempts if not statuses or attempt.status in statuses]
    return max(rows, key=lambda attempt: attempt.id, default=None)


def retry_window(attempts: Iterable[WorkerAttempt], now: datetime) -> Literal["", "early", "expired"]:
    """v1.6.7 D27: whether an automatic retry may start. Only a latest attempt that waits for its retry limits it."""
    latest = _latest(attempts)
    if latest is None or latest.status not in RETRY_STATUSES or latest.next_retry_at is None:
        return ""
    due = _aware(latest.next_retry_at)
    if _aware(now) < due:
        return "early"
    return "expired" if _aware(now) > due + MAX_RETRY_DELAY else ""


def running_since(run: AgentRun, attempts: Iterable[WorkerAttempt]) -> datetime:
    """v1.6.7 D2: when the current execution was claimed. ``updated_at`` moves with every update of the run, so it is
    only used for runs of older releases, which have no ``running`` attempt."""
    claimed = _latest(attempts, "running")
    return _aware(claimed.created_at if claimed is not None else run.updated_at)


def due_since(run: AgentRun, attempts: Iterable[WorkerAttempt]) -> datetime:
    """v1.6.7 D29: since when a queued run should have been executed: when it was queued, or its later retry time."""
    state = dict((run.evaluation_summary or {}).get("run_state") or {})
    try:
        queued = _aware(datetime.fromisoformat(str(state.get("queued_at"))))
    except ValueError:  # queued by an older release
        queued = _aware(run.updated_at)
    latest = _latest(attempts)
    if latest is not None and latest.status in RETRY_STATUSES and latest.next_retry_at is not None:
        return max(queued, _aware(latest.next_retry_at))
    return queued


def queued_state(now: datetime) -> dict[str, str]:
    """``evaluation_summary.run_state`` of a run that enters ``queued``."""
    stamp = _aware(now).isoformat()
    return {"status": "queued", "updated_at": stamp, "queued_at": stamp}


def apply_hold(run: AgentRun, target: str, reason: str) -> None:
    """Return a run to the status its reviews ask for, in every field that shows it (v1.6.7 D4, D9). The caller holds
    the run lock and commits. It only ever makes the run stricter."""
    if target not in HELD_STATUSES:
        raise ValueError(f"not a review status: {target}")
    if run.status == "denied" or (run.status == "rejected" and target != "rejected"):
        raise ValueError(f"a {run.status} run is not returned to {target}")
    now = _now().isoformat()
    run.status = target
    run.requires_human_review = target == "review_required"
    run.decision_reason = reason
    summary = dict(run.evaluation_summary or {})
    summary["run_state"] = {"status": target, "updated_at": now}
    summary["event_timeline"] = [
        *list(summary.get("event_timeline") or []), {"event_type": "run.review_hold", "status": target, "ts": now}
    ]
    run.evaluation_summary = summary
    result = dict(run.result or {})
    if result.get("response"):
        result["response"] = {**result["response"], "status": target, "decision_reason": reason}
    result["evaluation_summary"] = summary
    run.result = result


# ---------------------------------------------------------------------------
# budget decision of the submission (v1.6.7 D40)
# ---------------------------------------------------------------------------


def _own(model: Any, run: AgentRun) -> tuple[Any, Any]:
    return model.run_id == run.run_id, model.tenant_id == run.tenant_id


async def _with_own_rows(session: AsyncSession, runs: Iterable[Any], model: Any, *where: Any) -> set[str]:
    """The IDs of the runs that have such a row in their own tenant."""
    tenants = {run.run_id: run.tenant_id for run in runs}
    if not tenants:
        return set()
    stmt = select(model.run_id, model.tenant_id).where(model.run_id.in_(list(tenants)), *where).distinct()
    return {run_id for run_id, tenant_id in await session.execute(stmt) if tenants[run_id] == tenant_id}


async def _recorded(session: AsyncSession, runs: Iterable[Any]) -> set[str]:
    """The IDs of the runs whose budget decision the platform recorded.

    The payload is read here and not with JSON operators: it holds the client's request, and Postgres refuses to look into
    a ``json`` value with text such as ``\\u0000``."""
    tenants = {run.run_id: run.tenant_id for run in runs}
    if not tenants:
        return set()
    stmt = select(RunCheckpoint.run_id, RunCheckpoint.tenant_id, RunCheckpoint.state_payload).where(RunCheckpoint.run_id.in_(list(tenants)))
    return {
        run_id for run_id, tenant_id, payload in await session.execute(stmt)
        if tenants[run_id] == tenant_id and isinstance((payload or {}).get(BUDGET_DECISION), dict)
    }


async def _leased_by_their_submission(session: AsyncSession, runs: Iterable[Any]) -> set[str]:
    """v1.6.6 took the lease of a submission only after its budget decision was committed. The plan keeps the expiry of
    the latest lease, so it counts when it was taken at the submission and nothing else that takes a lease happened."""
    left = {run.run_id: run for run in runs if "dlq_requeued" not in (run.policy_flags or [])}
    if not left:
        return set()
    lifetime = timedelta(seconds=int(get_settings().finops_token_lease_ttl_seconds))
    leased = {}
    plans = select(ExecutionPlan.run_id, ExecutionPlan.tenant_id, ExecutionPlan.model_route).where(ExecutionPlan.run_id.in_(list(left)))
    for run_id, tenant_id, route in await session.execute(plans):
        run = left[run_id]
        try:
            expires = _aware(datetime.fromisoformat(str(((route or {}).get("token_lease") or {}).get("expires_at"))))
        except ValueError:
            continue
        if tenant_id == run.tenant_id and abs(expires - lifetime - _aware(run.created_at)) <= LEGACY_LEASE_WINDOW:
            leased[run_id] = run
    if not leased:
        return set()
    resumed = await _with_own_rows(session, leased.values(), RunCheckpoint, RunCheckpoint.checkpoint_type == "resume")
    approved = select(ApprovalEvent.run_id).where(ApprovalEvent.run_id.in_(list(leased)), ApprovalEvent.status == "approve_once")
    return set(leased) - resumed - set(await session.scalars(approved))


SubmissionState = Literal["decided", "undecided", "unverified"]


async def submission_states(session: AsyncSession, runs: Iterable[Any]) -> dict[str, SubmissionState]:
    """``submission_state`` of several runs with a fixed number of queries. Uses ``run_id``, ``tenant_id``, ``created_at``
    and ``policy_flags`` of each."""
    runs = list(runs)
    decided = await _recorded(session, runs)
    decided |= await _leased_by_their_submission(session, [run for run in runs if run.run_id not in decided])
    left = [run for run in runs if run.run_id not in decided]
    in_ledger = await _with_own_rows(session, left, UsageEvent) | await _with_own_rows(session, left, CostEvent)
    return {
        run.run_id: "decided" if run.run_id in decided else "unverified" if run.run_id in in_ledger else "undecided"
        for run in runs
    }


async def submission_state(session: AsyncSession, run: AgentRun) -> SubmissionState:
    """Whether the budget decision of the run's submission was made.

    ``decided``: the platform recorded it, or the v1.6.6 lease shows it. ``undecided``: neither, and the tenant's ledger
    has no row of the run. ``unverified``: anything else. Ledger rows never show a decision: API clients can write them.
    """
    return (await submission_states(session, [run]))[run.run_id]


def budget_decision_marker(*, basis: str, decision: str) -> dict[str, dict[str, str]]:
    """The ``state_payload`` entry that records a budget decision."""
    return {BUDGET_DECISION: {"basis": basis, "decision": decision, "version": BUDGET_DECISION_FORMAT}}


async def record_budget_decision(session: AsyncSession, run: AgentRun, *, basis: str, decision: str, created_by: str) -> None:
    """Add a ``budget_decision`` checkpoint to the caller's transaction."""
    session.add(
        RunCheckpoint(
            checkpoint_id=f"ckpt_{uuid4().hex}",
            run_id=run.run_id,
            tenant_id=run.tenant_id,
            trace_id=str(((run.request_payload or {}).get("metadata") or {}).get("trace_id") or ""),
            checkpoint_type=BUDGET_DECISION,
            status=run.status,
            state_payload=budget_decision_marker(basis=basis, decision=decision),
            created_by=created_by,
        )
    )
    await session.flush()


async def keep_legacy_decision(session: AsyncSession, run: AgentRun) -> None:
    """Record the decision of a run that only its v1.6.6 lease shows. Call it before the lease is taken again, which
    overwrites that evidence. Other runs are left as they are."""
    if await _recorded(session, [run]) or not await _leased_by_their_submission(session, [run]):
        return
    gates = await session.scalar(select(ExecutionPlan.approval_gates).where(*_own(ExecutionPlan, run)))
    asked = any(gate.get("gate_type") == "finops_budget_gate" for gate in gates or [])
    decision = "require_approval" if asked else "allow"  # a refused submission never leaves ``denied``
    await record_budget_decision(session, run, basis=LEGACY_LEASE_BASIS, decision=decision, created_by="system")
