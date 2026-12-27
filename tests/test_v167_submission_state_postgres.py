"""v1.6.7 D40, T61: which runs of v1.6.6 had the budget decision of their submission, and the record of it.

``ROWS`` are rows that v1.6.6 itself wrote on Postgres (statuses, times, leases, flags, attempts and ledger steps are
copied, IDs are not). For some of them the submission stopped half-way: before the ledger rows, between those and the
decision, or with ledger rows that an API client had written. ``decided`` needs a record of the platform or the lease
that only a finished submission took; ledger rows alone never count.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.finops import CostEvent, UsageEvent
from app.models.worker_attempt import WorkerAttempt
from app.schemas.audit import ApprovalDecisionRequest
from app.services.audit_log import apply_approval_decision, requeue_dlq_run
from app.services.checkpoint import resume_run_from_checkpoint
from tests import postgres_helpers as pg

pytestmark = pytest.mark.postgres

PLATFORM_ESTIMATES = [("step_1_plan", "estimated"), ("step_2_tools", "estimated"), ("step_3_replay_bundle", "estimated")]
RESUMED_ESTIMATES = [*PLATFORM_ESTIMATES, ("", "estimated")]
RETRIED = [("step_2_tools", "failed_retry"), ("step_3_evaluation", "failed_retry"), ("worker_runtime", "failed_retry")]
WORKED = [("step_2_tools", "actual"), ("step_3_evaluation", "actual"), ("worker_runtime", "actual")]


@dataclass(frozen=True)
class Row:
    state: str  # the expected answer
    status: str
    created_at: str
    lease: tuple[str, str] | None  # status and ``expires_at`` of the plan's token lease
    flags: list[str]
    checkpoints: list[str]
    approvals: list[str]
    attempts: list[str]
    ledger: list[tuple[str, str]]
    gates: list[str]


ROWS = {
    "queued": Row(
        "decided", "queued", "2026-12-25 13:36:57.535623+00:00", ("active", "2026-12-25T15:36:57.761987+00:00"),
        flags=[], checkpoints=["submit"], approvals=[], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "awaiting": Row(
        "decided", "awaiting_approval", "2026-12-25 13:36:58.054203+00:00", ("active", "2026-12-25T15:36:58.269285+00:00"),
        flags=["finops_budget_requires_approval", "finops_burn_rate_warning"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=["finops_budget_gate"],
    ),
    # v1.6.6 never took a lease for a refused submission, so nothing shows its decision; a denied run cannot execute.
    "denied": Row(
        "unverified", "denied", "2026-12-25 13:36:58.554249+00:00", ("released", ""),
        flags=["finops_budget_hard_limit_exceeded", "finops_burn_rate_warning"], checkpoints=["submit"], approvals=[], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "retrying": Row(
        "decided", "queued", "2026-12-25 13:36:58.970885+00:00", ("active", "2026-12-25T15:36:59.147589+00:00"),
        flags=["worker_retry_scheduled"], checkpoints=["submit"], approvals=[], attempts=["retry_scheduled"],
        ledger=PLATFORM_ESTIMATES + RETRIED, gates=[],
    ),
    "dead": Row(
        "decided", "failed", "2026-12-25 13:36:59.625472+00:00", ("settled", "2026-12-25T15:36:59.809185+00:00"),
        flags=["worker_failed"], checkpoints=["submit"], approvals=[], attempts=["dlq"],
        ledger=PLATFORM_ESTIMATES + RETRIED, gates=[],
    ),
    "done": Row(
        "decided", "completed", "2026-12-25 13:37:00.369733+00:00", ("settled", "2026-12-25T15:37:00.548230+00:00"),
        flags=[], checkpoints=["submit"], approvals=[], attempts=["completed"],
        ledger=PLATFORM_ESTIMATES + WORKED, gates=[],
    ),
    "released": Row(
        "decided", "queued", "2026-12-25 13:37:01.084437+00:00", ("released", "2026-12-25T15:37:01.260889+00:00"),
        flags=[], checkpoints=["submit"], approvals=[], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "approved": Row(
        "unverified", "queued", "2026-12-25 13:36:01.638228+00:00", ("active", "2026-12-25T15:37:02.094723+00:00"),
        flags=["finops_budget_requires_approval", "finops_burn_rate_warning"], checkpoints=["submit"], approvals=["pending", "approve_once"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=["finops_budget_gate"],
    ),
    "resumed": Row(
        "unverified", "queued", "2026-12-25 13:37:02.277250+00:00", ("active", "2026-12-25T15:37:02.699018+00:00"),
        flags=[], checkpoints=["submit", "resume"], approvals=[], attempts=[],
        ledger=RESUMED_ESTIMATES, gates=[],
    ),
    "requeued": Row(
        "unverified", "queued", "2026-12-25 13:37:02.953994+00:00", ("active", "2026-12-25T15:37:03.700455+00:00"),
        flags=["dlq_requeued"], checkpoints=["submit"], approvals=[], attempts=["requeued"],
        ledger=PLATFORM_ESTIMATES + RETRIED, gates=[],
    ),
    "stopped": Row(
        "undecided", "awaiting_approval", "2026-12-25 13:37:03.882671+00:00", None,
        flags=["tool_circuit_breaker_open:read_data"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=[], gates=[],
    ),
    "gap": Row(
        "unverified", "awaiting_approval", "2026-12-25 13:37:04.192831+00:00", None,
        flags=["tool_circuit_breaker_open:read_data"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "forged": Row(
        "unverified", "awaiting_approval", "2026-12-25 13:37:04.551760+00:00", None,
        flags=["tool_circuit_breaker_open:read_data"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "forged_resumed": Row(
        "unverified", "queued", "2026-12-25 13:37:05.289383+00:00", ("active", "2026-12-25T15:37:06.063263+00:00"),
        flags=["tool_circuit_breaker_open:read_data"], checkpoints=["submit", "resume"], approvals=["pending"], attempts=[],
        ledger=RESUMED_ESTIMATES, gates=[],
    ),
    "forged_requeued": Row(
        "unverified", "queued", "2026-12-25 13:36:06.317784+00:00", ("active", "2026-12-25T15:37:07.108710+00:00"),
        flags=["tool_circuit_breaker_open:read_data", "dlq_requeued"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),
    "forged_requeued_failed": Row(
        "unverified", "queued", "2026-12-25 13:36:07.296717+00:00", ("active", "2026-12-25T15:37:08.074839+00:00"),
        flags=["worker_retry_scheduled"], checkpoints=["submit"], approvals=["pending"], attempts=["retry_scheduled"],
        ledger=PLATFORM_ESTIMATES + RETRIED, gates=[],
    ),
    "forged_released": Row(
        "unverified", "awaiting_approval", "2026-12-25 13:37:08.565300+00:00", ("released", ""),
        flags=["tool_circuit_breaker_open:read_data"], checkpoints=["submit"], approvals=["pending"], attempts=[],
        ledger=PLATFORM_ESTIMATES, gates=[],
    ),}


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v167_submission") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        yield dsn


def _run(dsn: str, scenario: Callable[..., Awaitable[Any]]) -> Any:
    async def wrapper() -> Any:
        engine = create_async_engine(dsn)
        try:
            return await scenario(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    return pg.run_async(wrapper)


async def store(factory, row: Row, *, ledger_tenant: str = "t1") -> str:
    run_id = f"run_{uuid.uuid4().hex[:16]}"
    ids = {"run_id": run_id, "tenant_id": "t1"}
    async with factory() as session:
        session.add(
            AgentRun(
                **ids, user_id="u", task_type="analysis", prompt="p", goal="g", status=row.status, decision_reason="ok",
                risk_score=0.1, policy_flags=row.flags, evaluation_summary={}, result={},
                request_payload={"tenant_id": "t1", "user_id": "u", "metadata": {"trace_id": "trace_1"}},
                created_at=datetime.fromisoformat(row.created_at),
            )
        )
        await session.flush()
        route: dict[str, Any] = {"model": "deterministic-control-plane"}
        if row.lease is not None:
            status, expires_at = row.lease
            route["token_lease"] = {"lease_id": f"lease_{run_id}", "status": status, **({"expires_at": expires_at} if expires_at else {})}
        session.add(
            ExecutionPlan(
                **ids, plan_id=f"plan_{run_id}", trace_id="trace_1", workflow_id="analysis-basic", workflow_version="1.0.0",
                status="planned", model_route=route, approval_gates=[{"gate_type": gate, "status": "pending"} for gate in row.gates],
            )
        )
        for number, kind in enumerate(row.checkpoints):
            payload = {"request_payload": {"tenant_id": "t1"}, "replay_ready": True}
            session.add(
                RunCheckpoint(**ids, checkpoint_id=f"ckpt_{run_id}_{number}", checkpoint_type=kind, status="queued", state_payload=payload))
        for status in row.approvals:
            session.add(ApprovalEvent(run_id=run_id, status=status))
        for number, status in enumerate(row.attempts, 1):
            session.add(WorkerAttempt(run_id=run_id, attempt_number=number, status=status))
        for number, (step, cost_type) in enumerate(row.ledger):
            usage = {"usage_id": f"usage_{run_id}_{number}", "resource_type": "model", "usage_unit": "input_tokens", "quantity": Decimal("3")}
            session.add(UsageEvent(run_id=run_id, tenant_id=ledger_tenant, step_id=step, **usage))
            session.add(
                CostEvent(
                    run_id=run_id, tenant_id=ledger_tenant, step_id=step, cost_type=cost_type, cost_id=f"cost_{run_id}_{number}",
                    usage_event_id=usage["usage_id"], resource_type="model", quantity=Decimal("3"), metadata_payload={},
                )
            )
        await session.commit()
    return run_id


async def state_of(factory, run_id: str) -> str:
    from app.services.run_transitions import submission_state

    async with factory() as session:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        answer = await submission_state(session, run)
        assert not session.new and not session.dirty
        return answer


async def records(factory, run_id: str) -> list[RunCheckpoint]:
    async with factory() as session:
        where = RunCheckpoint.run_id == run_id, RunCheckpoint.checkpoint_type == "budget_decision"
        return list((await session.scalars(select(RunCheckpoint).where(*where))).all())


def classify(dsn: str, row: Row, **options: Any) -> str:
    async def scenario(factory):
        return await state_of(factory, await store(factory, row, **options))

    return _run(dsn, scenario)


# --- the three answers ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ROWS)
def test_t61_rows_of_v166(migrated_dsn, name):
    assert classify(migrated_dsn, ROWS[name]) == ROWS[name].state


def test_t61_the_rows_cover_every_answer_and_the_misleading_ledger():
    assert {row.state for row in ROWS.values()} == {"decided", "undecided", "unverified"}
    # The same ledger as a finished submission, but nothing else that shows a decision.
    assert ROWS["forged"].ledger == ROWS["queued"].ledger and ROWS["forged"].state == "unverified"


@pytest.mark.parametrize("seconds, state", [(-6, "unverified"), (-5, "decided"), (0, "decided"), (5, "decided"), (6, "unverified")])
def test_t61_the_lease_must_be_taken_at_the_submission(migrated_dsn, seconds, state):
    row = ROWS["queued"]
    expires = datetime.fromisoformat(row.created_at) + timedelta(seconds=7200 + seconds)
    assert classify(migrated_dsn, replace(row, lease=("active", expires.isoformat()))) == state


@pytest.mark.parametrize("change", [
    {"flags": ["dlq_requeued"]}, {"checkpoints": ["submit", "resume"]}, {"approvals": ["pending", "approve_once"]},
    {"lease": ("active", "no time")}, {"lease": ("active", "")}, {"lease": None},
])
def test_t61_a_lease_that_another_action_took_shows_nothing(migrated_dsn, change):
    assert classify(migrated_dsn, replace(ROWS["queued"], **change)) == "unverified"
    assert classify(migrated_dsn, replace(ROWS["queued"], ledger=[], **change)) == "undecided"


def test_t61_a_plan_of_another_tenant_shows_nothing(migrated_dsn):
    async def scenario(factory) -> str:
        run_id = await store(factory, ROWS["queued"])
        async with factory() as session:
            await session.execute(update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(tenant_id="t2"))
            await session.commit()
        return await state_of(factory, run_id)

    assert _run(migrated_dsn, scenario) == "unverified"


def test_t61_ledger_rows_of_another_tenant_do_not_count(migrated_dsn):
    assert classify(migrated_dsn, ROWS["gap"]) == "unverified"
    assert classify(migrated_dsn, ROWS["gap"], ledger_tenant="t2") == "undecided"


@pytest.mark.parametrize("tenant, payload, state", [
    ("t1", None, "decided"), ("t2", None, "unverified"), ("t1", {"budget_decision": "allow"}, "unverified"), ("t1", {}, "unverified"),
])
def test_t61_a_record_counts_in_the_tenant_of_the_run(migrated_dsn, tenant, payload, state):
    from app.services.run_transitions import budget_decision_marker

    stored = budget_decision_marker(basis="submission", decision="allow") if payload is None else payload

    async def scenario(factory):
        run_id = await store(factory, ROWS["forged"])
        async with factory() as session:
            values = {"checkpoint_id": f"ckpt_{run_id}_x", "checkpoint_type": "submit", "status": "queued"}
            session.add(RunCheckpoint(run_id=run_id, tenant_id=tenant, state_payload=stored, **values))
            await session.commit()
        return await state_of(factory, run_id)

    assert _run(migrated_dsn, scenario) == state


# --- the record -------------------------------------------------------------------------------------------------------


async def act(factory, run_id: str, action: str) -> None:
    async with factory() as session:
        if action == "requeue":
            await requeue_dlq_run(session, run_id)
        elif action == "resume":
            run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
            await resume_run_from_checkpoint(
                session, run=run, plan=None, steps=[], resume_reason="again", resume_cursor="worker_queue", created_by="someone")
        else:
            await apply_approval_decision(session, run_id, ApprovalDecisionRequest(decision=action, reviewer="r", reason="ok"))


@pytest.mark.parametrize("name, action, decision", [
    ("queued", "resume", "allow"), ("retrying", "resume", "allow"), ("dead", "resume", "allow"), ("dead", "requeue", "allow"),
    ("awaiting", "approve_once", "require_approval"),
])
def test_t61_the_decision_is_kept_when_the_lease_is_taken_again(migrated_dsn, name, action, decision):
    async def scenario(factory):
        run_id = await store(factory, ROWS[name])
        await act(factory, run_id, action)
        kept, state = await records(factory, run_id), await state_of(factory, run_id)
        await act(factory, run_id, "resume")  # queued now; a second record is not needed
        again = await records(factory, run_id)
        async with factory() as session:  # what the lease alone would show from here on
            await session.execute(delete(RunCheckpoint).where(RunCheckpoint.checkpoint_id == kept[0].checkpoint_id))
            await session.commit()
        return kept, state, len(again), await state_of(factory, run_id)

    (record,), state, count, without = _run(migrated_dsn, scenario)
    marker = record.state_payload["budget_decision"]
    assert (marker["basis"], marker["decision"], record.tenant_id) == ("v1.6.6_lease", decision, "t1")
    assert marker["version"] and record.created_by == "system"
    assert (state, count, without) == ("decided", 1, "unverified")


@pytest.mark.parametrize("name, action", [("awaiting", "deny"), ("awaiting", "request_changes"), ("forged", "approve_once"), ("forged_resumed", "resume")])
def test_t61_no_record_without_evidence_or_without_a_new_lease(migrated_dsn, name, action):
    async def scenario(factory):
        run_id = await store(factory, ROWS[name])
        await act(factory, run_id, action)
        return await records(factory, run_id)

    assert _run(migrated_dsn, scenario) == []


@pytest.mark.parametrize("name, action", [("queued", "resume"), ("dead", "requeue"), ("awaiting", "approve_once")])
def test_t61_the_record_and_the_action_are_one_transaction(migrated_dsn, monkeypatch, name, action):
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no lease")

    monkeypatch.setattr("app.services.finops.acquire_run_budget_lease", broken)

    async def scenario(factory):
        run_id = await store(factory, ROWS[name])
        with pytest.raises(RuntimeError, match="no lease"):
            await act(factory, run_id, action)
        async with factory() as session:
            status = await session.scalar(select(AgentRun.status).where(AgentRun.run_id == run_id))
        return status, await records(factory, run_id), await state_of(factory, run_id)

    assert _run(migrated_dsn, scenario) == (ROWS[name].status, [], "decided")


@pytest.mark.parametrize("basis", ["submission", "v1.6.6_lease", "completed_later", "operator_confirmed"])
def test_t61_recording_adds_one_checkpoint_and_leaves_the_commit_to_the_caller(migrated_dsn, basis):
    from app.services.run_transitions import record_budget_decision

    async def write(session: AsyncSession, run_id: str) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        await record_budget_decision(session, run, basis=basis, decision="allow", created_by="cli")

    async def scenario(factory):
        run_id = await store(factory, ROWS["stopped"])
        async with factory() as session:
            await write(session, run_id)
            await session.rollback()
        before = await records(factory, run_id), await state_of(factory, run_id)
        async with factory() as session:
            await write(session, run_id)
            await session.commit()
        return before, await records(factory, run_id), await state_of(factory, run_id)

    before, (record,), after = _run(migrated_dsn, scenario)
    assert before == ([], "undecided") and after == "decided"
    assert record.state_payload["budget_decision"]["basis"] == basis and record.created_by == "cli" and record.trace_id == "trace_1"
