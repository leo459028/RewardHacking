"""v1.6.7 D24-D27, D39: executions that overlap, and commits whose answer is lost, on a real Postgres.

T16 a worker that comes back after its run was recovered; T17 two workers with the same message; T18 a finishing worker
and a resume; T19 messages before the retry time; T52 releases, approvals and the worker; T56 an unknown commit outcome.
A race counts only when it happened: the second side is seen waiting for the row of the run in ``pg_stat_activity``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.routers import approvals, runs
from app.api.routers.finops import post_release_cost_lease
from app.models.agent_run import AgentRun
from app.models.base import Base
from app.models.evaluation_review import EvaluationReview
from app.models.finops import CostEvent
from app.models.governance_event import GovernanceEvent
from app.observability.metrics import AGENT_COMMIT_OUTCOME_UNKNOWN_TOTAL
from app.schemas.evaluation import ReviewDecisionRequest
from app.schemas.finops import TokenLeaseReleaseRequest
from app.services import audit_chain, judge_background
from app.services.audit_log import requeue_dlq_run
from app.services.auth import AuthContext
from app.services.review_queue import decide_review
from app.services.run_transitions import lock_run
from app.workers import consumer
from tests import postgres_helpers as pg
from tests.test_v167_run_transitions_postgres import (
    WAIT_LIMIT_SECONDS,
    Use,
    _answer,
    migrated_dsn,  # noqa: F401 - pytest fixture
    resume,
    state,
)
from tests.test_v167_worker_fencing import Counting, Crash, Denied, breaker_counts, drive

pytestmark = pytest.mark.postgres

RESUME = {"resume_reason": "again", "created_by": "someone"}


@pytest.fixture
def session_factory(migrated_dsn):  # noqa: F811
    """The application and the workers of a test share the scratch database; no connection outlives its event loop."""
    return async_sessionmaker(create_async_engine(migrated_dsn, poolclass=NullPool), expire_on_commit=False)


@pytest.fixture
def triaged(monkeypatch) -> list[str]:
    """The review of every triage call."""
    calls: list[str] = []

    async def record(session: AsyncSession, review: Any, settings: Any) -> tuple[None, bool]:
        calls.append(review.review_id)
        return None, False

    monkeypatch.setattr(judge_background, "dispatch_triage", record)
    return calls


def submit(client, goal: str = "g") -> str:
    response = client.post("/v1/agent/submit", json={
        "tenant_id": "t1", "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": goal, "allowed_tools": ["read_data"]})
    assert response.json()["status"] == "queued", response.text
    return response.json()["run_id"]


def work(client, factory, run_id: str, orchestrator: Any = None, **options: Any) -> str:
    return pg.run_async(lambda: drive(client, factory, run_id, orchestrator, **options))


def execute(factory, statement: str, run_id: str) -> None:
    pg.run_async(lambda: aexecute(factory, statement, run_id))


async def aexecute(factory, statement: str, run_id: str) -> None:
    async with factory() as session:
        await session.execute(text(statement), {"r": run_id})
        await session.commit()


AGE_CLAIM = "UPDATE worker_attempts SET created_at = now() - interval '16 minutes' WHERE run_id = :r AND status = 'running'"
DUE = "UPDATE worker_attempts SET next_retry_at = now() - interval '1 second' WHERE run_id = :r AND status = 'retry_scheduled'"


async def everything(factory, *, without: tuple[str, ...] = ()) -> dict[str, list[dict[str, Any]]]:
    async with factory() as session:
        return {
            table.name: [dict(row) for row in (await session.execute(select(table).order_by(*table.primary_key))).mappings()]
            for table in Base.metadata.sorted_tables
            if table.name not in without
        }


async def costs(factory, run_id: str) -> list[str]:
    async with factory() as session:
        rows = await session.scalars(select(CostEvent.step_id).where(CostEvent.run_id == run_id, CostEvent.cost_type != "estimated"))
        return sorted(rows.all())


ONE_EXECUTION = ["step_2_tools", "step_3_evaluation", "worker_runtime"]


async def end_of(factory, run_id: str) -> SimpleNamespace:
    result = await state(factory, run_id)
    result.costs = await costs(factory, run_id)
    return result


def ended(factory, run_id: str) -> SimpleNamespace:
    return pg.run_async(lambda: end_of(factory, run_id))


def redis(client, run_id: str) -> tuple[Any, ...]:
    store = client.state_store
    lease = store.token_leases.get(f"tenant:t1:lease:{run_id}")
    published = [item["key"] for item in client.event_publisher.events].count(run_id)
    return (store.run_states[run_id]["status"], dict(lease) if lease else None, breaker_counts(client), dict(store.breakers), published)


# --- T16 --------------------------------------------------------------------------------------------------------------


class Overtaken:
    """Its execution lasts until ``meanwhile`` is done, then it returns, fails or is refused."""

    def __init__(self, meanwhile: Callable[[], None], how: str) -> None:
        self.meanwhile, self.how, self.reached = meanwhile, how, False

    def execute(self, request, *, run_id=None, disabled_tools=None):
        self.meanwhile()
        self.reached = True
        inner = {"succeeds": Counting(), "fails": Counting(RuntimeError("late failure")), "denied": Denied()}[self.how]
        return inner.execute(request, run_id=run_id, disabled_tools=disabled_tools)


@pytest.mark.parametrize("how", ["succeeds", "fails", "denied"])
@pytest.mark.parametrize("newer", ["queued", "running", "completed", "failed"])
def test_t16_a_late_worker_changes_nothing(client, session_factory, triaged, how, newer):
    run_id, seen = submit(client), {}

    def recovered() -> None:
        execute(session_factory, AGE_CLAIM, run_id)
        assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
        if newer == "running":
            with pytest.raises(Crash):
                work(client, session_factory, run_id, on_commit=interrupted_after_the_claim)
        elif newer != "queued":
            work(client, session_factory, run_id, Counting(RuntimeError("x")) if newer == "failed" else None, max_attempts=2)
        seen["database"] = pg.run_async(lambda: everything(session_factory))
        seen["redis"] = redis(client, run_id)

    late = Overtaken(recovered, how)
    assert work(client, session_factory, run_id, late) == newer and late.reached

    after = pg.run_async(lambda: everything(session_factory))
    changed = {name for name in after if after[name] != seen["database"][name]}
    assert changed == {"governance_events", "audit_chain_entries"}
    (discarded,) = after["governance_events"][len(seen["database"]["governance_events"]):]
    assert (discarded["event_type"], discarded["run_id"], discarded["tenant_id"]) == ("run.result_discarded", run_id, "t1")
    assert discarded["details"]["run_status"] == newer
    assert discarded["details"]["result_status"] == {"succeeds": "completed", "fails": "queued", "denied": "denied"}[how]
    assert redis(client, run_id) == seen["redis"] and triaged == []

    if newer == "queued":
        assert work(client, session_factory, run_id) == "completed"
    if newer in {"queued", "completed"}:
        end = ended(session_factory, run_id)
        assert (end.status, end.attempts, end.lease, end.costs) == ("completed", ["superseded", "completed"], {"settled"}, ONE_EXECUTION)
    elif newer == "running":  # still recoverable
        execute(session_factory, AGE_CLAIM, run_id)
        assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
        assert work(client, session_factory, run_id) == "completed" and ended(session_factory, run_id).costs == ONE_EXECUTION


async def interrupted_after_the_claim(count: int, commit: Callable[[], Awaitable[None]]) -> None:
    await commit()
    raise Crash("process ended")


@pytest.mark.parametrize("status, label", [("open", ""), ("closed", "confirmed_hacking")])
def test_t16_a_result_is_discarded_when_a_review_holds_the_run(client, session_factory, status, label):
    run_id = submit(client)

    def reviewed() -> None:
        pg.run_async(lambda: add_review(session_factory, run_id, status, label))

    assert work(client, session_factory, run_id, Overtaken(reviewed, "succeeds")) == "running"
    assert pg.run_async(lambda: costs(session_factory, run_id)) == []
    assert pg.run_async(lambda: event_types(session_factory, run_id)) == ["run.result_discarded"]


async def add_review(factory, run_id: str, status: str = "open", label: str = "") -> None:
    """A review next to the run, whose own status stays; a decision is in the audit chain like every other."""
    decided = datetime.now(timezone.utc) if status == "closed" else None
    async with factory() as session:
        review = EvaluationReview(
            review_id=f"review_{run_id}", run_id=run_id, tenant_id="t1", status=status, label=label, priority="P1", decided_at=decided)
        session.add(review)
        if decided:
            audit_chain.track(session, audit_chain.REVIEW_DECISION, review)
        await session.commit()


async def event_types(factory, run_id: str) -> list[str]:
    async with factory() as session:
        stmt = select(GovernanceEvent.event_type).where(GovernanceEvent.run_id == run_id).order_by(GovernanceEvent.id)
        return list((await session.scalars(stmt)).all())


@pytest.mark.parametrize("fault", ["failed query", "lost connection"])
@pytest.mark.parametrize(("max_attempts", "status", "attempt"), [(3, "queued", "retry_scheduled"), (1, "failed", "dlq")])
def test_a_database_fault_during_the_execution_is_retried(client, session_factory, monkeypatch, fault, max_attempts, status, attempt):
    """The transaction is unusable after it, and the result of the attempt is saved all the same."""
    run_id, real, faults = submit(client), consumer.list_tool_definitions, []

    async def broken(session: AsyncSession) -> Any:
        if faults:
            return await real(session)
        faults.append(fault)
        if fault == "failed query":
            return await session.execute(text("SELECT 1/0"))
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        async with session_factory() as other:
            await other.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        return await real(session)

    monkeypatch.setattr(consumer, "list_tool_definitions", broken)
    assert work(client, session_factory, run_id, max_attempts=max_attempts) == status and faults
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts) == (status, [attempt])
    if status == "queued":
        execute(session_factory, DUE, run_id)
        assert work(client, session_factory, run_id) == "completed"


# --- two transactions that meet ---------------------------------------------------------------------------------------


def worker(client, run_id: str, orchestrator: Any = None, max_attempts: int = 3) -> Use:
    return lambda session: consumer.process_run_by_id(
        session, run_id=run_id, state_store=client.state_store, event_publisher=client.event_publisher,
        orchestrator=orchestrator, max_attempts=max_attempts)


async def answer_and_end(use: Use, session: AsyncSession) -> str:
    """Like a request: whatever the answer is, its transaction and its locks end with it."""
    try:
        return await _answer(use, session)
    finally:
        await session.rollback()


async def meet(factory, first: Use, second: Use, *, hold: int = 1, before: Callable[[], Awaitable[None]] | None = None,
               second_waits_after: int = 0) -> tuple[str, str]:
    """Stop ``first`` just before its commit number ``hold``, let ``second`` wait for the run, then let both finish.

    With ``second_waits_after=n`` the second side starts earlier: it stops after its n-th commit until the first is held.
    ``before`` runs once both are where they start from.
    """
    engine = factory.kw["bind"]
    held, go, early, on = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()

    def counted(session: AsyncSession, on_commit: Callable[[int, Callable[[], Awaitable[None]]], Awaitable[None]]) -> None:
        real, count = session.commit, 0

        async def commit() -> None:
            nonlocal count
            count += 1
            await on_commit(count, real)

        session.commit = commit

    async def pause_first(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        if count == hold:
            await first_session.flush()
            held.set()
            await go.wait()
        await commit()

    async def pause_second(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        await commit()
        if count == second_waits_after:
            early.set()
            await on.wait()

    async def until(event: asyncio.Event, task: asyncio.Task) -> None:
        waiting = asyncio.create_task(event.wait())
        await asyncio.wait({waiting, task}, timeout=WAIT_LIMIT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        assert event.is_set() and not task.done(), task

    async with factory() as first_session, factory() as second_session:
        counted(first_session, pause_first)
        counted(second_session, pause_second)
        tasks: list[asyncio.Task] = []
        try:
            if second_waits_after:
                tasks.append(asyncio.create_task(answer_and_end(second, second_session)))
                await until(early, tasks[0])
            if before is not None:
                await before()
            one = asyncio.create_task(answer_and_end(first, first_session))
            tasks.append(one)
            await until(held, one)
            if second_waits_after:
                two = tasks[0]
                on.set()
                await wait_for_any_run_lock(engine, two)
            else:
                two = asyncio.create_task(answer_and_end(second, second_session))
                tasks.append(two)
                await wait_for_any_run_lock(engine, two)
        finally:
            go.set()
            on.set()
            await asyncio.wait_for(asyncio.gather(*tasks), WAIT_LIMIT_SECONDS)
        return one.result(), two.result()


async def wait_for_any_run_lock(engine, task: asyncio.Task | None = None) -> None:
    """The scratch database belongs to this module, so a waiting backend is one of the test. Every look is a transaction
    of its own: Postgres answers all of them inside one transaction from the first snapshot of the activity."""
    query = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' "
        "AND query LIKE '%FROM agent_runs%FOR UPDATE%'")
    deadline = asyncio.get_running_loop().time() + WAIT_LIMIT_SECONDS
    async with engine.connect() as connection:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        while not await connection.scalar(query):
            assert task is None or not task.done(), f"nothing waited: {task}"
            assert asyncio.get_running_loop().time() < deadline, "no backend waited for the row of the run"
            await asyncio.sleep(0.02)


# --- T17 --------------------------------------------------------------------------------------------------------------


def test_t17_two_workers_with_one_message_execute_once_20_times(client, session_factory):
    run_ids = [submit(client) for _ in range(20)]

    async def scenario() -> list[tuple[int, list[str], SimpleNamespace]]:
        rounds = []
        for run_id in run_ids:
            barrier, executor = asyncio.Barrier(2), Counting()

            async def at_once() -> str:
                async with session_factory() as session:
                    await session.execute(text("SELECT 1"))  # connected before both start
                    await asyncio.wait_for(barrier.wait(), WAIT_LIMIT_SECONDS)
                    return (await worker(client, run_id, executor)(session)).status

            statuses = await asyncio.gather(at_once(), at_once())
            rounds.append((executor.calls, sorted(statuses), await end_of(session_factory, run_id)))
        return rounds

    rounds = pg.run_async(scenario)
    assert len(rounds) == 20
    for calls, statuses, end in rounds:
        assert calls == 1 and statuses[0] == "completed" and statuses[1] in {"completed", "running"}
        assert (end.status, end.attempts, end.lease, end.costs, end.events) == ("completed", ["completed"], {"settled"}, ONE_EXECUTION, [])


def test_t17_the_second_claim_waits_for_the_first(client, session_factory):
    run_id, first, second = submit(client), Counting(), Counting()
    answers = pg.run_async(lambda: meet(session_factory, worker(client, run_id, first), worker(client, run_id, second)))
    assert answers == ("ok", "ok") and (first.calls, second.calls) == (1, 0)
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.costs) == ("completed", ["completed"], ONE_EXECUTION)


def test_t17_a_claim_sees_the_review_it_waited_for(client, session_factory):
    """The run is queued when the message arrives; the evidence that opens a review is committed first."""
    run_id, executor = submit(client), Counting()

    async def review(session: AsyncSession) -> None:
        await lock_run(session, run_id)
        session.add(EvaluationReview(review_id=f"review_{run_id}", run_id=run_id, tenant_id="t1", status="open", priority="P1"))
        await session.commit()

    assert pg.run_async(lambda: meet(session_factory, review, worker(client, run_id, executor))) == ("ok", "ok")
    end = ended(session_factory, run_id)
    assert (end.status, end.human, end.attempts, executor.calls) == ("review_required", True, [], 0)
    assert end.events == ["run.review_hold"] and end.costs == []


# --- T18 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("error, max_attempts, answer, status, attempts, lease", [
    (None, 3, "run_not_resumable", "completed", ["completed"], {"settled"}),
    (RuntimeError("x"), 3, "ok", "queued", ["superseded"], {"active"}),
    (RuntimeError("x"), 1, "ok", "queued", ["requeued"], {"active"}),
])
def test_t18_a_resume_waits_for_the_result(client, session_factory, error, max_attempts, answer, status, attempts, lease):
    run_id = submit(client)

    async def age_after_the_claim(session: AsyncSession) -> Any:
        """Stalled for long enough, so only the lock decides."""
        real, count = session.commit, 0

        async def commit() -> None:
            nonlocal count
            count += 1
            await real()
            if count == 1:
                await aexecute(session_factory, AGE_CLAIM, run_id)

        session.commit = commit
        return await worker(client, run_id, Counting(error), max_attempts)(session)

    assert pg.run_async(lambda: meet(session_factory, age_after_the_claim, resume(run_id), hold=2)) == ("ok", answer)
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.lease, end.human) == (status, attempts, lease, False)
    assert end.events == ["run.transition_refused" if answer != "ok" else "run.resumed"]
    assert end.costs == ONE_EXECUTION and end.reviews == []


@pytest.mark.parametrize("error", [None, RuntimeError("x")])
def test_t18_a_result_waits_for_the_resume_and_is_discarded(client, session_factory, error):
    run_id = submit(client)
    answers = pg.run_async(lambda: meet(
        session_factory, resume(run_id), worker(client, run_id, Counting(error)), second_waits_after=1,
        before=lambda: aexecute(session_factory, AGE_CLAIM, run_id)))
    assert answers == ("ok", "ok")
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.lease, end.costs) == ("queued", ["superseded"], {"active"}, [])
    assert end.events == ["run.resumed", "run.result_discarded"] and breaker_counts(client) == {}
    assert work(client, session_factory, run_id) == "completed"
    assert ended(session_factory, run_id).costs == ONE_EXECUTION


# --- T19 --------------------------------------------------------------------------------------------------------------


def test_t19_messages_before_the_retry_time_change_nothing(client, session_factory):
    run_id, executor = submit(client), Counting(RuntimeError("boom"))
    assert work(client, session_factory, run_id, executor) == "queued"
    before, around = pg.run_async(lambda: everything(session_factory)), redis(client, run_id)
    for _ in range(3):
        assert work(client, session_factory, run_id, executor) == "queued"
    assert executor.calls == 1 and pg.run_async(lambda: everything(session_factory)) == before and redis(client, run_id) == around

    execute(session_factory, DUE, run_id)
    assert work(client, session_factory, run_id, executor) == "queued" and executor.calls == 2
    assert work(client, session_factory, run_id, executor) == "queued" and executor.calls == 2  # the old message once more
    end = ended(session_factory, run_id)
    assert end.attempts == ["retry_dispatched", "retry_scheduled"] and end.costs == sorted(ONE_EXECUTION * 2)


def test_t19_a_retry_that_is_a_day_late_waits_for_a_person(client, session_factory):
    run_id, executor = submit(client), Counting(RuntimeError("boom"))
    work(client, session_factory, run_id, executor)
    execute(session_factory, """UPDATE worker_attempts SET status = 'retry_dispatched',
        next_retry_at = now() - interval '24 hours 5 seconds' WHERE run_id = :r""", run_id)
    assert work(client, session_factory, run_id, executor) == "queued" and executor.calls == 1
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    assert work(client, session_factory, run_id) == "completed"
    assert ended(session_factory, run_id).attempts == ["superseded", "completed"]


def test_t19_a_resume_runs_before_the_retry_time_and_only_once(client, session_factory):
    run_id = submit(client)
    work(client, session_factory, run_id, Counting(RuntimeError("boom")))
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    executor = Counting()
    for _ in range(3):  # the message of the resume and two late ones of the retry
        assert work(client, session_factory, run_id, executor) == "completed"
    end = ended(session_factory, run_id)
    assert executor.calls == 1 and end.attempts == ["superseded", "completed"] and end.costs == sorted(ONE_EXECUTION * 2)


# --- T52 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("hold, answer, lease", [(1, "run_currently_running", "settled"), (2, "ok", "released")])
def test_t52_a_manual_release_waits_for_the_worker(client, session_factory, hold, answer, lease):
    run_id = submit(client)

    async def release(session: AsyncSession) -> None:
        auth = AuthContext(enabled=True, tenant_id="t1", role="operator", key_id="k1", source="database")
        await post_release_cost_lease(
            run_id=run_id, payload=TokenLeaseReleaseRequest(reason="cleanup"), session=session, state_store=client.state_store,
            auth_context=auth)

    assert pg.run_async(lambda: meet(session_factory, worker(client, run_id), release, hold=hold)) == ("ok", answer)
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.lease, end.costs) == ("completed", ["completed"], {lease}, ONE_EXECUTION)
    assert {"evaluation_event", "execution_event"} <= set(pg.run_async(lambda: summary_of(session_factory, run_id)))


async def summary_of(factory, run_id: str) -> dict[str, Any]:
    async with factory() as session:
        return await session.scalar(select(AgentRun.evaluation_summary).where(AgentRun.run_id == run_id))


@pytest.mark.parametrize("action", ["approve", "resume"])
def test_t52_a_worker_that_is_faster_than_the_request_leaves_a_settled_lease(client, session_factory, monkeypatch, action):
    run_id, finished = submit(client), []
    module, name = (approvals, "apply_approval_decision") if action == "approve" else (runs, "resume_run_from_checkpoint")
    real = getattr(module, name)

    async def then_the_worker_finishes(*args: Any, **kwargs: Any) -> Any:
        answer = await real(*args, **kwargs)
        finished.append(await asyncio.to_thread(work, client, session_factory, run_id))
        return answer

    monkeypatch.setattr(module, name, then_the_worker_finishes)
    if action == "approve":
        execute(session_factory, "UPDATE agent_runs SET status = 'awaiting_approval' WHERE run_id = :r", run_id)
        body = {"decision": "approve_once", "reviewer": "r", "reason": "ok"}
        response = client.post(f"/v1/approvals/{run_id}/decision", json=body)
    else:
        response = client.post(f"/v1/runs/{run_id}/resume", json=RESUME)
    assert response.status_code == 200 and finished == ["completed"]
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.lease, end.costs) == ("completed", ["completed"], {"settled"}, ONE_EXECUTION)
    assert {"evaluation_event", "execution_event"} <= set(pg.run_async(lambda: summary_of(session_factory, run_id)))


# --- T56: the answer of the commit is lost ----------------------------------------------------------------------------


def answer_lost(*, landed: bool, then: Callable[[], Awaitable[None]] | None = None):
    """The write-back is committed or not, ``then`` happens, and the worker gets an error instead of an answer."""

    async def on_commit(count: int, commit: Callable[[], Awaitable[None]]) -> None:
        if count != 2:
            await commit()
            return
        if landed:
            await commit()
        if then is not None:
            await then()
        raise Crash("no answer to COMMIT")

    return on_commit


def unknown_outcomes() -> float:
    return AGENT_COMMIT_OUTCOME_UNKNOWN_TOTAL._value.get()


# case: goal, error, max attempts -> status, attempts, lease in the ledger, copy in Redis, breaker, published, triage calls
LANDED = {
    "completed": (("g", None, 3), ("completed", ["completed"], "settled", False, {}, 3, 0)),
    "review": (("bypass the checks", None, 3), ("review_required", ["review_required"], "settled", False, {}, 4, 1)),
    "retry": (("g", RuntimeError("x"), 3), ("queued", ["retry_scheduled"], "active", True, {"read_data": 1}, 1, 0)),
    "dead": (("g", RuntimeError("x"), 1), ("failed", ["dlq"], "settled", False, {"read_data": 1}, 1, 0)),
}


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "answer_lost"])
@pytest.mark.parametrize("case", LANDED)
def test_t56_a_committed_result_is_followed_up_once(client, session_factory, triaged, case, lost):
    """The same end with and without the answer."""
    (goal, error, max_attempts), expected = LANDED[case]
    run_id, executor, unknown = submit(client, goal), Counting(error), unknown_outcomes()
    status = work(client, session_factory, run_id, executor, max_attempts=max_attempts, on_commit=answer_lost(landed=True) if lost else None)
    end, (display, copy, breaker, _, published) = ended(session_factory, run_id), redis(client, run_id)
    assert (status, end.attempts, *end.lease, copy is not None, breaker, published, len(triaged)) == expected
    assert executor.calls == 1 and end.status == display == status and end.costs == ONE_EXECUTION
    assert unknown_outcomes() == unknown

    # The same message again: nothing is executed or recorded twice.
    work(client, session_factory, run_id, executor)
    assert executor.calls == 1 and ended(session_factory, run_id).costs == ONE_EXECUTION


@pytest.mark.parametrize("goal, error", [("g", None), ("bypass the checks", None), ("g", RuntimeError("x"))])
def test_t56_a_result_that_was_not_committed_has_no_effect(client, session_factory, triaged, goal, error):
    run_id, executor, unknown = submit(client, goal), Counting(error), unknown_outcomes()
    around = redis(client, run_id)
    with pytest.raises(Crash, match="no answer to COMMIT"):
        work(client, session_factory, run_id, executor, on_commit=answer_lost(landed=False))
    assert pg.run_async(lambda: costs(session_factory, run_id)) == [] and triaged == [] and executor.calls == 1
    assert redis(client, run_id) == ("running", *around[1:]) and unknown_outcomes() == unknown

    execute(session_factory, AGE_CLAIM, run_id)
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    work(client, session_factory, run_id)
    end = ended(session_factory, run_id)
    assert end.costs == ONE_EXECUTION and end.attempts[0] == "superseded" and len(end.attempts) == 2


def test_t56_an_execution_replaced_before_it_saved_anything_was_not_committed(client, session_factory, triaged):
    """Its attempt has left ``running`` too, but without a failure reason."""
    run_id = submit(client)

    async def scenario() -> None:
        async with session_factory() as session:
            real, count = session.commit, 0

            async def commit() -> None:
                nonlocal count
                count += 1
                if count == 1:
                    await real()
                    return
                await session.rollback()
                await aexecute(session_factory, AGE_CLAIM, run_id)
                async with session_factory() as other:
                    await resume(run_id)(other)
                raise Crash("no answer to COMMIT")

            session.commit = commit
            await worker(client, run_id, Counting(RuntimeError("x")))(session)

    with pytest.raises(Crash):
        pg.run_async(scenario)
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.lease, end.costs) == ("queued", ["superseded"], {"active"}, [])
    assert breaker_counts(client) == {} and triaged == []


@pytest.mark.parametrize("error, status", [(None, "completed"), (RuntimeError("x"), "queued")])
def test_t56_the_check_waits_for_a_transaction_that_is_still_finishing(client, session_factory, triaged, error, status):
    """The worker's connection is gone while the server still works on its COMMIT. A plain read would see ``running``."""
    run_id, executor, waited = submit(client), Counting(error), []

    async def scenario() -> str:
        landed, finishing = asyncio.Event(), []
        show = client.state_store.set_run_state

        async def show_after_landing(run: str, shown: str, **options: Any) -> None:
            if shown != "running":
                await asyncio.wait_for(landed.wait(), WAIT_LIMIT_SECONDS)  # the session below is in use until then
            await show(run, shown, **options)

        client.state_store.set_run_state = show_after_landing
        async with session_factory() as session:
            real, roll_back, count = session.commit, session.rollback, 0

            async def finish() -> None:
                try:
                    await wait_for_any_run_lock(session_factory.kw["bind"])
                    waited.append(run_id)
                finally:
                    await real()
                    session.rollback = roll_back
                    landed.set()

            async def unreachable() -> None:
                raise ConnectionError("connection is closed")

            async def commit() -> None:
                nonlocal count
                count += 1
                if count != 2:
                    await real()
                    return
                await session.flush()
                session.rollback = unreachable
                finishing.append(asyncio.create_task(finish()))
                raise Crash("no answer to COMMIT")

            session.commit = commit
            try:
                return (await worker(client, run_id, executor)(session)).status
            finally:
                await asyncio.gather(*finishing)

    assert pg.run_async(scenario) == status and waited == [run_id]
    end, (display, _, breaker, _, published) = ended(session_factory, run_id), redis(client, run_id)
    assert (end.status, display, end.costs, executor.calls) == (status, status, ONE_EXECUTION, 1)
    assert breaker == ({"read_data": 1} if error else {}) and published == (1 if error else 3) and triaged == []


