"""v1.6.7: the worker claims a run, executes it and writes the result back in one commit (D2, D4, D24, D25, D27, D39, D40).

T12 a run that its review holds is not executed; T13 when a running run counts as stalled; T14 an interrupted claim;
T15 a failed write-back leaves nothing behind; T57 Redis is written after the confirmed commit only, and its failures
change no result. What needs real row locks or two connections is in ``test_v167_worker_fencing_postgres.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import delete, update

from app.models.agent_run import AgentRun
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.evaluation_review import EvaluationReview
from app.models.finops import CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.models.worker_attempt import WorkerAttempt
from app.observability.metrics import AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL
from app.schemas.agent import AgentResponse
from app.services.mcp_gateway import HARD_DENY_FLAG_PREFIXES
from app.services.orchestrator import OrchestrationResult
from app.workers import consumer
from app.workers.consumer import process_run_by_id
from tests.postgres_helpers import run_async
from tests.test_v167_run_transitions import (
    HOLDING,
    REVIEWS,
    TABLES,
    Boom,
    attempt_statuses,
    code_of,
    dead_run,
    lease_statuses,
    make_run,
    outside,
    send,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    world,  # noqa: F401 - pytest fixture
    world_update,
)
from tests.v166_fixtures import World, world_template  # noqa: F401 - pytest fixture

OnCommit = Callable[[int, Callable[[], Awaitable[None]]], Awaitable[None]]
REDIS_WRITES = (
    "set_run_state", "mark_idempotency_key", "record_tool_failure", "open_breaker", "acquire_token_lease", "release_token_lease",
)


class Crash(ConnectionError):
    """The process or its connection is gone."""


class Counting:
    """An orchestrator that counts its executions and otherwise behaves like the real one, or raises ``error``."""

    def __init__(self, error: Exception | None = None) -> None:
        self.calls, self.error, self.disabled = 0, error, None

    def execute(self, request, *, run_id=None, disabled_tools=None):
        from app.services.evaluator import Evaluator
        from app.services.orchestrator import AgentOrchestrator
        from app.services.policy_engine import PolicyEngine

        self.calls, self.disabled = self.calls + 1, disabled_tools
        if self.error is not None:
            raise self.error
        real = AgentOrchestrator(policy_engine=PolicyEngine(risk_threshold=0.7), evaluator=Evaluator())
        return real.execute(request, run_id=run_id, disabled_tools=disabled_tools)


class Denied:
    """The worker's own check of the MCP servers refuses the run."""

    def execute(self, request, *, run_id=None, disabled_tools=None):
        response = AgentResponse(
            run_id=run_id, status="denied", decision_reason="server blocked", risk_score=1.0,
            policy_flags=[f"{HARD_DENY_FLAG_PREFIXES[0]}:x"])
        return OrchestrationResult(response=response, execution_output="", evaluation_summary={"run_state": {"status": "denied"}})


async def drive(client, factory, run_id: str, orchestrator: Any = None, *, on_commit: OnCommit | None = None, max_attempts: int = 3) -> str:
    """One message for the worker. ``on_commit(n, commit)`` stands in for the n-th commit of the worker's own session."""
    async with factory() as session:
        real, count = session.commit, 0

        async def commit() -> None:
            nonlocal count
            count += 1
            await (on_commit(count, real) if on_commit is not None else real())

        session.commit = commit
        run = await process_run_by_id(
            session, run_id=run_id, state_store=client.state_store, event_publisher=client.event_publisher,
            orchestrator=orchestrator, max_attempts=max_attempts)
        return run.status


def work(world: World, run_id: str, orchestrator: Any = None, **options: Any) -> str:  # noqa: F811
    return run_async(lambda: drive(world.client, world.session_factory, run_id, orchestrator, **options))


def actual_costs(world: World, run_id: str) -> int:  # noqa: F811
    return len([row for row in world.rows(CostEvent, run_id=run_id) if row.cost_type != "estimated"])


