"""v1.6.7: automatic retries are dispatched, and runs that nothing moves any more are listed (D14, D15, D27, D29, D39).

T36 a run that fails is retried until it succeeds or is dead-lettered; T37 the retry time and its 24 hours; T38 a failed
or hanging send and a failing round; T39 which retry of which run is sent, and in what order; T40 the list of stalled
runs and its Operations check; T59 retries and the tool breaker. Races are in ``test_v167_worker_retry_postgres.py``.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from aiokafka.errors import MessageSizeTooLargeError
from sqlalchemy import delete, insert, select, update
from sqlalchemy import event as sa_event
from sqlalchemy.engine import Engine

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.evaluation_review import EvaluationReview
from app.models.finops import CostEvent, UsageEvent
from app.models.worker_attempt import WorkerAttempt
from app.observability.metrics import AGENT_RETRY_DISPATCHES_TOTAL
from app.services import operations
from app.services.run_transitions import budget_decision_marker
from app.workers import consumer, retry_dispatcher
from app.workers.retry_dispatcher import dispatch_due
from tests.postgres_helpers import run_async
from tests.test_v167_run_transitions import (
    TABLES,
    Boom,
    attempt_statuses,
    lease_statuses,
    send,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    world,  # noqa: F401 - pytest fixture
    world_update,
)
from tests.test_v167_worker_fencing import (
    Counting,
    Crash,
    actual_costs,
    age_claim,
    breaker_counts,
    due_now,
    lost_after,
    lost_before,
    new_run_of_b,
    work,
)
from tests.v166_fixtures import World, world_template  # noqa: F401 - pytest fixture

START = datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)
SECOND, DAY = timedelta(seconds=1), timedelta(hours=24)


def dispatch(world: World, *, now: datetime | None = None, publisher: Any = None) -> list[str]:  # noqa: F811
    return run_async(lambda: dispatch_due(world.session_factory, publisher or world.client.event_publisher, now=now))


def messages(world: World) -> list[str]:  # noqa: F811
    """The runs of all messages to the workers so far."""
    topic = get_settings().kafka_request_topic
    return [item["key"] for item in world.client.event_publisher.events if item["topic"] == topic]


def dispatches(result: str) -> float:
    return AGENT_RETRY_DISPATCHES_TOTAL.labels(result=result)._value.get()


def waiting(world: World, count: int = 1, *, prefix: str = "run_w", due: Any = START, status: str = "queued",  # noqa: F811
            attempts: tuple[str, ...] = ("retry_scheduled",), review: str = "", decided: bool = True, ledger: bool = False) -> list[str]:
    """Runs with these attempts, the last one due at ``due`` (a time, or a function of the run's number)."""
    run_ids = [f"{prefix}{number:03d}" for number in range(count)]
    tenant = world.a.tenant_id

    async def go() -> None:
        async with world.session_factory() as session:
            for number, run_id in enumerate(run_ids):
                session.add(AgentRun(
                    run_id=run_id, tenant_id=tenant, user_id="u", task_type="analysis", prompt="p", goal="g", status=status,
                    decision_reason="ok", request_payload={"goal": run_id}, evaluation_summary={"run_state": {"status": status}}))
                if decided:
                    session.add(RunCheckpoint(
                        checkpoint_id=f"ckpt_{run_id}", run_id=run_id, tenant_id=tenant, trace_id="t", checkpoint_type="submit",
                        status=status, state_payload=budget_decision_marker(basis="submission", decision="allow"), created_by="x"))
                if review:
                    session.add(EvaluationReview(
                        review_id=f"review_{run_id}", run_id=run_id, tenant_id=tenant, status=review, priority="P1",
                        label="confirmed_hacking" if review == "closed" else "", decided_at=START if review == "closed" else None))
                for position, attempt in enumerate(attempts, start=1):
                    session.add(WorkerAttempt(
                        run_id=run_id, attempt_number=position, status=attempt, failure_reason="x",
                        next_retry_at=due(number) if callable(due) else due))
                    await session.flush()
            await session.commit()

    asyncio.run(go())
    if ledger:
        for run_id in run_ids:
            world.create("cost_event", world.a, run_id=run_id)
    return run_ids


# --- T36: until the end -----------------------------------------------------------------------------------------------


def retry_round(world: World, run_id: str, orchestrator: Any) -> str:  # noqa: F811
    """The retry time comes, the dispatcher sends one message, and the worker gets it."""
    assert dispatch(world) == []  # not yet
    due_now(world, run_id)
    sent = len(messages(world))
    assert dispatch(world) == [run_id] and messages(world)[sent:] == [run_id]
    assert attempt_statuses(world, run_id)[-1] == "retry_dispatched"
    assert dispatch(world) == []  # the same retry is not sent again
    return work(world, run_id, orchestrator)


def test_t36_a_run_that_fails_twice_completes_without_a_person(world: World):  # noqa: F811
    run_id = submit(world)
    assert work(world, run_id, Boom()) == "queued"
    assert retry_round(world, run_id, Boom()) == "queued"
    assert retry_round(world, run_id, None) == "completed"
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "retry_dispatched", "completed"]
    assert actual_costs(world, run_id) == 9 and lease_statuses(world, run_id) == ({"settled"}, "settled")
    assert dispatch(world, now=datetime.now(timezone.utc) + timedelta(hours=1)) == []


