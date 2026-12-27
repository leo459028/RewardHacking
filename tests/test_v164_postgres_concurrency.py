"""v1.6.4 D20: "at most one" claims that only a real Postgres can check (SQLite serializes every writer).

Each test fixes the order with a lock held by one session and checks, through ``pg_stat_activity``, that the other
session is really waiting on it before releasing. Nothing depends on how fast either session runs.

- A sandbox job held by one runner's claim is never handed to a second runner (``FOR UPDATE SKIP LOCKED``).
- Two change requests for the same target are serialized by the advisory lock (D40), so the second sees the first.
- Two transactions appending to the audit chain take turns: one sequence, every entry linked to the one before.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.audit_chain import AuditChainEntry
from app.models.governance_event import GovernanceEvent
from app.models.sandbox import SandboxJob
from app.services import audit_chain, change_requests
from app.services.sandbox import jobs
from tests import postgres_helpers as pg

pytestmark = pytest.mark.postgres

WAIT_LIMIT_SECONDS = 15


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v164_concurrency") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        yield dsn


async def _wait_until_waiting_on_lock(engine, pid: int) -> None:
    """Return once backend ``pid`` waits on a lock; fail (never pass) when it does not within the limit."""
    deadline = asyncio.get_running_loop().time() + WAIT_LIMIT_SECONDS
    async with engine.connect() as connection:
        # Within one transaction the server repeats the activity it returned first, so every look is its own transaction.
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while True:
            state = await connection.scalar(text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid})
            if state == "Lock":
                return
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"backend {pid} never waited on the lock (wait_event_type={state!r})")
            await asyncio.sleep(0.05)


def _run(dsn: str, scenario) -> object:
    async def wrapper():
        engine = create_async_engine(dsn)
        try:
            return await scenario(engine, async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    return pg.run_async(wrapper)


def test_a_job_another_runner_is_claiming_is_never_claimed_twice(migrated_dsn):
    async def scenario(engine, factory):
        now = datetime.now(timezone.utc)
        async with factory() as session:
            session.add(SandboxJob(job_id="sbj_v164_old", kind="conformance", status=jobs.QUEUED, created_at=now - timedelta(minutes=1)))
            session.add(SandboxJob(job_id="sbj_v164_new", kind="conformance", status=jobs.QUEUED, created_at=now))
            await session.commit()
        async with factory() as runner_a:
            # Runner A is half-way through claiming the oldest job: it holds the row lock and has not committed.
            await runner_a.execute(select(SandboxJob).where(SandboxJob.job_id == "sbj_v164_old").with_for_update())
            async with factory() as runner_b:
                while_a_holds = await jobs.claim_next(runner_b, runner_id="runner-b", kinds=("conformance",))
            await runner_a.rollback()
        async with factory() as runner_c:
            after_release = await jobs.claim_next(runner_c, runner_id="runner-c", kinds=("conformance",))
        async with factory() as runner_d:
            nothing_left = await jobs.claim_next(runner_d, runner_id="runner-d", kinds=("conformance",))
        return while_a_holds.job_id, after_release.job_id, nothing_left

    b_job, c_job, nothing_left = _run(migrated_dsn, scenario)
    assert (b_job, c_job, nothing_left) == ("sbj_v164_new", "sbj_v164_old", None)


def test_change_requests_for_one_target_are_serialized(migrated_dsn):
    action = change_requests.POLICY_PROTECTED_PATHS

    async def scenario(engine, factory):
        async with factory() as first, factory() as second:
            await change_requests._lock_target(first, action, "tenant:t1")
            pid = await second.scalar(text("SELECT pg_backend_pid()"))
            blocked = asyncio.create_task(change_requests._lock_target(second, action, "tenant:t1"))
            await _wait_until_waiting_on_lock(engine, pid)
            waited = not blocked.done()
            # Another target is not held up by the first request's lock.
            async with factory() as third:
                await asyncio.wait_for(change_requests._lock_target(third, action, "tenant:t2"), WAIT_LIMIT_SECONDS)
                await third.rollback()
            await first.commit()  # releases the transaction-scoped lock
            await asyncio.wait_for(blocked, WAIT_LIMIT_SECONDS)
            await second.rollback()
            return waited

    assert _run(migrated_dsn, scenario) is True


def test_concurrent_audit_chain_appends_form_one_linked_sequence(migrated_dsn):
    async def scenario(engine, factory):
        async with factory() as first, factory() as second:
            # The first transaction holds the chain lock, as its before_commit hook would, with its event pending.
            await first.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": audit_chain.LOCK_KEY})
            first.add(GovernanceEvent(tenant_id="t1", user_id="system", event_type="v164.first", decision="ok"))
            await first.flush()
            pid = await second.scalar(text("SELECT pg_backend_pid()"))
            second.add(GovernanceEvent(tenant_id="t1", user_id="system", event_type="v164.second", decision="ok"))
            committing = asyncio.create_task(second.commit())
            await _wait_until_waiting_on_lock(engine, pid)
            waited = not committing.done()
            await first.commit()
            await asyncio.wait_for(committing, WAIT_LIMIT_SECONDS)
        async with factory() as session:
            entries = list((await session.scalars(select(AuditChainEntry).order_by(AuditChainEntry.seq))).all())
            events = {row.id: row.event_type for row in (await session.scalars(select(GovernanceEvent))).all()}
        return waited, entries, events

    waited, entries, events = _run(migrated_dsn, scenario)
    assert waited is True
    assert [entry.seq for entry in entries] == list(range(1, len(entries) + 1))
    for previous, entry in zip(entries, entries[1:]):
        assert entry.prev_hash == previous.entry_hash
    assert all(entry.entry_hash == audit_chain.entry_hash_of(entry) for entry in entries)
    order = [events[int(entry.ref_id)] for entry in entries if entry.ref_table == "governance_events"]
    assert order == ["v164.first", "v164.second"]