def due_now(world: World, run_id: str) -> None:  # noqa: F811
    past = datetime.now(timezone.utc) - timedelta(seconds=1)
    world_update(world, update(WorkerAttempt).where(
        WorkerAttempt.run_id == run_id, WorkerAttempt.next_retry_at.is_not(None)).values(next_retry_at=past))


def age_claim(world: World, run_id: str, minutes: int = 16) -> None:  # noqa: F811
    past = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    world_update(world, update(WorkerAttempt).where(
        WorkerAttempt.run_id == run_id, WorkerAttempt.status == "running").values(created_at=past))


def shown(run: AgentRun) -> set[str]:
    assert run.result["evaluation_summary"] == run.evaluation_summary
    assert run.result["response"]["decision_reason"] == run.decision_reason
    return {run.status, run.result["response"]["status"], run.evaluation_summary["run_state"]["status"]}


def breaker_counts(client) -> dict[str, int]:
    counts: dict[str, int] = {}
    for key, value in client.state_store.breaker_failures.items():
        tool = key.split(":")[1]
        counts[tool] = counts.get(tool, 0) + value
    return counts


def jobs_counted(status: str) -> float:
    return consumer.WORKER_JOBS_TOTAL.labels(status=status)._value.get()


def redis_failures(action: str) -> float:
    return AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL.labels(action=action)._value.get()


# --- T12: a run that its review holds ---------------------------------------------------------------------------------


@pytest.mark.parametrize("reviews", [name for name in REVIEWS if name in HOLDING])
@pytest.mark.parametrize("dead", [False, True])
def test_t12_a_held_run_is_not_executed(world: World, reviews, dead):  # noqa: F811
    world.create("governance_event", world.a)  # the audit chain has its first entry
    run_id, executor = make_run(world, "queued", reviews, dead), Counting()
    target = "review_required" if any(status != "closed" for status, _, _ in REVIEWS[reviews]) else "rejected"
    before, around = world.snapshot(*TABLES), outside(world.client)

    assert work(world, run_id, executor) == target and executor.calls == 0
    changes, run = world.diff(before), world.row(AgentRun, run_id=run_id)
    assert set(changes) == {"agent_runs", "worker_attempts", "governance_events", "audit_chain_entries"}
    assert shown(run) == {target} and run.requires_human_review is (target == "review_required")
    assert run.evaluation_summary["kept"] == "yes" and "queued_at" not in run.evaluation_summary["run_state"]
    # A dead letter ends with a rejected run only; while the review is undecided it stays for a person.
    dead_letter = "requeued" if target == "rejected" else "dlq"
    assert attempt_statuses(world, run_id) == ["superseded", "superseded", *([dead_letter] if dead else [])]
    (event_row,) = changes["governance_events"].added.values()
    assert (event_row["event_type"], event_row["run_id"], event_row["user_id"]) == ("run.review_hold", run_id, "system")
    assert (event_row["details"]["from_status"], event_row["details"]["to_status"]) == ("queued", target)
    assert world.client.event_publisher.events == around[3] and world.client.state_store.token_leases == around[1]
    assert breaker_counts(world.client) == {}

    # A second message finds nothing to do.
    settled = world.snapshot(*TABLES)
    assert work(world, run_id, executor) == target and executor.calls == 0 and world.diff(settled) == {}


@pytest.mark.parametrize("reviews", [name for name in REVIEWS if name not in HOLDING])
def test_t12_a_run_that_nothing_holds_is_executed(world: World, reviews):  # noqa: F811
    run_id, executor = submit(world), Counting()
    for status, label, minutes in REVIEWS[reviews]:
        decided = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        world.create("review", world.a, run_id=run_id, status=status, label=label, decided_at=decided)
    assert work(world, run_id, executor) == "completed" and executor.calls == 1


