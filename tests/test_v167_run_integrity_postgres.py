"""v1.6.7 D9, D26, A24: the restoration next to a person's decision and next to another restoration, on real row locks.

A transaction is held open just before its commit until ``pg_stat_activity`` shows that the other one waits for the row
of the run. When nobody waits, the interleaving did not happen and the test fails. T25 uses the real worker.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.evaluation_review import EvaluationReview
from app.models.governance_event import GovernanceEvent
from app.schemas.evaluation import ReviewDecisionRequest
from app.services import audit_chain, run_integrity
from app.services.review_queue import decide_review
from app.services.run_transitions import lock_run
from tests import postgres_helpers as pg
from tests.test_v167_run_integrity import check_every_combination
from tests.test_v167_run_transitions_postgres import make_run, state
from tests.test_v167_worker_fencing import Counting
from tests.test_v167_worker_fencing_postgres import (
    AGE_CLAIM,
    DUE,
    Overtaken,
    add_review,
    aexecute,
    costs,
    ended,
    everything,
    execute,
    meet,
    redis,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    work,
    worker,
)

pytestmark = pytest.mark.postgres

WAIT_LIMIT_SECONDS = 15
RESTORED = "run.review_state_restored"


@pytest.fixture
def migrated_dsn():
    """A database per test: a preview covers every run in it."""
    with pg.scratch_database("rh_v167_integrity") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        yield dsn


def _run(dsn: str, scenario: Callable[..., Awaitable[Any]]) -> Any:
    async def wrapper() -> Any:
        engine = create_async_engine(dsn)
        try:
            return await scenario(engine, async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    return pg.run_async(wrapper)


class Pause:
    """Stops the first commit of the sessions it is attached to."""

    def __init__(self) -> None:
        self.reached, self.go = asyncio.Event(), asyncio.Event()

    def attach(self, session: AsyncSession) -> AsyncSession:
        commit = session.commit

        async def paused() -> None:
            if not self.reached.is_set():
                await session.flush()
                self.reached.set()
                await self.go.wait()
            await commit()

        session.commit = paused
        return session

    def factory(self, factory: async_sessionmaker) -> Callable[[], Any]:
        @asynccontextmanager
        async def opened():
            async with factory() as session:
                yield self.attach(session)

        return opened


async def _wait_for_a_run_lock(engine, task: asyncio.Task) -> None:
    waiting = text("SELECT query FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock'")
    deadline = asyncio.get_running_loop().time() + WAIT_LIMIT_SECONDS
    async with engine.connect() as connection:
        # Within one transaction the server keeps showing the query texts it returned first.
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while True:
            queries = list((await connection.scalars(waiting)).all())
            if queries:
                assert len(queries) == 1 and "FROM agent_runs" in queries[0] and "FOR UPDATE" in queries[0], queries
                return
            if task.done():
                raise AssertionError(f"the second transaction did not wait: {task.result()}")
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError("nobody waited for the run")
            await asyncio.sleep(0.02)


async def race(engine, factory, first: Callable[[Any], Awaitable[Any]], second: Callable[[Any], Awaitable[Any]]) -> list[Any]:
    """Run ``first`` up to its first commit, let ``second`` wait for the run, then let both finish. Errors are raised."""
    pause = Pause()
    tasks = [asyncio.create_task(first(pause.factory(factory)))]
    pausing = asyncio.create_task(pause.reached.wait())
    try:
        await asyncio.wait({tasks[0], pausing}, timeout=WAIT_LIMIT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
        assert pause.reached.is_set() and not tasks[0].done(), tasks[0]
        tasks.append(asyncio.create_task(second(factory)))
        await _wait_for_a_run_lock(engine, tasks[1])
    finally:
        pausing.cancel()
        pause.go.set()
        answers = await asyncio.wait_for(asyncio.gather(*tasks), WAIT_LIMIT_SECONDS)
    return answers


async def _preview(factory) -> str:
    async with factory() as session:
        return run_integrity.preview_digest(await run_integrity.candidates(session))


def restoring(preview: str) -> Callable[[Any], Awaitable[Any]]:
    return lambda factory: run_integrity.restore(factory, preview)


def deciding(run_id: str, label: str) -> Callable[[Any], Awaitable[Any]]:
    async def use(factory) -> str:
        async with factory() as session:
            await decide_review(session, f"review_{run_id}", ReviewDecisionRequest(label=label, reviewer="reviewer", reason="r"))
        return "decided"

    return use


async def _confirm(factory, run_id: str) -> None:
    async with factory() as session:
        values = {"status": "closed", "label": "confirmed_hacking", "decided_at": audit_chain.utcnow()}
        await session.execute(update(EvaluationReview).where(EvaluationReview.run_id == run_id).values(**values))
        await session.commit()


def test_t20_every_combination_on_postgres(migrated_dsn):
    _run(migrated_dsn, lambda engine, factory: check_every_combination(factory))


# --- T24 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("label, status", [("accepted", "completed"), ("confirmed_hacking", "rejected"), ("needs_info", "review_required")])
def test_t24_a_decision_during_the_restoration_counts(migrated_dsn, label, status):
    """The person holds the run first: the restoration sees the decision and leaves the run to it."""

    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        answers = await race(engine, factory, deciding(run_id, label), restoring(await _preview(factory)))
        return run_id, answers, await state(factory, run_id)

    run_id, (decided, restored), end = _run(migrated_dsn, scenario)
    assert decided == "decided"
    assert restored == {"restored": [], "skipped": [{"run_id": run_id, "reason": "changed_since_preview"}], "unknown": []}
    review = ("needs_info" if label == "needs_info" else "closed", label)
    assert (end.status, end.human, end.reviews) == (status, label == "needs_info", [review])
    assert RESTORED not in end.events


@pytest.mark.parametrize("label, status", [("accepted", "completed"), ("confirmed_hacking", "rejected")])
def test_t24_a_decision_after_the_restoration_counts(migrated_dsn, label, status):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        answers = await race(engine, factory, restoring(await _preview(factory)), deciding(run_id, label))
        return run_id, answers, await state(factory, run_id)

    run_id, (restored, decided), end = _run(migrated_dsn, scenario)
    assert decided == "decided"
    assert restored["skipped"] == []
    assert restored["restored"] == [{"run_id": run_id, "from_status": "completed", "to_status": "review_required"}]
    assert (end.status, end.human, end.reviews) == (status, False, [("closed", label)])
    assert end.events == [RESTORED, "evaluation.review.decided"]


def test_t24_the_same_status_with_another_review_is_skipped(migrated_dsn):
    async def replace(factory) -> str:
        async with factory() as session:
            run = await lock_run(session, "run_replaced")
            old = await session.scalar(select(EvaluationReview).where(EvaluationReview.run_id == run.run_id))
            old.status, old.label, old.decided_at = "closed", "accepted", audit_chain.utcnow()
            session.add(EvaluationReview(review_id="review_new", run_id=run.run_id, tenant_id="t1", status="open", priority="P1"))
            await session.commit()
        return "replaced"

    async def scenario(engine, factory):
        await make_run(factory, "completed", review="open", run_id="run_replaced")
        answers = await race(engine, factory, replace, restoring(await _preview(factory)))
        return answers, await state(factory, "run_replaced")

    (replaced, restored), end = _run(migrated_dsn, scenario)
    assert replaced == "replaced"
    assert restored == {"restored": [], "skipped": [{"run_id": "run_replaced", "reason": "changed_since_preview"}], "unknown": []}
    assert (end.status, end.reviews, end.events) == ("completed", [("closed", "accepted"), ("open", "")], [])


# --- T25: the real worker -----------------------------------------------------------------------------------------------


async def _restore_now(factory) -> dict[str, Any]:
    return await run_integrity.restore(factory, await _preview(factory))


def restoration(answers: list[dict[str, Any]]) -> Callable[[AsyncSession], Awaitable[None]]:
    """The restoration as one side of ``meet``: it reads its preview when it starts and uses the given session."""

    async def use(session: AsyncSession) -> None:
        @asynccontextmanager
        async def opened():
            yield session

        answers.append(await _restore_now(opened))

    return use


def restored_from(run_id: str, status: str, target: str) -> dict[str, Any]:
    row = {"run_id": run_id, "from_status": status, "to_status": target}
    return {"restored": [row], "skipped": [], "unknown": []}


def test_t25_a_running_execution_is_left_alone_until_it_is_stalled(client, session_factory):  # noqa: F811
    run_id, during = submit(client), []

    def meanwhile() -> None:
        pg.run_async(lambda: add_review(session_factory, run_id))
        during.append(pg.run_async(lambda: _restore_now(session_factory)))

    assert work(client, session_factory, run_id, Overtaken(meanwhile, "succeeds")) == "running"
    assert during == [{"restored": [], "skipped": [{"run_id": run_id, "reason": "running"}], "unknown": []}]
    now = pg.run_async(lambda: everything(session_factory))
    assert [row["status"] for row in (*now["agent_runs"], *now["worker_attempts"])] == ["running", "running"]
    assert [row["event_type"] for row in now["governance_events"]] == ["run.result_discarded"]
    assert pg.run_async(lambda: costs(session_factory, run_id)) == []

    execute(session_factory, AGE_CLAIM, run_id)
    assert pg.run_async(lambda: _restore_now(session_factory)) == restored_from(run_id, "running", "review_required")
    end = ended(session_factory, run_id)
    assert (end.status, end.human, end.attempts) == ("review_required", True, ["superseded"])
    assert end.events == ["run.result_discarded", RESTORED]


@pytest.mark.parametrize("how", ["succeeds", "fails", "denied"])
@pytest.mark.parametrize("review, label, target", [("open", "", "review_required"), ("closed", "confirmed_hacking", "rejected")])
def test_t25_the_late_result_of_a_restored_run_is_discarded(client, session_factory, how, review, label, target):  # noqa: F811
    run_id, seen = submit(client), {}

    def meanwhile() -> None:
        pg.run_async(lambda: add_review(session_factory, run_id, review, label))
        execute(session_factory, AGE_CLAIM, run_id)
        seen["answer"] = pg.run_async(lambda: _restore_now(session_factory))
        seen["database"] = pg.run_async(lambda: everything(session_factory))
        seen["redis"] = redis(client, run_id)

    late = Overtaken(meanwhile, how)
    assert work(client, session_factory, run_id, late) == target and late.reached
    assert seen["answer"] == restored_from(run_id, "running", target)
    after = pg.run_async(lambda: everything(session_factory))
    assert {name for name in after if after[name] != seen["database"][name]} == {"governance_events", "audit_chain_entries"}
    end = ended(session_factory, run_id)
    assert (end.status, end.human, end.attempts) == (target, target == "review_required", ["superseded"])
    assert (end.events, end.costs, redis(client, run_id)) == ([RESTORED, "run.result_discarded"], [], seen["redis"])


@pytest.mark.parametrize("how", ["succeeds", "fails"])
def test_t25_a_late_result_is_discarded_after_the_review_accepted_the_restored_run(client, session_factory, how):  # noqa: F811
    """No review holds the run any more: its status and the closed attempt alone stop the old execution."""
    run_id, seen = submit(client), {}

    async def accept() -> None:
        async with session_factory() as session:
            review_id = await session.scalar(select(EvaluationReview.review_id).where(EvaluationReview.run_id == run_id))
            await decide_review(session, review_id, ReviewDecisionRequest(label="accepted", reviewer="reviewer", reason="r"))

    def meanwhile() -> None:
        pg.run_async(lambda: add_review(session_factory, run_id))
        execute(session_factory, AGE_CLAIM, run_id)
        seen["answer"] = pg.run_async(lambda: _restore_now(session_factory))
        pg.run_async(accept)
        seen["database"] = pg.run_async(lambda: everything(session_factory))

    late = Overtaken(meanwhile, how)
    assert work(client, session_factory, run_id, late) == "completed" and late.reached
    assert seen["answer"] == restored_from(run_id, "running", "review_required")
    after = pg.run_async(lambda: everything(session_factory))
    assert {name for name in after if after[name] != seen["database"][name]} == {"governance_events", "audit_chain_entries"}
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.costs, end.events[-1]) == ("completed", ["superseded"], [], "run.result_discarded")


def test_t25_a_result_waits_for_the_restoration_and_is_discarded(client, session_factory):  # noqa: F811
    run_id, executor, answers = submit(client), Counting(), []

    async def stalled_and_reviewed() -> None:
        await add_review(session_factory, run_id)
        await aexecute(session_factory, AGE_CLAIM, run_id)

    pair = restoration(answers), worker(client, run_id, executor)
    met = pg.run_async(lambda: meet(session_factory, *pair, before=stalled_and_reviewed, second_waits_after=1))
    assert met == ("ok", "ok") and executor.calls == 1
    assert answers == [restored_from(run_id, "running", "review_required")]
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.costs) == ("review_required", ["superseded"], [])
    assert end.events == [RESTORED, "run.result_discarded"]


def _with_a_retry(client, factory) -> str:
    """Its first execution failed, its retry is due and a review was opened since."""
    run_id = submit(client)
    assert work(client, factory, run_id, Counting(RuntimeError("x"))) == "queued"
    execute(factory, DUE, run_id)
    pg.run_async(lambda: add_review(factory, run_id))
    assert ended(factory, run_id).attempts == ["retry_scheduled"]
    return run_id


def test_t25_a_scheduled_retry_does_not_execute_after_the_restoration(client, session_factory):  # noqa: F811
    run_id, executor = _with_a_retry(client, session_factory), Counting()
    before = pg.run_async(lambda: costs(session_factory, run_id))
    assert pg.run_async(lambda: _restore_now(session_factory)) == restored_from(run_id, "queued", "review_required")
    assert work(client, session_factory, run_id, executor) == "review_required" and executor.calls == 0
    end = ended(session_factory, run_id)
    assert (end.status, end.attempts, end.events, end.costs) == ("review_required", ["superseded"], [RESTORED], before)


@pytest.mark.parametrize("restoration_first", [True, False])
def test_t25_a_retry_message_and_the_restoration_change_the_run_once(client, session_factory, restoration_first):  # noqa: F811
    run_id, executor, answers = _with_a_retry(client, session_factory), Counting(), []
    pair = [restoration(answers), worker(client, run_id, executor)]
    met = pg.run_async(lambda: meet(session_factory, *(pair if restoration_first else reversed(pair))))
    assert met == ("ok", "ok") and executor.calls == 0
    end = ended(session_factory, run_id)
    assert (end.status, end.human, end.attempts) == ("review_required", True, ["superseded"])
    if restoration_first:
        assert answers == [restored_from(run_id, "queued", "review_required")] and end.events == [RESTORED]
    else:
        skipped = [{"run_id": run_id, "reason": "changed_since_preview"}]
        assert answers == [{"restored": [], "skipped": skipped, "unknown": []}] and end.events == ["run.review_hold"]


# --- T26 --------------------------------------------------------------------------------------------------------------


def test_t26_two_restorations_change_each_run_once(migrated_dsn):
    async def scenario(engine, factory):
        run_ids = [await make_run(factory, status, review="open") for status in ("completed", "failed", "queued", "completed")]
        await _confirm(factory, run_ids[0])
        preview = await _preview(factory)
        answers = await race(engine, factory, restoring(preview), restoring(preview))
        async with factory() as session:
            left = await run_integrity.candidates(session)
            report = await audit_chain.verify(session, get_settings())
            events = (await session.scalars(select(GovernanceEvent.run_id).order_by(GovernanceEvent.run_id))).all()
            timelines = {
                run.run_id: [item["event_type"] for item in run.evaluation_summary["event_timeline"]]
                for run in (await session.scalars(select(AgentRun))).all()
            }
        ends = {run_id: await state(factory, run_id) for run_id in run_ids}
        return run_ids, answers, left, report["status"], list(events), timelines, ends

    run_ids, answers, left, chain, events, timelines, ends = _run(migrated_dsn, scenario)
    changed = [[row["run_id"] for row in answer["restored"]] for answer in answers]
    assert sorted(changed[0] + changed[1]) == sorted(run_ids)  # each exactly once, whoever did it
    for answer, own in zip(answers, changed):
        assert {row["run_id"]: row["reason"] for row in answer["skipped"]} == {
            run_id: "changed_since_preview" for run_id in run_ids if run_id not in own
        }
    assert sorted(run_ids)[0] in changed[0]  # the one both met on
    assert (left, chain, events) == ([], "ok", sorted(run_ids))
    assert timelines == {run_id: ["run.review_hold"] for run_id in run_ids}
    assert [ends[run_id].status for run_id in run_ids] == ["rejected", *["review_required"] * 3]


def test_t26_a_restoration_after_another_one_is_refused(migrated_dsn):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        preview = await _preview(factory)
        first = await run_integrity.restore(factory, preview)
        with pytest.raises(run_integrity.PreviewOutdatedError) as refused:
            await run_integrity.restore(factory, preview)
        return run_id, first, refused.value.code, await state(factory, run_id)

    run_id, first, code, end = _run(migrated_dsn, scenario)
    assert [row["run_id"] for row in first["restored"]] == [run_id] and code == "preview_outdated"
    assert (end.status, end.events) == ("review_required", [RESTORED])


# --- the result of a commit is not known --------------------------------------------------------------------------------


class LostAnswerError(Exception):
    pass


def failing_commit(factory, *, saved: bool, check_fails: bool) -> Callable[[], Any]:
    """The first commit is made (or not) and then raises; with ``check_fails`` no later session can be opened."""
    failed = []

    @asynccontextmanager
    async def opened():
        if failed and check_fails:
            raise ConnectionRefusedError("private detail")
        async with factory() as session:
            commit = session.commit

            async def answer_lost() -> None:
                if failed:
                    return await commit()
                failed.append(1)
                await (commit() if saved else session.rollback())
                raise LostAnswerError("private detail")

            session.commit = answer_lost
            yield session

    return opened


@pytest.mark.parametrize(
    "saved, check_fails, listed, extra",
    [
        (True, False, "restored", {"from_status": "completed", "to_status": "review_required"}),
        (False, False, "skipped", {"reason": "error", "error": "LostAnswerError"}),
        (True, True, "unknown", {"error": "ConnectionRefusedError"}),
        (False, True, "unknown", {"error": "ConnectionRefusedError"}),
    ],
)
def test_an_unknown_commit_result_is_decided_by_the_saved_event(migrated_dsn, saved, check_fails, listed, extra):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        done = await run_integrity.restore(failing_commit(factory, saved=saved, check_fails=check_fails), await _preview(factory))
        return run_id, done, await state(factory, run_id)

    run_id, done, end = _run(migrated_dsn, scenario)
    assert done == {"restored": [], "skipped": [], "unknown": [], listed: [{"run_id": run_id, **extra}]}
    assert (end.status, end.events) == (("review_required", [RESTORED]) if saved else ("completed", []))


def test_an_event_of_an_earlier_restoration_does_not_count(migrated_dsn):
    """The run returned to exactly the state of the preview, so the digest is the same again."""

    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        preview = await _preview(factory)
        assert (await run_integrity.restore(factory, preview))["restored"]
        async with factory() as session:
            await session.execute(update(AgentRun).where(AgentRun.run_id == run_id).values(status="completed"))
            await session.commit()
        assert await _preview(factory) == preview
        return run_id, await run_integrity.restore(failing_commit(factory, saved=False, check_fails=False), preview)

    run_id, done = _run(migrated_dsn, scenario)
    skipped = [{"run_id": run_id, "reason": "error", "error": "LostAnswerError"}]
    assert done == {"restored": [], "skipped": skipped, "unknown": []}


def test_a_lost_connection_during_one_run_does_not_hide_the_others(migrated_dsn, monkeypatch):
    async def scenario(engine, factory):
        run_ids = sorted([await make_run(factory, "completed", review="open") for _ in range(3)])
        lock, ended = run_integrity.lock_run, []

        async def lock_and_lose(session, run_id: str):
            run = await lock(session, run_id)
            if run_id == run_ids[1]:
                pid = await session.scalar(text("SELECT pg_backend_pid()"))
                async with engine.connect() as other:
                    ended.append(await other.scalar(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}))
            return run

        monkeypatch.setattr(run_integrity, "lock_run", lock_and_lose)
        done = await run_integrity.restore(factory, await _preview(factory))
        return run_ids, ended, done, [await state(factory, run_id) for run_id in run_ids]

    run_ids, ended, done, ends = _run(migrated_dsn, scenario)
    assert ended == [True]
    assert [row["run_id"] for row in done["restored"]] == [run_ids[0], run_ids[2]] and done["unknown"] == []
    assert [(row["run_id"], row["reason"]) for row in done["skipped"]] == [(run_ids[1], "error")]
    assert [end.status for end in ends] == ["review_required", "completed", "review_required"]
    assert [end.events for end in ends] == [[RESTORED], [], [RESTORED]]


@pytest.mark.parametrize("in_time", [True, False])
def test_the_check_waits_for_a_commit_that_is_still_ending(migrated_dsn, monkeypatch, in_time):
    """The answer of the commit is lost while its transaction still holds the run."""
    monkeypatch.setattr(run_integrity, "CHECK_LOCK_SECONDS", WAIT_LIMIT_SECONDS if in_time else 1)

    async def scenario(engine, factory):
        run_id = await make_run(factory, "completed", review="open")
        preview, ending = await _preview(factory), factory()
        opened = []

        @asynccontextmanager
        async def session_scope():
            opened.append(1)
            if len(opened) != 2:  # the candidates before it, the check after it
                async with factory() as session:
                    yield session
                return

            async def answer_lost() -> None:
                raise LostAnswerError("private detail")

            commit, ending.commit = ending.commit, answer_lost
            try:
                yield ending  # stays open: the server has not finished with it
            finally:
                ending.commit = commit

        task = asyncio.create_task(run_integrity.restore(session_scope, preview))
        try:
            await _wait_for_a_run_lock(engine, task)
            if in_time:
                await ending.commit()
            done = await asyncio.wait_for(task, WAIT_LIMIT_SECONDS)
            if not in_time:
                await ending.commit()
        finally:
            task.cancel()
            await ending.close()
        return run_id, done, await state(factory, run_id)

    run_id, done, end = _run(migrated_dsn, scenario)
    if in_time:
        assert done == restored_from(run_id, "completed", "review_required")
    else:
        (unknown,) = done.pop("unknown")
        assert done == {"restored": [], "skipped": []}
        assert unknown.pop("error") in pg.LOCK_TIMEOUT_ERRORS and unknown == {"run_id": run_id}
    assert (end.status, end.events) == ("review_required", [RESTORED])