def test_t36_a_run_that_fails_three_times_is_dead_lettered(world: World):  # noqa: F811
    run_id = submit(world)
    assert work(world, run_id, Boom()) == "queued"
    assert [retry_round(world, run_id, Boom()) for _ in range(2)] == ["queued", "failed"]
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "retry_dispatched", "dlq"] and actual_costs(world, run_id) == 9
    assert dispatch(world, now=datetime.now(timezone.utc) + timedelta(hours=1)) == []


def test_t36_the_message_is_the_one_every_other_dispatch_sends(world: World):  # noqa: F811
    (run_id,) = waiting(world)
    assert dispatch(world, now=START) == [run_id]
    (message,) = world.client.event_publisher.events
    event = message["event"]
    assert (message["topic"], message["key"]) == (get_settings().kafka_request_topic, run_id)
    assert (event["event_type"], event["run_id"], event["payload"]) == ("agent.requested", run_id, {"request": {"goal": run_id}})


# --- T59: the tool breaker --------------------------------------------------------------------------------------------


def exhaust(world: World, run_id: str) -> None:  # noqa: F811
    work(world, run_id, Boom())
    assert [retry_round(world, run_id, Boom()) for _ in range(2)] == ["queued", "failed"]


def test_t59_one_run_does_not_open_the_breaker_and_three_do(world: World):  # noqa: F811
    exhaust(world, submit(world))
    assert breaker_counts(world.client) == {"read_data": 1} and new_run_of_b(world) == "queued"
    exhaust(world, submit(world))
    assert breaker_counts(world.client) == {"read_data": 2} and new_run_of_b(world) == "queued"
    exhaust(world, submit(world))
    assert breaker_counts(world.client) == {"read_data": 3} and new_run_of_b(world) == "awaiting_approval"


def test_t59_a_breaker_that_opens_meanwhile_applies_to_the_retry(world: World):  # noqa: F811
    run_id = submit(world)
    work(world, run_id, Boom())
    asyncio.run(world.client.state_store.open_breaker("read_data", reason="other runs"))
    assert retry_round(world, run_id, None) == "awaiting_approval"
    assert attempt_statuses(world, run_id) == ["retry_dispatched", "awaiting_approval"]


@pytest.mark.parametrize("newest_overdue", [False, True])
def test_a_retry_that_waits_for_approval_again_has_its_own_time_limit(world: World, newest_overdue):  # noqa: F811
    """The request that was approved before says nothing about the new one, however long ago its time ended."""
    past = datetime.now(timezone.utc) - timedelta(minutes=5)
    run_id = submit(world)
    world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(status="awaiting_approval"))
    world_update(world, insert(ApprovalEvent).values(run_id=run_id, status="pending", expires_at=past))
    body = {"decision": "approve_once", "reviewer": "someone", "reason": "seen"}
    assert world.call("operator", "POST", f"/v1/approvals/{run_id}/decision", json=body).status_code == 200
    work(world, run_id, Boom())
    asyncio.run(world.client.state_store.open_breaker("read_data", reason="other runs"))
    assert retry_round(world, run_id, None) == "awaiting_approval"
    first, _, second = sorted(world.rows(ApprovalEvent, run_id=run_id), key=lambda row: row.id)
    assert (first.status, second.status) == ("pending", "pending")
    if newest_overdue:
        world_update(world, update(ApprovalEvent).where(ApprovalEvent.id == second.id).values(expires_at=past))
    response = world.call("operator", "POST", "/v1/approvals/expire-stale")
    assert response.json()["run_ids"] == ([run_id] if newest_overdue else [])
    assert world.row(AgentRun, run_id=run_id).status == ("denied" if newest_overdue else "awaiting_approval")
    assert world.row(ApprovalEvent, id=second.id).status == ("expired" if newest_overdue else "pending")


# --- T37: the retry time and its 24 hours -----------------------------------------------------------------------------

WINDOW = pytest.mark.parametrize(
    "offset, inside", [(-SECOND, False), (timedelta(0), True), (DAY, True), (DAY + SECOND, False)],
    ids=["early", "due", "24h", "24h_and_1s"])


