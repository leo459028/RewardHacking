"""v1.6.7 D14, D15: send the runs that wait for an automatic retry to the workers again, once their retry time has come.

A message only wakes a worker: whether the run may execute is decided by ``claim_run``. So a message that is sent twice,
early or late does no harm, and a send without a known result counts as not sent. The attempt becomes
``retry_dispatched`` after the send; a message that is lost later shows in the list of stalled runs (D29).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from aiokafka.errors import MessageSizeTooLargeError
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.worker_attempt import WorkerAttempt
from app.observability.metrics import AGENT_RETRY_DISPATCHES_TOTAL
from app.services.events import EventPublisher
from app.services.run_transitions import MAX_RETRY_DELAY, review_hold, submission_state
from app.workers.producer import make_event

logger = logging.getLogger(__name__)

POLL_SECONDS = 5.0
MAX_DISPATCHED = 50  # per round; a run that cannot be dispatched does not count
SEND_LIMIT_SECONDS = 10.0  # the row of the run stays locked during the send
MAX_FAILURES_IN_A_ROW = 5  # then the database or Kafka is down, and the round ends
CLOCK_MARGIN = timedelta(seconds=2)  # a worker whose clock is this much behind must not find the message early
STOP_LIMIT_SECONDS = 15.0
# Errors of one message. They say nothing about Kafka, and a client can cause them: they never end a round.
MESSAGE_ERRORS = (MessageSizeTooLargeError, ValueError, TypeError)

_abandoned: set[asyncio.Task] = set()  # sends that did not end in time; asyncio itself keeps no reference to a task


@dataclass(frozen=True)
class _Due:
    attempt_id: int
    run_id: str
    next_retry_at: datetime


@dataclass
class Position:
    """Where the next round starts: behind the row at which the last one gave up, else (None) at the longest due."""

    after: _Due | None = None


async def _due_after(session: AsyncSession, last: _Due | None, *, now: datetime, due_by: datetime) -> list[_Due]:
    """The next due retries behind ``last``, by retry time. Only the newest attempt of a queued run counts."""
    newer = aliased(WorkerAttempt)
    stmt = (
        select(WorkerAttempt.id, WorkerAttempt.run_id, WorkerAttempt.next_retry_at)
        .join(AgentRun, AgentRun.run_id == WorkerAttempt.run_id)
        .where(
            AgentRun.status == "queued",
            WorkerAttempt.status == "retry_scheduled",
            WorkerAttempt.next_retry_at <= due_by,
            WorkerAttempt.next_retry_at >= now - MAX_RETRY_DELAY,
            ~select(newer.id).where(newer.run_id == WorkerAttempt.run_id, newer.id > WorkerAttempt.id).exists(),
        )
        .order_by(WorkerAttempt.next_retry_at, WorkerAttempt.id)
        .limit(MAX_DISPATCHED)
    )
    if last is not None:
        same_time = and_(WorkerAttempt.next_retry_at == last.next_retry_at, WorkerAttempt.id > last.attempt_id)
        stmt = stmt.where(or_(WorkerAttempt.next_retry_at > last.next_retry_at, same_time))
    return [_Due(*row) for row in await session.execute(stmt)]


async def _send(event_publisher: EventPublisher, run: AgentRun) -> None:
    """Publish the message, or raise ``TimeoutError``. A send that does not even react to its cancellation (closing a
    Kafka producer first flushes what is left) is not waited for."""
    event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
    task = asyncio.create_task(event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event))
    try:
        await asyncio.wait({task}, timeout=SEND_LIMIT_SECONDS)
        if not task.done():
            raise TimeoutError
        if task.cancelled():  # by the publisher; as a cancellation it would end the poll
            raise ConnectionError("the send was cancelled")
        task.result()
    finally:
        if not task.done():
            task.cancel()
            _abandoned.add(task)
            task.add_done_callback(_forget)


def _forget(task: asyncio.Task) -> None:
    _abandoned.discard(task)
    if not task.cancelled():
        task.exception()  # read, so asyncio does not report it as lost


async def _dispatch(session_factory: async_sessionmaker[AsyncSession], event_publisher: EventPublisher, due: _Due) -> bool:
    """Send one run if it still waits for this retry. A run that someone else has locked is left to them."""
    async with session_factory() as session:
        run = await session.scalar(
            select(AgentRun)
            .where(AgentRun.run_id == due.run_id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is None or run.status != "queued":
            return False
        newest = select(WorkerAttempt).where(WorkerAttempt.run_id == due.run_id).order_by(WorkerAttempt.id.desc()).limit(1)
        attempt = await session.scalar(newest)
        if attempt is None or attempt.id != due.attempt_id or attempt.status != "retry_scheduled":
            return False
        if await review_hold(session, due.run_id) is not None or await submission_state(session, run) != "decided":
            return False
        await _send(event_publisher, run)
        attempt.status = "retry_dispatched"
        await session.commit()
        return True


async def dispatch_due(
    session_factory: async_sessionmaker[AsyncSession], event_publisher: EventPublisher, *, now: datetime | None = None,
    margin: timedelta = timedelta(0), position: Position | None = None,
) -> list[str]:
    """One round: dispatch up to ``MAX_DISPATCHED`` due retries, the longest due first; returns their run IDs.

    Each retry is looked at once per round, so the round ends however many of them are blocked. A round that gives up
    leaves its ``position``, so the same rows cannot end every round while others wait. ``margin``: how long after its
    time a retry is sent.
    """
    position = position or Position()
    now = now or datetime.now(timezone.utc)
    dispatched: list[str] = []
    failures, last = 0, position.after
    position.after = None
    while True:
        async with session_factory() as session:
            page = await _due_after(session, last, now=now, due_by=now - margin)
        if not page:
            return dispatched
        for due in page:
            last = due
            try:
                sent = await _dispatch(session_factory, event_publisher, due)
            except Exception as exc:  # noqa: BLE001 - the attempt stays ``retry_scheduled`` for the next round
                AGENT_RETRY_DISPATCHES_TOTAL.labels(result="failed").inc()
                # Only the type: the text of a database error can quote a row.
                logger.warning("run %s: its retry was not dispatched: %s", due.run_id, type(exc).__name__)
                if isinstance(exc, MESSAGE_ERRORS):
                    continue
                failures += 1
                if failures >= MAX_FAILURES_IN_A_ROW:
                    logger.error("the round of retries ends after %s failures in a row", failures)
                    position.after = due
                    return dispatched
                continue
            if sent:
                failures = 0
                AGENT_RETRY_DISPATCHES_TOTAL.labels(result="dispatched").inc()
                dispatched.append(due.run_id)
                if len(dispatched) >= MAX_DISPATCHED:
                    return dispatched


async def _poll(session_factory: async_sessionmaker[AsyncSession], event_publisher: EventPublisher) -> None:
    position = Position()
    while True:
        try:
            await dispatch_due(session_factory, event_publisher, margin=CLOCK_MARGIN, position=position)
        except Exception as exc:  # noqa: BLE001 - the worker goes on, and the next round tries again
            AGENT_RETRY_DISPATCHES_TOTAL.labels(result="round_failed").inc()
            logger.error("a round of retries failed: %s", type(exc).__name__)
        await asyncio.sleep(POLL_SECONDS)


@asynccontextmanager
async def retry_dispatcher(session_factory: async_sessionmaker[AsyncSession], event_publisher: EventPublisher) -> AsyncIterator[None]:
    """Dispatch due retries in the background while the block runs. Its end interrupts a round, which harms nothing."""
    task = asyncio.create_task(_poll(session_factory, event_publisher), name="retry-dispatcher")
    try:
        yield
    finally:
        task.cancel()
        await asyncio.wait({task}, timeout=STOP_LIMIT_SECONDS)
        if not task.done():  # a database connection that does not answer may not keep the worker from ending
            logger.error("the round of retries did not stop within %s seconds", STOP_LIMIT_SECONDS)