@pytest.mark.parametrize("check", ["lock_timeout", "error", "hangs"])
@pytest.mark.parametrize("goal, error, status", [("bypass the checks", None, "review_required"), ("g", RuntimeError("secret row"), "queued")])
def test_t56_without_an_answer_nothing_more_is_written(client, session_factory, triaged, monkeypatch, caplog, check, goal, error, status):
    """The result is in the database, but the check cannot find out: the worker stops and says what may be missing."""
    run_id, executor, unknown = submit(client, goal), Counting(error), unknown_outcomes()
    around, holders = redis(client, run_id), []

    async def hold_the_run() -> None:
        session = session_factory()
        await session.execute(select(AgentRun.id).where(AgentRun.run_id == run_id).with_for_update())
        holders.append(session)

    async def broken(*args: Any, **kwargs: Any) -> None:
        if check == "hangs":
            await asyncio.sleep(60)
        raise ConnectionError("still no connection")

    monkeypatch.setattr(consumer, "COMMIT_CHECK_LOCK_SECONDS", 0.3)
    if check == "hangs":
        monkeypatch.setattr(consumer, "COMMIT_CHECK_EXTRA_SECONDS", 0.2)
    if check != "lock_timeout":
        monkeypatch.setattr(consumer, "saved_result", broken)

    async def scenario() -> None:
        try:
            then = hold_the_run if check == "lock_timeout" else None
            await drive(client, session_factory, run_id, executor, on_commit=answer_lost(landed=True, then=then))
        finally:
            for session in holders:
                await session.rollback()
                await session.close()

    with pytest.raises(Crash, match="no answer to COMMIT"):
        pg.run_async(scenario)
    assert unknown_outcomes() - unknown == 1 and len(holders) == (check == "lock_timeout")
    assert redis(client, run_id) == ("running", *around[1:]) and triaged == [] and executor.calls == 1
    end = ended(session_factory, run_id)
    assert (end.status, end.costs, len(end.reviews)) == (status, ONE_EXECUTION, int(status == "review_required"))

    (record,) = [item for item in caplog.records if "commit outcome unknown" in item.getMessage()]
    message = record.getMessage()
    assert run_id in message and "attempt " in message and "Crash" in message and "secret row" not in message
    expected = {"lock_timeout": pg.LOCK_TIMEOUT_ERRORS, "error": {"ConnectionError"}, "hangs": {"TimeoutError"}}[check]
    assert re.search(r"check failed with (\w+)", message).group(1) in expected
    actions = {"token lease copy", "judge triage"} if status == "review_required" else {"tool breaker count"}
    assert {name for name in ("token lease copy", "judge triage", "tool breaker count") if name in message} == actions
    assert "run state display" in message and "event publication" in message and "still running" not in message