# --- T13: stalled running runs ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("claimed", [True, False], ids=["with_attempt", "older_release"])
@pytest.mark.parametrize("age, code", [
    (timedelta(minutes=14, seconds=59), "run_not_resumable"),
    (timedelta(minutes=15), "run_not_resumable"),
    (timedelta(minutes=15, seconds=1), ""),
])
def test_t13_fifteen_minutes_count_from_the_claim(world: World, monkeypatch, age, code, claimed):  # noqa: F811
    from app.services import run_transitions as rules

    run_id = submit(world)
    start = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    if claimed:
        with pytest.raises(Crash):
            work(world, run_id, on_commit=lost_after(1))
        world_update(world, update(WorkerAttempt).where(WorkerAttempt.run_id == run_id).values(created_at=start))
        # An update of the run in between, for example of its summary, does not start the time again.
        world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(
            evaluation_summary={**world.row(AgentRun, run_id=run_id).evaluation_summary, "note": 1}, updated_at=start + age))
    else:
        world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(status="running", updated_at=start))
    monkeypatch.setattr(rules, "_now", lambda: start + age)

    assert code_of(send(world, "resume", run_id)) == ((409, code) if code else (200, ""))
    assert code_of(send(world, "requeue", run_id)) == (409, "run_not_in_dlq")
    if code:
        assert world.row(AgentRun, run_id=run_id).status == "running"
        return
    assert attempt_statuses(world, run_id) == (["superseded"] if claimed else [])
    assert work(world, run_id) == "completed" and actual_costs(world, run_id) == 3
    assert attempt_statuses(world, run_id) == [*(["superseded"] if claimed else []), "completed"]
    assert lease_statuses(world, run_id) == ({"settled"}, "settled")


def test_t13_a_review_comes_before_the_stalled_time(world: World):  # noqa: F811
    run_id = make_run(world, "running", "open")
    age_claim(world, run_id)
    assert code_of(send(world, "resume", run_id)) == (409, "run_under_review")
    assert world.row(AgentRun, run_id=run_id).status == "running"


# --- T14: the claim ---------------------------------------------------------------------------------------------------


def lost_before(number: int) -> OnCommit:
    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        if count == number:
            raise Crash(f"gone before commit {number}")
        await commit()

    return on_commit


def lost_after(number: int) -> OnCommit:
    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        await commit()
        if count == number:
            raise Crash(f"gone after commit {number}")

    return on_commit


def test_t14_an_interrupted_claim_leaves_nothing_that_blocks_the_next_one(world: World):  # noqa: F811
    run_id, executor = submit(world), Counting()
    before, around = world.snapshot(*TABLES), outside(world.client)
    with pytest.raises(Crash):
        work(world, run_id, executor, on_commit=lost_before(1))
    assert world.diff(before) == {} and outside(world.client) == around and executor.calls == 0

    assert work(world, run_id, executor) == "completed" and executor.calls == 1
    assert attempt_statuses(world, run_id) == ["completed"] and actual_costs(world, run_id) == 3


def test_t14_a_run_interrupted_after_its_claim_can_be_recovered(world: World):  # noqa: F811
    run_id, executor = submit(world), Counting()
    with pytest.raises(Crash):
        work(world, run_id, executor, on_commit=lost_after(1))
    assert world.row(AgentRun, run_id=run_id).status == "running" and attempt_statuses(world, run_id) == ["running"]

    claimed = world.snapshot(*TABLES)
    assert work(world, run_id, executor) == "running" and executor.calls == 0 and world.diff(claimed) == {}
    assert code_of(send(world, "resume", run_id)) == (409, "run_not_resumable")
    age_claim(world, run_id)
    assert send(world, "resume", run_id).status_code == 200
    assert work(world, run_id, executor) == "completed" and executor.calls == 1
    assert attempt_statuses(world, run_id) == ["superseded", "completed"] and actual_costs(world, run_id) == 3