@WINDOW
@pytest.mark.parametrize("status", ["retry_scheduled", "retry_dispatched"])
def test_t37_a_retry_is_sent_and_executed_inside_its_window(world: World, monkeypatch, status, offset, inside):  # noqa: F811
    run_id, executor = submit(world), Counting()
    world.create("dlq_attempt", world.a, run_id=run_id, attempt_number=1, status=status, next_retry_at=START)
    before = world.snapshot(*TABLES)
    sends = inside and status == "retry_scheduled"  # a retry that was sent is not sent again
    assert dispatch(world, now=START + offset) == ([run_id] if sends else [])
    assert set(world.diff(before)) == ({"worker_attempts"} if sends else set())
    assert attempt_statuses(world, run_id) == ["retry_dispatched" if sends else status]

    # The message arrives at that moment, whether this round has sent it or an earlier one.
    real, before = consumer.claim_run, world.snapshot(*TABLES)
    monkeypatch.setattr(consumer, "claim_run", lambda session, run, *, now: real(session, run, now=START + offset))
    assert work(world, run_id, executor) == ("completed" if inside else "queued")
    assert (executor.calls, actual_costs(world, run_id)) == ((1, 3) if inside else (0, 0))
    assert inside or world.diff(before) == {}


# --- T38: failures ----------------------------------------------------------------------------------------------------


class Kafka:
    """A publisher that fails for the runs in ``down`` and notes what the database shows during each send."""

    def __init__(self, world: World, down: set[str] | None = None, error: Callable[[str], Any] = ConnectionError) -> None:  # noqa: F811
        self.world, self.down, self.error, self.tried, self.seen = world, down, error, [], []

    async def publish(self, topic: str, key: str, event: Any) -> None:
        self.tried.append(key)
        async with self.world.session_factory() as session:
            newest = select(WorkerAttempt.status).where(WorkerAttempt.run_id == key).order_by(WorkerAttempt.id.desc())
            self.seen.append(await session.scalar(newest.limit(1)))
        if self.down is None or key in self.down:
            raise self.error("broker with a private name")


def test_t38_a_failed_send_leaves_the_retry_for_the_next_round(world: World, caplog):  # noqa: F811
    run_ids = waiting(world, 3)
    before, failed, kafka = world.snapshot(*TABLES), dispatches("failed"), Kafka(world, {run_ids[0]})
    assert dispatch(world, now=START, publisher=kafka) == run_ids[1:]  # the others are not held up
    assert kafka.tried == run_ids and set(kafka.seen) == {"retry_scheduled"}
    assert attempt_statuses(world, run_ids[0]) == ["retry_scheduled"] and dispatches("failed") == failed + 1
    assert set(world.diff(before)) == {"worker_attempts"}
    assert f"run {run_ids[0]}: its retry was not dispatched: ConnectionError" in caplog.text and "private name" not in caplog.text
    assert dispatch(world, now=START) == [run_ids[0]] and attempt_statuses(world, run_ids[0]) == ["retry_dispatched"]


def test_t38_a_round_ends_when_nothing_can_be_sent(world: World):  # noqa: F811
    run_ids = waiting(world, 8)
    before, kafka = world.snapshot(*TABLES), Kafka(world)
    assert dispatch(world, now=START, publisher=kafka) == []
    assert kafka.tried == run_ids[:5] and world.diff(before) == {}
    assert dispatch(world, now=START) == run_ids


def test_t38_rows_that_always_fail_do_not_hold_up_the_others(world: World):  # noqa: F811
    """The same rows would end every round for a day; the next round starts behind them, and later at the front again."""
    run_ids = waiting(world, 13)
    kafka, position = Kafka(world, set(run_ids[:12])), retry_dispatcher.Position()

    def rounds() -> list[str]:
        return run_async(lambda: dispatch_due(world.session_factory, kafka, now=START, position=position))

    assert [rounds() for _ in range(4)] == [[], [], [run_ids[12]], []]
    assert kafka.tried == [*run_ids, *run_ids[:5]]


@pytest.mark.parametrize("error", [MessageSizeTooLargeError, lambda text: "\ud800".encode()], ids=["too large", "not UTF-8"])
def test_t38_a_message_that_cannot_be_sent_does_not_end_the_round(world: World, error):  # noqa: F811
    """A client chooses the size and the text of its request."""
    run_ids = waiting(world, 8)
    kafka = Kafka(world, set(run_ids[:7]), error=error)
    assert dispatch(world, now=START, publisher=kafka) == [run_ids[7]] and kafka.tried == run_ids
    assert attempt_statuses(world, run_ids[0]) == ["retry_scheduled"]


def test_t38_a_cancelled_send_is_a_failed_send(world: World):  # noqa: F811
    """A cancellation from inside the publisher would end the poll, and the worker would go on without retries."""
    run_ids = waiting(world, 2)

    def cancelled(text: str) -> None:
        raise asyncio.CancelledError

    failed = dispatches("failed")
    assert dispatch(world, now=START, publisher=Kafka(world, {run_ids[0]}, error=cancelled)) == [run_ids[1]]
    assert dispatches("failed") == failed + 1 and attempt_statuses(world, run_ids[0]) == ["retry_scheduled"]


