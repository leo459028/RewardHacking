"""v1.6.7 D14, D15, D27-D29: automatic retries that meet other work, on a real Postgres.

T41 two dispatchers, and runs that change between the selection and the lock; T42 a message before its commit, and
commits that fail after the send; T43 messages that arrive late; T44 a resume and a dispatch. A race counts only when it
happened: one side is held inside its send or before its commit while the other one runs or is seen waiting.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.worker_attempt import WorkerAttempt
from app.services import operations
from app.workers.retry_dispatcher import dispatch_due
from tests import postgres_helpers as pg
from tests.test_v167_run_transitions_postgres import WAIT_LIMIT_SECONDS, migrated_dsn, resume  # noqa: F401 - pytest fixture
from tests.test_v167_worker_fencing import Counting, drive
from tests.test_v167_worker_fencing_postgres import (
    DUE,
    ONE_EXECUTION,
    RESUME,
    add_review,
    aexecute,
    costs,
    ended,
    execute,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    wait_for_any_run_lock,
    work,
)
from tests.test_v167_worker_retry import FakeConsumer, run_the_worker, until

pytestmark = pytest.mark.postgres

TWICE = sorted(ONE_EXECUTION * 2)
BOOM = RuntimeError("boom")


@pytest.fixture(autouse=True)
def _no_other_retries(session_factory):  # noqa: F811
    """The database belongs to the module; retries that an earlier test left do not take part."""
    execute(session_factory, "UPDATE worker_attempts SET status = 'superseded' WHERE status LIKE 'retry%' AND :r = ''", "")


def due_run(client, factory) -> str:
    """A run that has failed, its retry due since a second ago."""
    run_id = submit(client)
    assert work(client, factory, run_id, Counting(BOOM)) == "queued"
    execute(factory, DUE, run_id)
    client.state_store.breaker_failures.clear()  # failures of several runs would open the breaker for the next one
    client.state_store.breakers.clear()
    return run_id


async def set_json(factory, column: str, value: str, run_id: str) -> None:
    async with factory() as session:
        await session.execute(text(f"UPDATE agent_runs SET {column} = CAST(:value AS json) WHERE run_id = :r"), {"value": value, "r": run_id})
        await session.commit()


def dispatch(client, factory, publish: Any = None) -> list[str]:
    publisher = SimpleNamespace(publish=publish) if publish else client.event_publisher
    return pg.run_async(lambda: dispatch_due(factory, publisher))


def sent(client) -> Counter:
    topic = get_settings().kafka_request_topic
    return Counter(item["key"] for item in client.event_publisher.events if item["topic"] == topic)


async def attempts(factory, run_id: str) -> list[str]:
    async with factory() as session:
        stmt = select(WorkerAttempt.status).where(WorkerAttempt.run_id == run_id).order_by(WorkerAttempt.id)
        return list((await session.scalars(stmt)).all())


def failing_commits(factory, count: int) -> Callable[[], AsyncSession]:
    """Sessions whose first ``count`` commits fail and save nothing."""
    left = [count]

    def make() -> AsyncSession:
        session = factory()
        real = session.commit

        async def commit() -> None:
            if left[0]:
                left[0] -= 1
                raise ConnectionError("gone before the commit")
            await real()

        session.commit = commit
        return session

    return make


# --- T41 --------------------------------------------------------------------------------------------------------------


def test_t41_a_second_dispatcher_passes_the_run_that_is_being_sent(client, session_factory):  # noqa: F811
    run_ids = [due_run(client, session_factory) for _ in range(3)]
    before = sent(client)

    async def scenario() -> tuple[list[str], list[str]]:
        inside, go = asyncio.Event(), asyncio.Event()

        async def held(topic: str, key: str, event: Any) -> None:
            inside.set()
            await go.wait()
            await client.event_publisher.publish(topic, key, event)

        first = asyncio.create_task(dispatch_due(session_factory, SimpleNamespace(publish=held)))
        try:
            await asyncio.wait_for(inside.wait(), WAIT_LIMIT_SECONDS)
            second = await asyncio.wait_for(dispatch_due(session_factory, client.event_publisher), WAIT_LIMIT_SECONDS)
            assert not first.done()  # it held its run during the whole second round
        finally:
            go.set()
            result = await asyncio.wait_for(first, WAIT_LIMIT_SECONDS)
        return result, second

    assert pg.run_async(scenario) == (run_ids[:1], run_ids[1:])
    assert sent(client) - before == Counter(run_ids)
    for run_id in run_ids:
        assert work(client, session_factory, run_id) == "completed"
        end = ended(session_factory, run_id)
        assert end.attempts == ["retry_dispatched", "completed"] and end.costs == TWICE


def test_t41_two_dispatchers_and_two_workers_execute_every_retry_once(client, session_factory):  # noqa: F811
    run_ids = [due_run(client, session_factory) for _ in range(12)]
    executor, before = Counting(), sent(client)

    async def one_side(barrier: asyncio.Barrier) -> list[str]:
        await barrier.wait()
        found = await dispatch_due(session_factory, client.event_publisher)
        for run_id in run_ids:  # every worker gets every message
            await drive(client, session_factory, run_id, executor)
        return found

    async def scenario() -> list[list[str]]:
        barrier = asyncio.Barrier(2)
        return await asyncio.wait_for(asyncio.gather(one_side(barrier), one_side(barrier)), 90)

    first, second = pg.run_async(scenario)
    assert sorted(first + second) == sorted(run_ids) and sent(client) - before == Counter(run_ids)
    assert executor.calls == len(run_ids)
    for run_id in run_ids:
        end = ended(session_factory, run_id)
        assert (end.status, end.attempts, end.costs) == ("completed", ["retry_dispatched", "completed"], TWICE)


@pytest.mark.parametrize("change", ["resumed", "executed", "failed again", "review", "status", "gone"])
def test_t41_a_run_that_changed_after_the_selection_is_left_alone(client, session_factory, change):  # noqa: F811
    """Both runs are selected together; the second one changes while the first is being sent."""
    first, second = due_run(client, session_factory), due_run(client, session_factory)
    published: list[str] = []

    async def meanwhile(topic: str, key: str, event: Any) -> None:
        published.append(key)
        if key != first:
            return
        if change == "resumed":
            async with session_factory() as session:
                await resume(second)(session)
                await session.commit()
        elif change in ("executed", "failed again"):
            await drive(client, session_factory, second, Counting(BOOM if change == "failed again" else None))
        elif change == "review":
            await add_review(session_factory, second)
        elif change == "status":
            await aexecute(session_factory, "UPDATE agent_runs SET status = 'awaiting_approval' WHERE run_id = :r", second)
        else:
            await aexecute(session_factory, "DELETE FROM agent_runs WHERE run_id = :r", second)

    assert dispatch(client, session_factory, meanwhile) == [first] and published == [first]
    expected = {
        "resumed": ["superseded"], "executed": ["retry_dispatched", "completed"],
        "failed again": ["retry_dispatched", "retry_scheduled"], "review": ["retry_scheduled"], "gone": ["retry_scheduled"],
        "status": ["retry_scheduled"],
    }
    assert pg.run_async(lambda: attempts(session_factory, second)) == expected[change]


def test_t41_the_worker_sends_and_executes_a_retry_between_its_messages(client, session_factory, monkeypatch):  # noqa: F811
    """``run_worker`` with its dispatcher: the first rounds fail, and the consumer goes on."""
    retried, direct = due_run(client, session_factory), submit(client)
    before, failures = sent(client), [2]

    def flaky() -> AsyncSession:
        if asyncio.current_task().get_name() == "retry-dispatcher" and failures[0]:
            failures[0] -= 1
            raise ConnectionError("no database")
        return session_factory()

    async def dispatched() -> bool:
        return await attempts(session_factory, retried) == ["retry_dispatched"]

    fake = FakeConsumer([{"run_id": direct}], lambda: until(dispatched))
    run_the_worker(monkeypatch, client, flaky, fake)
    assert failures == [0] and fake.left_at_stop == [] and sent(client) - before == Counter([retried])
    assert ended(session_factory, direct).status == "completed"
    assert work(client, session_factory, retried) == "completed"


@pytest.mark.parametrize("escape", [r"\u0000", r"\ud800"], ids=["nul", "lone_surrogate"])
def test_t41_text_that_postgres_json_cannot_convert_stops_nothing(client, session_factory, escape):  # noqa: F811
    """A stored ``json`` value may contain such text; it may stop neither the dispatcher nor the list and its check."""
    odd, fine = due_run(client, session_factory), due_run(client, session_factory)
    lost = submit(client)
    for run_id in (odd, lost):
        for column in ("request_payload", "evaluation_summary", "policy_flags"):
            value = f'["{escape}"]' if column == "policy_flags" else f'{{"metadata": {{"note": "{escape}"}}}}'
            pg.run_async(lambda: set_json(session_factory, column, value, run_id))
        execute(session_factory, "UPDATE agent_runs SET updated_at = now() - interval '9 minutes' WHERE run_id = :r", run_id)
        with pytest.raises(DBAPIError) as refused:
            execute(session_factory, "SELECT request_payload #>> '{metadata,note}' FROM agent_runs WHERE run_id = :r", run_id)
        assert refused.value.orig.sqlstate in {"22P02", "22P05"}  # invalid json text, untranslatable character
    assert dispatch(client, session_factory) == [odd, fine]

    async def found() -> tuple[list[str], str]:
        async with session_factory() as session:
            listed = [item.run_id for item in (await operations.stalled_runs(session, limit=1000)).runs]
            report = await operations.compute_operations_readiness(session, settings=get_settings())
            return listed, next(item.status for item in report.checks if item.check_key == "stalled_runs")

    listed, status = pg.run_async(found)
    assert lost in listed and odd not in listed and status in ("warn", "fail")
    page = client.get("/dashboard/worker")
    assert page.status_code == 200 and f"/dashboard/runs/{lost}" in page.text


# --- T42 --------------------------------------------------------------------------------------------------------------


def test_t42_a_message_that_arrives_before_the_commit_waits_for_it(client, session_factory):  # noqa: F811
    run_id, executor, workers = due_run(client, session_factory), Counting(), []

    async def scenario() -> tuple[list[str], str]:
        async def publish(topic: str, key: str, event: Any) -> None:
            workers.append(asyncio.create_task(drive(client, session_factory, key, executor)))
            await wait_for_any_run_lock(session_factory.kw["bind"], workers[0])
            assert executor.calls == 0

        found = await dispatch_due(session_factory, SimpleNamespace(publish=publish))
        return found, await asyncio.wait_for(workers[0], WAIT_LIMIT_SECONDS)

    assert pg.run_async(scenario) == ([run_id], "completed") and executor.calls == 1
    end = ended(session_factory, run_id)
    assert (end.attempts, end.costs, end.lease) == (["retry_dispatched", "completed"], TWICE, {"settled"})


def test_t42_three_failed_commits_and_a_resume_give_one_execution(client, session_factory):  # noqa: F811
    run_id, executor = due_run(client, session_factory), Counting()
    before, factory = sent(client), failing_commits(session_factory, 3)
    for _ in range(3):
        assert dispatch(client, factory) == []
        assert pg.run_async(lambda: attempts(session_factory, run_id)) == ["retry_scheduled"]
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    assert dispatch(client, session_factory) == []
    assert sent(client) - before == Counter({run_id: 4})
    for _ in range(4):
        assert work(client, session_factory, run_id, executor) == "completed"
    end = ended(session_factory, run_id)
    assert (executor.calls, end.attempts, end.costs) == (1, ["superseded", "completed"], TWICE)


def test_t42_a_retry_that_ran_before_its_dispatch_was_saved_is_not_sent_again(client, session_factory):  # noqa: F811
    run_id, executor = due_run(client, session_factory), Counting()
    assert dispatch(client, failing_commits(session_factory, 1)) == []
    assert work(client, session_factory, run_id, executor) == "completed"
    assert dispatch(client, session_factory) == [] and work(client, session_factory, run_id, executor) == "completed"
    assert executor.calls == 1 and ended(session_factory, run_id).attempts == ["retry_dispatched", "completed"]


# --- T43 --------------------------------------------------------------------------------------------------------------


def test_t43_a_message_of_the_earlier_retry_does_not_start_the_next_one(client, session_factory):  # noqa: F811
    run_id, executor = due_run(client, session_factory), Counting(BOOM)
    assert dispatch(client, session_factory) == [run_id]
    assert work(client, session_factory, run_id, executor) == "queued"
    for _ in range(2):  # the same message again, and once more
        assert work(client, session_factory, run_id, executor) == "queued"
    end = ended(session_factory, run_id)
    assert (executor.calls, end.attempts, end.costs) == (1, ["retry_dispatched", "retry_scheduled"], TWICE)
    assert dispatch(client, session_factory) == []  # not due yet
    execute(session_factory, DUE, run_id)
    assert dispatch(client, session_factory) == [run_id] and work(client, session_factory, run_id) == "completed"
    assert ended(session_factory, run_id).attempts == ["retry_dispatched", "retry_dispatched", "completed"]


@pytest.mark.parametrize("age, runs", [("23 hours 59 minutes", True), ("24 hours 5 seconds", False)])
def test_t43_a_message_that_arrives_after_a_day(client, session_factory, age, runs):  # noqa: F811
    run_id, executor = due_run(client, session_factory), Counting()
    assert dispatch(client, session_factory) == [run_id]
    execute(session_factory, f"UPDATE worker_attempts SET next_retry_at = now() - interval '{age}' WHERE run_id = :r", run_id)
    # As if the run had been queued before that retry time.
    execute(session_factory, """UPDATE agent_runs SET evaluation_summary = jsonb_set(evaluation_summary::jsonb,
        '{run_state,queued_at}', to_jsonb((now() - interval '2 days')::text))::json WHERE run_id = :r""", run_id)
    assert work(client, session_factory, run_id, executor) == ("completed" if runs else "queued")
    assert executor.calls == int(runs) and pg.run_async(lambda: costs(session_factory, run_id)) == (TWICE if runs else ONE_EXECUTION)

    async def listed() -> dict[str, tuple[str, int]]:
        async with session_factory() as session:
            found = await operations.stalled_runs(session, limit=1000)
            return {item.run_id: (item.cause, item.stalled_for.days) for item in found.runs}

    assert pg.run_async(listed).get(run_id) == (None if runs else ("retry_expired", 1))


# --- T44 --------------------------------------------------------------------------------------------------------------


def test_t44_a_resume_waits_for_the_dispatch_and_replaces_it(client, session_factory):  # noqa: F811
    run_id, executor, resumes = due_run(client, session_factory), Counting(), []

    async def resumed() -> None:
        async with session_factory() as session:
            await resume(run_id)(session)
            await session.commit()

    async def scenario() -> list[str]:
        async def publish(topic: str, key: str, event: Any) -> None:
            resumes.append(asyncio.create_task(resumed()))
            await wait_for_any_run_lock(session_factory.kw["bind"], resumes[0])

        found = await dispatch_due(session_factory, SimpleNamespace(publish=publish))
        await asyncio.wait_for(resumes[0], WAIT_LIMIT_SECONDS)
        return found

    assert pg.run_async(scenario) == [run_id]
    assert pg.run_async(lambda: attempts(session_factory, run_id)) == ["superseded"]
    for _ in range(2):  # the message of the retry and that of the resume
        assert work(client, session_factory, run_id, executor) == "completed"
    end = ended(session_factory, run_id)
    assert (executor.calls, end.attempts, end.costs, end.lease) == (1, ["superseded", "completed"], TWICE, {"settled"})


def test_t44_a_dispatch_passes_a_run_that_is_being_resumed(client, session_factory):  # noqa: F811
    run_id, executor, before = due_run(client, session_factory), Counting(), sent(client)

    async def scenario() -> list[str]:
        async with session_factory() as session:
            real: Callable[[], Awaitable[None]] = session.commit
            rounds: list[list[str]] = []

            async def commit() -> None:
                await session.flush()  # the run is locked and changed, and nobody else sees it yet
                rounds.append(await asyncio.wait_for(dispatch_due(session_factory, client.event_publisher), WAIT_LIMIT_SECONDS))
                await real()

            session.commit = commit
            await resume(run_id)(session)
            if not rounds:
                await session.commit()
            assert len(rounds) == 1
            return rounds[0]

    assert pg.run_async(scenario) == [] and dispatch(client, session_factory) == [] and sent(client) == before
    assert work(client, session_factory, run_id, executor) == "completed" and executor.calls == 1
    assert ended(session_factory, run_id).attempts == ["superseded", "completed"]


def test_t44_a_resume_before_the_retry_time_runs_at_once_and_only_once(client, session_factory):  # noqa: F811
    run_id, executor = submit(client), Counting()
    work(client, session_factory, run_id, Counting(BOOM))
    assert dispatch(client, session_factory) == []  # its time has not come
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    assert work(client, session_factory, run_id, executor) == "completed"
    assert dispatch(client, session_factory) == []
    end = ended(session_factory, run_id)
    assert (executor.calls, end.attempts, end.costs) == (1, ["superseded", "completed"], TWICE)


def test_t44_the_message_of_a_retry_that_arrives_after_the_resume(client, session_factory):  # noqa: F811
    run_id, executor = due_run(client, session_factory), Counting()
    assert dispatch(client, session_factory) == [run_id]
    assert client.post(f"/v1/runs/{run_id}/resume", json=RESUME).status_code == 200
    for _ in range(2):
        assert work(client, session_factory, run_id, executor) == "completed"
    end = ended(session_factory, run_id)
    assert (executor.calls, end.status, end.attempts, end.costs) == (1, "completed", ["superseded", "completed"], TWICE)


def test_t44_the_run_row_is_free_again_when_a_send_hangs(client, session_factory, monkeypatch):  # noqa: F811
    from app.workers import retry_dispatcher

    monkeypatch.setattr(retry_dispatcher, "SEND_LIMIT_SECONDS", 0.2)
    run_id = due_run(client, session_factory)

    async def scenario() -> list[str]:
        end, locked = asyncio.Event(), []

        async def hangs(topic: str, key: str, event: Any) -> None:
            async with session_factory() as other:
                stmt = select(AgentRun.id).where(AgentRun.run_id == key).with_for_update(skip_locked=True)
                locked.append(await other.scalar(stmt) is None)
            try:
                await end.wait()
            finally:
                await end.wait()

        try:
            found = await asyncio.wait_for(dispatch_due(session_factory, SimpleNamespace(publish=hangs)), WAIT_LIMIT_SECONDS)
            async with session_factory() as session:
                await session.execute(text("SET LOCAL lock_timeout = '2s'"))
                await session.execute(select(AgentRun.id).where(AgentRun.run_id == run_id).with_for_update())
        finally:
            end.set()
        assert locked == [True]
        return found

    assert pg.run_async(scenario) == [] and dispatch(client, session_factory) == [run_id]