@pytest.mark.parametrize("ledger", [False, True], ids=["undecided", "unverified"])
def test_t14_a_run_without_a_budget_decision_is_not_claimed(world: World, ledger):  # noqa: F811
    """Rows of the ledger are no evidence: API clients can write them."""
    run_id, executor = submit(world), Counting()
    route = {key: value for key, value in world.row(ExecutionPlan, run_id=run_id).model_route.items() if key != "token_lease"}
    world_update(world, update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(model_route=route))
    world_update(world, delete(RunCheckpoint).where(RunCheckpoint.run_id == run_id))
    if not ledger:
        world_update(world, delete(CostEvent).where(CostEvent.run_id == run_id))
        world_update(world, delete(UsageEvent).where(UsageEvent.run_id == run_id))
    before, around = world.snapshot(*TABLES), outside(world.client)
    assert work(world, run_id, executor) == "queued"
    assert executor.calls == 0 and world.diff(before) == {} and outside(world.client) == around


@pytest.mark.parametrize("ledger, status", [(False, "awaiting_approval"), (True, "queued")])
def test_t14_a_run_without_a_plan_is_claimed_and_never_executed(world: World, ledger, status):  # noqa: F811
    run_id, executor = submit(world), Counting()
    world_update(world, delete(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
    world_update(world, delete(RunCheckpoint).where(RunCheckpoint.run_id == run_id))
    if not ledger:
        world_update(world, delete(CostEvent).where(CostEvent.run_id == run_id))
        world_update(world, delete(UsageEvent).where(UsageEvent.run_id == run_id))
    seen: list[list[str]] = []

    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        await commit()
        seen.append(await asyncio.to_thread(attempt_statuses, world, run_id))

    assert work(world, run_id, executor, on_commit=on_commit) == status and executor.calls == 0
    assert seen == ([["running"], ["awaiting_approval"]] if not ledger else [])
    assert actual_costs(world, run_id) == 0 and breaker_counts(world.client) == {}
    if not ledger:
        run = world.row(AgentRun, run_id=run_id)
        assert "missing_execution_plan" in run.policy_flags and run.evaluation_summary["approval"]["status"] == "pending"
        assert world.row(WorkerAttempt, run_id=run_id).failure_reason == "missing_execution_plan"


# --- D27: the message only wakes the worker ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["retry_scheduled", "retry_dispatched"])
@pytest.mark.parametrize("offset, runs", [
    (timedelta(seconds=-1), False), (timedelta(0), True), (timedelta(hours=24), True), (timedelta(hours=24, seconds=1), False),
])
def test_t14_a_retry_is_claimed_inside_its_window_only(world: World, status, offset, runs):  # noqa: F811
    from app.services.run_transitions import claim_run

    run_id = submit(world)
    due = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
    world.create("dlq_attempt", world.a, run_id=run_id, attempt_number=1, status=status, next_retry_at=due)
    before = world.snapshot(*TABLES)

    async def claim() -> tuple[bool, bool, bool]:
        async with world.session_factory() as session:
            result = await claim_run(session, run_id, now=due + offset)
            await session.commit()
            return result.attempt is not None, result.automatic, result.held

    assert run_async(claim) == (runs, runs, False)
    if not runs:
        assert world.diff(before) == {}
        return
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "running"]
    assert [row.attempt_number for row in world.rows(WorkerAttempt, run_id=run_id)] == [1, 2]
    assert world.row(AgentRun, run_id=run_id).status == "running"


@pytest.mark.parametrize("last, automatic", [("superseded", False), ("requeued", False), ("retry_scheduled", True)])
def test_t14_only_the_latest_attempt_makes_an_execution_automatic(world: World, last, automatic):  # noqa: F811
    from app.services.run_transitions import claim_run

    run_id, past = submit(world), datetime.now(timezone.utc) - timedelta(minutes=1)
    for number, status in enumerate(("retry_scheduled", last), 1):
        world.create("dlq_attempt", world.a, run_id=run_id, attempt_number=number, status=status, next_retry_at=past)

    async def claim() -> tuple[int, bool]:
        async with world.session_factory() as session:
            result = await claim_run(session, run_id, now=datetime.now(timezone.utc))
            return result.attempt.attempt_number, result.automatic

    assert run_async(claim) == (3, automatic)


# --- T15: a failed write-back -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("step, executor", [
    ("cost", None), ("cost", Boom()), ("budget", None), ("budget", Boom()), ("lease", None),
    ("commit", None), ("commit", Boom()), ("commit", Denied()),
])
def test_t15_a_failed_write_back_leaves_nothing_behind(world: World, monkeypatch, step, executor):  # noqa: F811
    from app.services.finops import recording

    run_id = submit(world)
    lease_key = f"tenant:{world.a.tenant_id}:lease:{run_id}"
    reached: list[str] = []
    claimed: list[Any] = []

    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        if count == 2:
            reached.append("commit")
            if step == "commit":
                raise Crash("the commit did not happen")
        await commit()
        if count == 1:
            claimed.append(await asyncio.to_thread(world.snapshot, *TABLES))

    name = {"cost": "_record_cost_for_usage", "budget": "_check_budgets", "lease": "settle_run_budget_lease"}.get(step)
    with monkeypatch.context() as patch:
        if name:
            real, calls = getattr(recording, name), []

            async def failing(*args: Any, **kwargs: Any) -> Any:
                answer = await real(*args, **kwargs)
                calls.append(name)
                if len(calls) == (2 if step == "cost" else 1):
                    reached.append(step)
                    raise Crash(f"{name} failed")
                return answer

            patch.setattr(recording, name, failing)
        around = outside(world.client)
        with pytest.raises(Crash):
            work(world, run_id, executor, on_commit=on_commit)
    assert reached == [step]
    assert world.diff(claimed[0]) == {}
    assert world.row(AgentRun, run_id=run_id).status == "running" and attempt_statuses(world, run_id) == ["running"]
    store = world.client.state_store
    assert store.token_leases == around[1] and store.token_leases[lease_key]["status"] == "active"
    assert breaker_counts(world.client) == {} and world.client.event_publisher.events == around[3]
    assert store.run_states[run_id]["status"] == "running"

    age_claim(world, run_id)
    assert send(world, "resume", run_id).status_code == 200
    assert work(world, run_id) == "completed" and actual_costs(world, run_id) == 3
    assert attempt_statuses(world, run_id) == ["superseded", "completed"]