def test_t38_the_poll_keeps_its_position_and_leaves_a_margin_for_other_clocks(world: World, monkeypatch):  # noqa: F811
    """A worker with a slower clock would drop an early message, and a dispatched retry is not sent again."""
    seen: list[dict[str, Any]] = []

    async def twice(*args: Any, **options: Any) -> list[str]:
        seen.append(options)
        if len(seen) == 2:
            raise asyncio.CancelledError
        return []

    monkeypatch.setattr(retry_dispatcher, "dispatch_due", twice)
    monkeypatch.setattr(retry_dispatcher, "POLL_SECONDS", 0)
    with pytest.raises(asyncio.CancelledError):
        run_async(lambda: retry_dispatcher._poll(world.session_factory, world.client.event_publisher))
    assert seen[0]["margin"] == retry_dispatcher.CLOCK_MARGIN == timedelta(seconds=2)
    assert seen[0]["position"] is seen[1]["position"] and seen[0]["position"] is not None  # a round goes on where one gave up
    (run_id,), publisher = waiting(world), world.client.event_publisher

    def sent(offset: timedelta) -> list[str]:
        return run_async(lambda: dispatch_due(world.session_factory, publisher, now=START + offset, margin=timedelta(seconds=2)))

    assert sent(timedelta(seconds=2, microseconds=-1)) == [] and sent(timedelta(seconds=2)) == [run_id]


def test_t38_failures_with_a_success_in_between_do_not_end_the_round(world: World):  # noqa: F811
    run_ids = waiting(world, 9)
    kafka = Kafka(world, set(run_ids) - {run_ids[4], run_ids[8]})
    assert dispatch(world, now=START, publisher=kafka) == [run_ids[4], run_ids[8]] and kafka.tried == run_ids


def test_t38_a_send_that_hangs_is_given_up(world: World, monkeypatch):  # noqa: F811
    """Also when it does not react to its cancellation: the row of the run may not stay locked."""
    run_ids = waiting(world, 2)
    monkeypatch.setattr(retry_dispatcher, "SEND_LIMIT_SECONDS", 0.05)

    async def go() -> tuple[list[str], float]:
        end, real = asyncio.Event(), world.client.event_publisher

        async def publish(topic: str, key: str, event: Any) -> None:
            if key != run_ids[0]:
                return await real.publish(topic, key, event)
            try:
                await end.wait()
            finally:
                await end.wait()  # like closing a producer that cannot flush

        start = time.monotonic()
        sent = await asyncio.wait_for(dispatch_due(world.session_factory, SimpleNamespace(publish=publish), now=START), 10)
        elapsed = time.monotonic() - start
        assert len(retry_dispatcher._abandoned) == 1
        end.set()
        await asyncio.sleep(0.05)
        assert not retry_dispatcher._abandoned
        return sent, elapsed

    sent, elapsed = run_async(go)
    assert sent == [run_ids[1]] and elapsed < 5 and attempt_statuses(world, run_ids[0]) == ["retry_scheduled"]
    assert dispatch(world, now=START) == [run_ids[0]]


class FakeConsumer:
    """Stands in for the Kafka consumer: ``values`` are its messages, ``finish`` is awaited before it ends."""

    def __init__(self, values: list[dict[str, Any]], finish: Callable[[], Awaitable[None]]) -> None:
        self.values, self.finish, self.left_at_stop = iter(values), finish, None

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        self.left_at_stop = [task for task in asyncio.all_tasks() if task.get_name() == "retry-dispatcher"]

    def __aiter__(self) -> FakeConsumer:
        return self

    async def __anext__(self) -> Any:
        value = next(self.values, None)
        if value is None:
            await self.finish()
            raise StopAsyncIteration
        return SimpleNamespace(value=value, headers=[])