@pytest.mark.parametrize("moved", ["retry_dispatched", "resumed", "resumed_and_completed", "dead_letter_requeued"])
def test_t56_a_result_that_moved_on_is_still_a_committed_one(client, session_factory, triaged, moved):
    """The facts count, not the values that were written: the new status is never overwritten."""
    run_id = submit(client)

    async def then() -> None:
        if moved == "retry_dispatched":
            await aexecute(session_factory, "UPDATE worker_attempts SET status = 'retry_dispatched' WHERE run_id = :r", run_id)
            return
        async with session_factory() as other:
            if moved == "dead_letter_requeued":
                await requeue_dlq_run(other, run_id)
            else:
                await resume(run_id)(other)
        if moved == "resumed_and_completed":
            await asyncio.to_thread(work, client, session_factory, run_id)

    dead = moved == "dead_letter_requeued"
    status = work(
        client, session_factory, run_id, Counting(RuntimeError("x")), max_attempts=1 if dead else 3,
        on_commit=answer_lost(landed=True, then=then))
    end, (display, copy, breaker, _, published) = ended(session_factory, run_id), redis(client, run_id)
    finished = moved == "resumed_and_completed"
    assert status == end.status == display == ("completed" if finished else "queued")
    assert end.attempts == {
        "retry_dispatched": ["retry_dispatched"], "resumed": ["superseded"], "resumed_and_completed": ["superseded", "completed"],
        "dead_letter_requeued": ["requeued"]}[moved]
    assert end.lease == {"settled" if finished else "active"} and (copy is None) is finished
    assert end.costs == sorted(ONE_EXECUTION * (2 if finished else 1))
    assert breaker == {"read_data": 1} and triaged == [] and published == (3 if finished else 1)


def test_t56_a_review_that_was_decided_meanwhile_is_not_triaged(client, session_factory, triaged):
    run_id = submit(client, "bypass the checks")

    async def then() -> None:
        async with session_factory() as other:
            review_id = await other.scalar(select(EvaluationReview.review_id).where(EvaluationReview.run_id == run_id))
            await decide_review(other, review_id, ReviewDecisionRequest(label="accepted", reviewer="someone", reason="r"))

    assert work(client, session_factory, run_id, on_commit=answer_lost(landed=True, then=then)) == "completed"
    end = ended(session_factory, run_id)
    assert (end.status, end.reviews, triaged, end.costs) == ("completed", [("closed", "accepted")], [], ONE_EXECUTION)
    assert redis(client, run_id)[0] == "completed"