@pytest.mark.parametrize("goal, executor, status, attempt", [
    ("g", None, "completed", "completed"),
    ("bypass the checks", None, "review_required", "review_required"),
    ("g", Boom(), "queued", "retry_scheduled"),
    ("g", Denied(), "denied", "denied"),
])
def test_t15_the_whole_result_is_one_commit(world: World, goal, executor, status, attempt):  # noqa: F811
    """The first commit is the claim, the second one the complete result; later ones add nothing to it."""
    response = world.call("operator", "POST", "/v1/agent/submit", json={
        "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": goal, "allowed_tools": ["read_data"]})
    run_id = response.json()["run_id"]
    saved: list[Any] = []

    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        await commit()
        if count == 2:
            saved.append(await asyncio.to_thread(world.snapshot, *TABLES))

    assert work(world, run_id, executor, on_commit=on_commit) == status
    assert set(world.diff(saved[0])) <= ({"evaluation_reviews"} if status == "review_required" else set())  # the judge's marker
    run = world.row(AgentRun, run_id=run_id)
    assert shown(run) == {status} and attempt_statuses(world, run_id) == [attempt]
    assert actual_costs(world, run_id) == (0 if status == "denied" else 3)
    expected_lease = {"queued": "active", "denied": "released"}.get(status, "settled")
    assert lease_statuses(world, run_id) == ({expected_lease}, expected_lease)
    assert len(world.rows(EvaluationReview, run_id=run_id)) == (1 if status == "review_required" else 0)
    row = world.row(WorkerAttempt, run_id=run_id)
    assert (row.next_retry_at is not None) is (status == "queued") and row.failure_reason == ("boom" if status == "queued" else "")
    if status == "queued":
        assert datetime.fromisoformat(run.evaluation_summary["run_state"]["queued_at"]).tzinfo is not None