def run_the_worker(monkeypatch, client, factory, fake: FakeConsumer) -> None:
    """``run_worker`` itself, with the test's database, state store and publisher."""

    async def nothing() -> None:
        pass

    monkeypatch.setattr(retry_dispatcher, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(consumer, "AIOKafkaConsumer", lambda *args, **options: fake)
    monkeypatch.setattr(consumer, "init_engine", lambda settings: None)
    monkeypatch.setattr(consumer, "close_engine", nothing)
    monkeypatch.setattr(consumer.tracing, "configure", lambda *args, **options: None)
    monkeypatch.setattr(consumer.tracing, "shutdown", lambda: None)
    monkeypatch.setattr(consumer.postgres, "SessionLocal", factory)
    monkeypatch.setattr(consumer, "get_redis", lambda settings: None)
    monkeypatch.setattr(consumer, "RedisRunStateStore", lambda redis: client.state_store)
    monkeypatch.setattr(consumer, "KafkaEventPublisher", lambda settings: client.event_publisher)
    run_async(lambda: asyncio.wait_for(consumer.run_worker(), 30))


async def until(condition: Callable[[], Awaitable[bool]]) -> None:
    deadline = time.monotonic() + 15
    while not await condition():
        assert time.monotonic() < deadline, "it never happened"
        await asyncio.sleep(0.01)


def test_t38_a_failing_round_does_not_stop_the_worker(world: World, monkeypatch, caplog):  # noqa: F811
    """The sessions of this database share a connection, so the rounds here do not use it; T41 has the real ones."""
    run_id, rounds, failed = submit(world), [], dispatches("round_failed")

    async def flaky(factory: Any, publisher: Any, **options: Any) -> list[str]:
        assert factory is world.session_factory and publisher is world.client.event_publisher
        rounds.append(1)
        if len(rounds) <= 2:
            raise ConnectionError("database with a private name")
        return []

    async def third_round() -> bool:
        return len(rounds) >= 3

    monkeypatch.setattr(retry_dispatcher, "dispatch_due", flaky)
    fake = FakeConsumer([{"run_id": run_id}], lambda: until(third_round))
    run_the_worker(monkeypatch, world.client, world.session_factory, fake)
    assert world.row(AgentRun, run_id=run_id).status == "completed" and dispatches("round_failed") == failed + 2
    assert fake.left_at_stop == []  # it ended before the connections were closed
    assert "a round of retries failed: ConnectionError" in caplog.text and "private name" not in caplog.text


# --- T39: which retry, and in what order ------------------------------------------------------------------------------


@pytest.fixture
def looked_at(monkeypatch) -> Counter:
    """How often each run was looked at under its lock."""
    seen: Counter = Counter()
    real = retry_dispatcher._dispatch

    async def counted(factory: Any, publisher: Any, due: Any) -> bool:
        seen[due.run_id] += 1
        return await real(factory, publisher, due)

    monkeypatch.setattr(retry_dispatcher, "_dispatch", counted)
    return seen


@pytest.mark.parametrize("newest, due", [
    ("retry_scheduled", START + timedelta(hours=1)), ("retry_dispatched", START), ("superseded", START), ("completed", START),
])
def test_t39_only_the_newest_attempt_of_a_run_counts(world: World, looked_at, newest, due):  # noqa: F811
    (run_id,) = waiting(world, attempts=("retry_scheduled", newest), due=due)
    first = world.rows(WorkerAttempt, run_id=run_id)[0].id
    world_update(world, update(WorkerAttempt).where(WorkerAttempt.id == first).values(next_retry_at=START - timedelta(hours=1)))
    before = world.snapshot(*TABLES)
    assert dispatch(world, now=START) == [] and world.diff(before) == {} and messages(world) == []
    assert dict(looked_at) == {}  # not even selected


def test_t39_one_message_for_a_run_with_two_due_schedules(world: World):  # noqa: F811
    (run_id,) = waiting(world, attempts=("retry_scheduled", "retry_scheduled"))
    assert dispatch(world, now=START) == [run_id] and messages(world) == [run_id]
    assert attempt_statuses(world, run_id) == ["retry_scheduled", "retry_dispatched"]
    assert dispatch(world, now=START) == []


BLOCKED = {
    "overdue": {"due": START - DAY - SECOND},
    "completed": {"status": "completed"},
    "review_open": {"review": "open"},
    "review_needs_info": {"review": "needs_info"},
    "review_confirmed": {"review": "closed"},
    "undecided": {"decided": False},
    "unverified": {"decided": False, "ledger": True},
}


@pytest.mark.parametrize("why", BLOCKED)
def test_t39_fifty_blocked_runs_do_not_hold_up_the_next_one(world: World, looked_at, why):  # noqa: F811
    blocked = waiting(world, 50, prefix="run_a", **{"due": START - SECOND, **BLOCKED[why]})
    (valid,) = waiting(world, prefix="run_b")
    before = world.snapshot(*TABLES)
    assert dispatch(world, now=START) == [valid] and messages(world) == [valid]
    changes = world.diff(before)
    assert set(changes) == {"worker_attempts"} and attempt_statuses(world, valid) == ["retry_dispatched"]
    expected = {valid: 1} if why in ("overdue", "completed") else dict.fromkeys([*blocked, valid], 1)
    assert dict(looked_at) == expected


def test_t39_a_round_ends_when_every_run_is_blocked(world: World, looked_at):  # noqa: F811
    """They are all due at the same moment, over several pages."""
    blocked = waiting(world, 120, review="open")
    before = world.snapshot(*TABLES)
    sent = run_async(lambda: asyncio.wait_for(dispatch_due(world.session_factory, world.client.event_publisher, now=START), 60))
    assert sent == [] and world.diff(before) == {} and dict(looked_at) == dict.fromkeys(blocked, 1)


def test_t39_fifty_per_round_and_the_longest_due_first(world: World):  # noqa: F811
    # Two runs share each time, so the order within a pair is that of the attempts; later runs are due earlier.
    waiting(world, 30, prefix="run_blocked", review="open", due=lambda number: START - number * SECOND)
    run_ids = waiting(world, 60, due=lambda number: START - (number // 2) * SECOND)
    expected = [run_ids[number + half] for number in range(58, -1, -2) for half in (0, 1)]
    assert dispatch(world, now=START) == expected[:50] and messages(world) == expected[:50]
    assert dispatch(world, now=START) == expected[50:] and dispatch(world, now=START) == []


# --- T40: stalled runs ------------------------------------------------------------------------------------------------


def queued_since(world: World, run_id: str, since: datetime) -> None:  # noqa: F811
    run = world.row(AgentRun, run_id=run_id)
    summary = {**run.evaluation_summary, "run_state": {"status": "queued", "queued_at": since.isoformat()}}
    world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(evaluation_summary=summary))


def set_retry(world: World, run_id: str, due: datetime, **values: Any) -> None:  # noqa: F811
    newest = max(row.id for row in world.rows(WorkerAttempt, run_id=run_id))
    world_update(world, update(WorkerAttempt).where(WorkerAttempt.id == newest).values(next_retry_at=due, **values))


def stalled(world: World, *, now: datetime | None = None, limit: int = 20) -> operations.StalledRuns:  # noqa: F811
    async def go() -> operations.StalledRuns:
        async with world.session_factory() as session:
            return await operations.stalled_runs(session, now=now, limit=limit)

    return run_async(go)


def listed(world: World, **options: Any) -> list[tuple[str, str]]:  # noqa: F811
    return [(item.run_id, item.cause) for item in stalled(world, **options).runs]


def check(world: World) -> operations.OperationsCheck:  # noqa: F811
    async def go() -> operations.OperationsReadiness:
        async with world.session_factory() as session:
            return await operations.compute_operations_readiness(session, settings=get_settings())

    (found,) = [item for item in run_async(go).checks if item.check_key == "stalled_runs"]
    return found


def row_of(html: str, run_id: str) -> str:
    table = html.split('data-testid="stalled-runs"', 1)[1].split("</table>", 1)[0]
    (row,) = [part for part in table.split("<tr") if f'href="/dashboard/runs/{run_id}"' in part]
    return row


def shown_runs(html: str) -> list[str]:
    table = html.split('data-testid="stalled-runs"', 1)[1].split("</table>", 1)[0]
    return re.findall(r'href="/dashboard/runs/([^"]+)"', table)


def page(world: World) -> str:  # noqa: F811
    response = world.client.get("/dashboard/worker")
    assert response.status_code == 200
    return response.text


def test_t40_the_four_ways_to_stall(world: World):  # noqa: F811
    now = datetime.now(timezone.utc)
    lost_first, lost_retry, overdue, expired, interrupted, backing_off, fresh, done = (submit(world) for _ in range(8))
    queued_since(world, lost_first, now - timedelta(minutes=6))
    for run_id in (lost_retry, overdue, expired, backing_off):
        work(world, run_id, Boom())
        queued_since(world, run_id, now - timedelta(hours=30))
    set_retry(world, lost_retry, now - timedelta(minutes=7), status="retry_dispatched")
    set_retry(world, overdue, now - timedelta(minutes=8))
    set_retry(world, expired, now - timedelta(hours=25))
    set_retry(world, backing_off, now + timedelta(minutes=1))
    with pytest.raises(Crash):
        work(world, interrupted, on_commit=lost_after(1))
    assert interrupted not in dict(listed(world))
    age_claim(world, interrupted)
    work(world, done)

    expected = [
        (expired, "retry_expired"), (interrupted, "interrupted"), (overdue, "retry_overdue"), (lost_retry, "retry_lost"),
        (lost_first, "message_lost"),
    ]
    found = stalled(world)
    assert [(item.run_id, item.cause) for item in found.runs] == expected and (found.count, found.over_a_day) == (5, 1)
    minutes = [item.stalled_for // timedelta(minutes=1) for item in found.runs]
    assert minutes == [25 * 60, 16, 8, 7, 6]
    html = page(world)
    assert shown_runs(html) == [run_id for run_id, _ in expected] and 'data-testid="stalled-count">5<' in html
    assert fresh not in shown_runs(html) and backing_off not in shown_runs(html)
    for run_id, _ in expected:
        assert f'<form method="post" action="/dashboard/runs/{run_id}/resume"' in row_of(html, run_id)
    assert "1 d 1 h" in row_of(html, expired) and (now - timedelta(hours=25)).strftime("%Y-%m-%d %H:%M") in row_of(html, expired)


@pytest.mark.parametrize("wait, found", [
    (timedelta(minutes=4, seconds=59), False), (timedelta(minutes=5), True),
])
def test_t40_five_minutes_after_the_due_time(world: World, wait, found):  # noqa: F811
    first, retry = submit(world), submit(world)
    work(world, retry, Boom())
    queued_since(world, first, START)
    queued_since(world, retry, START - timedelta(hours=1))
    set_retry(world, retry, START)
    assert {run_id for run_id, _ in listed(world, now=START + wait)} == ({first, retry} if found else set())


@pytest.mark.parametrize("wait, found", [(timedelta(minutes=15), False), (timedelta(minutes=15, seconds=1), True)])
def test_t40_fifteen_minutes_after_the_claim(world: World, wait, found):  # noqa: F811
    run_id = submit(world)
    with pytest.raises(Crash):
        work(world, run_id, on_commit=lost_after(1))
    world_update(world, update(WorkerAttempt).where(WorkerAttempt.run_id == run_id).values(created_at=START))
    assert listed(world, now=START + wait) == ([(run_id, "interrupted")] if found else [])


def test_t40_a_failed_write_back_shows_as_an_interrupted_run(world: World):  # noqa: F811
    run_id = submit(world)
    with pytest.raises(Crash):
        work(world, run_id, on_commit=lost_before(2))
    assert listed(world) == []
    age_claim(world, run_id)
    assert listed(world) == [(run_id, "interrupted")]


def test_t40_an_update_of_the_run_does_not_start_the_wait_again(world: World):  # noqa: F811
    run_id, now = submit(world), datetime.now(timezone.utc)
    queued_since(world, run_id, now - timedelta(hours=2))
    before = stalled(world, now=now).runs[0].since
    summary = {**world.row(AgentRun, run_id=run_id).evaluation_summary, "note": 1}
    world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(evaluation_summary=summary, updated_at=now))
    (item,) = stalled(world, now=now).runs
    assert item.since == before == now - timedelta(hours=2)


@pytest.mark.parametrize("summary", [{}, {"run_state": {"status": "queued"}}, {"run_state": {"queued_at": "soon"}}, {"run_state": "x"}])
def test_t40_a_run_of_an_older_release_counts_from_its_last_update(world: World, summary):  # noqa: F811
    run_id = submit(world)
    world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(
        evaluation_summary=summary, updated_at=START, created_at=START - DAY))
    (item,) = stalled(world, now=START + timedelta(minutes=6)).runs
    assert (item.run_id, item.since, item.cause) == (run_id, START, "message_lost")


@pytest.mark.parametrize("newest", ["superseded", "requeued"])
def test_t40_a_replaced_schedule_does_not_count(world: World, newest):  # noqa: F811
    """Neither an old retry time that is long over nor one that is still to come moves the due time."""
    run_ids = waiting(world, 2, attempts=("retry_scheduled", newest), due=lambda number: START + (-DAY if number else DAY))
    for run_id in run_ids:
        queued_since(world, run_id, START)
    found = stalled(world, now=START + timedelta(minutes=6))
    assert [(item.run_id, item.since) for item in found.runs] == [(run_id, START) for run_id in run_ids]


def test_t40_all_are_counted_and_the_longest_waiting_come_first(world: World):  # noqa: F811
    now = datetime.now(timezone.utc)
    run_ids = waiting(world, 23, due=lambda number: now - timedelta(minutes=10 + number))
    for run_id in run_ids:
        queued_since(world, run_id, now - timedelta(days=2))
    found = stalled(world)
    assert found.count == 23 and [item.run_id for item in found.runs] == run_ids[:2:-1]
    html = page(world)
    assert shown_runs(html) == run_ids[:2:-1] and 'data-testid="stalled-count">23<' in html
    result = check(world)
    assert result.status == "warn" and result.metadata == {
        "count": 23, "over_a_day_count": 0, "run_ids": run_ids[:2:-1], "truncated": True}
    assert stalled(world, now=now + DAY).over_a_day == 23  # not only the ones shown


def test_t40_the_page_asks_the_database_as_often_for_more_runs(world: World):  # noqa: F811
    def statements() -> int:
        seen: list[str] = []

        def record(conn, cursor, statement, *args: Any) -> None:
            seen.append(statement)

        sa_event.listen(Engine, "before_cursor_execute", record)
        try:
            page(world)
        finally:
            sa_event.remove(Engine, "before_cursor_execute", record)
        return len(seen)

    due = datetime.now(timezone.utc) - timedelta(hours=1)
    waiting(world, prefix="run_a", due=due, decided=False)
    world_update(world, update(AgentRun).values(updated_at=due))
    assert stalled(world).count == 1
    one = statements()
    waiting(world, 30, prefix="run_b", due=due, decided=False)
    waiting(world, 30, prefix="run_c", due=due, review="open")
    world_update(world, update(AgentRun).values(updated_at=due))
    assert stalled(world).count == 61 and statements() == one


@pytest.mark.parametrize("age, status", [(None, "pass"), (timedelta(hours=23, minutes=59), "warn"), (DAY + timedelta(minutes=1), "fail")])
def test_t40_the_operations_check(world: World, age, status):  # noqa: F811
    run_id = submit(world)
    if age is not None:
        queued_since(world, run_id, datetime.now(timezone.utc) - age)
    result = check(world)
    assert result.status == status and result.title == "Stalled runs | 停滯的 run"
    assert result.metadata == {
        "count": 0 if age is None else 1, "over_a_day_count": int(status == "fail"), "run_ids": [] if age is None else [run_id],
        "truncated": False}
    assert (run_id in result.detail) is (age is not None)
    (masked,) = operations.mask_checks_for(False, [result])
    assert masked.metadata == {"masked": True, "count": result.metadata["count"]} and masked.detail == operations.MASKED_DETAIL


def test_t40_the_page_without_stalled_runs(world: World):  # noqa: F811
    html = page(world)
    assert shown_runs(html) == [] and "No stalled runs. | 沒有停滯的 run。" in html and 'data-testid="stalled-count">0<' in html


def without_a_decision(world: World, *, ledger: bool, plan: bool = True) -> str:  # noqa: F811
    run_id = submit(world)
    route = {key: value for key, value in world.row(ExecutionPlan, run_id=run_id).model_route.items() if key != "token_lease"}
    world_update(world, update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(model_route=route))
    world_update(world, delete(RunCheckpoint).where(RunCheckpoint.run_id == run_id))
    if not plan:
        world_update(world, delete(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
    if not ledger:
        world_update(world, delete(CostEvent).where(CostEvent.run_id == run_id))
        world_update(world, delete(UsageEvent).where(UsageEvent.run_id == run_id))
    queued_since(world, run_id, datetime.now(timezone.utc) - timedelta(hours=1))
    return run_id


def test_t40_a_run_that_cannot_be_resumed_shows_what_to_do_instead(world: World):  # noqa: F811
    unverified, undecided = without_a_decision(world, ledger=True), without_a_decision(world, ledger=False)
    without_plan, held = without_a_decision(world, ledger=False, plan=False), submit(world)
    queued_since(world, held, datetime.now(timezone.utc) - timedelta(hours=1))
    world.create("review", world.a, run_id=held, status="open")
    html = page(world)
    assert set(shown_runs(html)) == {unverified, undecided, without_plan, held}
    rows = {run_id: row_of(html, run_id) for run_id in (unverified, undecided, without_plan, held)}
    assert not [run_id for run_id, row in rows.items() if "<form" in row or "<button" in row]
    assert f"python -m app.jobs.run_submission confirm --run {unverified} " in rows[unverified]
    for run_id in (undecided, without_plan):
        assert "has no budget decision" in rows[run_id] and "app.jobs.run_submission" not in rows[run_id]
    assert "held by its post-execution review" in rows[held]
    # What the page says is what the action does.
    for run_id in (undecided, without_plan):
        assert send(world, "resume", run_id).json()["error"]["code"] == "run_submission_incomplete"
        assert "/resume" in row_of(page(world), run_id) or run_id not in shown_runs(page(world))  # decided now
    assert send(world, "resume", unverified).json()["error"]["code"] == "run_submission_unverified"
    assert send(world, "resume", held).json()["error"]["code"] == "run_under_review"


def test_t40_only_a_role_that_may_resume_gets_the_button(world: World, signed_in):  # noqa: F811
    run_id = submit(world)
    queued_since(world, run_id, datetime.now(timezone.utc) - timedelta(hours=1))
    signed_in(role="admin")
    assert "<form" in row_of(page(world), run_id)
    signed_in(role="auditor")
    row = row_of(page(world), run_id)
    assert "<form" not in row and "<button" not in row


def test_t40_a_resumed_run_leaves_the_list_and_reaches_its_end(world: World):  # noqa: F811
    run_id, now = submit(world), datetime.now(timezone.utc)
    work(world, run_id, Boom())
    queued_since(world, run_id, now - timedelta(hours=30))
    set_retry(world, run_id, now - timedelta(hours=25))
    world.client.state_store.token_leases.clear()  # expired
    assert dispatch(world) == [] and listed(world) == [(run_id, "retry_expired")]

    answer = world.client.post(f"/dashboard/runs/{run_id}/resume", data={"resume_reason": "stalled"}, follow_redirects=False)
    assert answer.status_code == 200 and attempt_statuses(world, run_id) == ["superseded"]
    assert listed(world) == [] and shown_runs(page(world)) == [] and check(world).status == "pass"
    assert dispatch(world, now=now - timedelta(hours=2)) == []  # the replaced schedule would have been due then
    assert list(world.client.state_store.token_leases) == [f"tenant:{world.a.tenant_id}:lease:{run_id}"]
    assert work(world, run_id) == "completed" and attempt_statuses(world, run_id) == ["superseded", "completed"]
    assert lease_statuses(world, run_id) == ({"settled"}, "settled") and actual_costs(world, run_id) == 6