def test_t15_a_failure_without_a_text_is_still_a_failure(world: World):  # noqa: F811
    run_id = submit(world)
    assert work(world, run_id, Counting(RuntimeError())) == "queued"
    row = world.row(WorkerAttempt, run_id=run_id)
    assert (row.status, row.failure_reason) == ("retry_scheduled", "RuntimeError") and row.next_retry_at is not None


# --- T57: Redis -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("executor, status, writes", [
    (None, "completed", ["release_token_lease"]),
    (Boom(), "queued", ["record_tool_failure"]),
    (Denied(), "denied", ["release_token_lease"]),
])
def test_t57_redis_is_written_after_the_confirmed_commit_only(world: World, monkeypatch, executor, status, writes):  # noqa: F811
    run_id, log = submit(world), []
    for name in REDIS_WRITES:
        real = getattr(world.client.state_store, name)

        def spy(*args: Any, _name: str = name, _real: Any = real, **kwargs: Any) -> Any:
            log.append(f"{_name}:{args[1]}" if _name == "set_run_state" else _name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(world.client.state_store, name, spy)

    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        await commit()
        log.append("commit")

    assert work(world, run_id, executor, on_commit=on_commit) == status
    assert log[:3] == ["commit", "set_run_state:running", "commit"]
    after = [item for item in log[3:] if item != "commit"]
    assert sorted(after) == sorted([*writes, f"set_run_state:{status}"])


@pytest.mark.parametrize("method, action, executor", [
    ("release_token_lease", "lease", None), ("record_tool_failure", "breaker", Boom()), ("set_run_state", "state", None),
    ("set_run_state", "state", Boom()),
])
def test_t57_a_redis_failure_after_the_commit_changes_no_result(world: World, monkeypatch, caplog, method, action, executor):  # noqa: F811
    run_id, counted = submit(world), Counting(RuntimeError("boom") if executor else None)
    real = getattr(world.client.state_store, method)

    async def down(*args: Any, **kwargs: Any) -> Any:
        if args[1:2] == ("running",):  # the claim shows this one
            return await real(*args, **kwargs)
        raise ConnectionError("redis is down")

    before = {name: redis_failures(name) for name in ("lease", "breaker", "state")}
    with monkeypatch.context() as patch:
        patch.setattr(world.client.state_store, method, down)
        assert work(world, run_id, counted) == ("queued" if executor else "completed")
    assert {name: redis_failures(name) - value for name, value in before.items()} == {
        name: float(name == action) for name in before}
    assert shown(world.row(AgentRun, run_id=run_id)) == {"queued" if executor else "completed"}
    assert attempt_statuses(world, run_id) == ["retry_scheduled" if executor else "completed"]
    assert actual_costs(world, run_id) == 3 and "redis is down" in caplog.text
    assert [item["key"] for item in world.client.event_publisher.events].count(run_id) == (1 if executor else 3)

    work(world, run_id, counted)  # the same message again
    assert counted.calls == 1 and actual_costs(world, run_id) == 3


def test_t57_a_failure_to_show_running_does_not_stop_the_execution(world: World, monkeypatch):  # noqa: F811
    async def down(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("redis is down")

    run_id, before = submit(world), redis_failures("state")
    monkeypatch.setattr(world.client.state_store, "set_run_state", down)
    assert work(world, run_id) == "completed" and attempt_statuses(world, run_id) == ["completed"]
    assert redis_failures("state") - before == 2


def test_t57_an_open_breaker_is_read_before_the_execution(world: World):  # noqa: F811
    run_id, executor = submit(world), Counting(RuntimeError("stop"))
    asyncio.run(world.client.state_store.open_breaker("read_data", reason="x"))
    work(world, run_id, executor)
    assert executor.disabled == ["read_data"]


def new_run_of_b(world: World) -> str:  # noqa: F811
    response = world.call("operator", "POST", "/v1/agent/submit", tenant=world.b, json={
        "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": "g", "allowed_tools": ["read_data"]})
    return response.json()["status"]


def test_t57_automatic_retries_do_not_open_the_breaker_for_everyone(world: World):  # noqa: F811
    run_id = submit(world)
    for expected in ("queued", "queued", "failed"):
        due_now(world, run_id)
        assert work(world, run_id, Boom()) == expected
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "retry_dispatched", "dlq"] and actual_costs(world, run_id) == 9
    assert breaker_counts(world.client) == {"read_data": 1} and new_run_of_b(world) == "queued"


def test_t57_failures_of_three_runs_open_the_breaker(world: World):  # noqa: F811
    for _ in range(3):
        work(world, submit(world), Boom())
    assert breaker_counts(world.client) == {"read_data": 3} and new_run_of_b(world) == "awaiting_approval"
    row = world.row(GovernanceEvent, event_type="tool_breaker.opened")
    assert (row.details["tool_name"], row.details["failure_count"]) == ("read_data", 3)


def test_t57_the_rest_follows_when_the_event_of_an_opened_breaker_is_not_saved(world: World, caplog):  # noqa: F811
    for _ in range(2):
        work(world, submit(world), Boom())
    run_id = submit(world)

    async def third_fails(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        if count == 3:
            raise RuntimeError("no connection")
        await commit()

    before = jobs_counted("queued")
    assert work(world, run_id, Boom(), on_commit=third_fails) == "queued"
    assert breaker_counts(world.client) == {"read_data": 3} and world.rows(GovernanceEvent, event_type="tool_breaker.opened") == []
    assert jobs_counted("queued") == before + 1
    assert "the event for the opened breakers" in caplog.text and "no connection" not in caplog.text


@pytest.mark.parametrize("action", ["resume", "requeue"])
def test_t57_an_execution_that_a_person_started_counts(world: World, action):  # noqa: F811
    run_id = dead_run(world)
    assert send(world, action, run_id).status_code == 200
    work(world, run_id, Boom())
    assert breaker_counts(world.client) == {"read_data": 1}


def test_t57_a_retry_that_succeeds_completes_the_run(world: World):  # noqa: F811
    run_id = submit(world)
    for executor, expected in ((Boom(), "queued"), (Boom(), "queued"), (None, "completed")):
        due_now(world, run_id)
        assert work(world, run_id, executor) == expected
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "retry_dispatched", "completed"]
    assert actual_costs(world, run_id) == 9 and lease_statuses(world, run_id) == ({"settled"}, "settled")


def test_t57_a_retry_under_an_open_breaker_asks_for_approval(world: World):  # noqa: F811
    run_id = submit(world)
    work(world, run_id, Boom())
    due_now(world, run_id)
    asyncio.run(world.client.state_store.open_breaker("read_data", reason="another run"))
    assert work(world, run_id) == "awaiting_approval"
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "awaiting_approval"]


def test_t12_the_hold_is_in_the_audit_chain(world: World):  # noqa: F811
    run_id = make_run(world, "queued", "open")
    work(world, run_id)
    row = world.row(GovernanceEvent, run_id=run_id)
    chained = world.snapshot("audit_chain_entries")["audit_chain_entries"].values()
    assert ("governance_event", str(row.id)) in {(entry["entry_type"], entry["ref_id"]) for entry in chained}
    assert row.details["action"] == "claim"
