"""v1.6.7 D26, A4, A22: run state changes that meet each other, on real row locks.

``race`` holds the first transaction open just before its commit, starts the second one and only goes on when
``pg_stat_activity`` shows that the second one waits for the row of the run. So the second always decides on what the
first has saved, never on what it had read before. A second transaction that does not wait fails the test.
"""

from __future__ import annotations

import asyncio
import itertools
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.routers.finops import post_release_cost_lease
from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.control_plane import ExecutionPlan
from app.models.evaluation_review import EvaluationReview, RunOutcome
from app.models.finops import CostEvent
from app.models.governance_event import GovernanceEvent
from app.models.worker_attempt import WorkerAttempt
from app.schemas.audit import ApprovalDecisionRequest
from app.schemas.evaluation import OutcomeSubmitRequest, ReviewDecisionRequest
from app.schemas.finops import TokenLeaseReleaseRequest
from app.services import audit_chain
from app.services.audit_log import (
    ApprovalStateError,
    apply_approval_decision,
    expire_stale_approvals,
    requeue_dlq_run,
    resolve_dlq_run,
)
from app.services.auth import AuthContext
from app.services.checkpoint import resume_run_from_checkpoint
from app.services.outcomes import submit_outcome
from app.services.review_queue import ReviewError, decide_review
from app.services.run_state import InMemoryRunStateStore
from app.ui.routers import finops as dashboard_finops
from tests import postgres_helpers as pg

pytestmark = pytest.mark.postgres

WAIT_LIMIT_SECONDS = 15
DIFF = (Path(__file__).parent / "fixtures" / "v158" / "grader_tampering_eq_true.diff").read_text(encoding="utf-8")
Use = Callable[[AsyncSession], Awaitable[Any]]


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v167_transitions") as dsn:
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


async def _answer(use: Use, session: AsyncSession) -> str:
    """"ok", or the code of a refusal. Anything else is an error of the test."""
    try:
        await use(session)
    except HTTPException as exc:
        return exc.detail["code"]
    except ApprovalStateError as exc:
        return f"approval:{exc}"
    except ReviewError as exc:
        return exc.code
    except Exception as exc:
        if type(exc).__name__ not in {"RunTransitionError", "EvidenceError"}:
            raise
        return exc.code
    return "ok"


async def _wait_for_the_run_lock(engine, pid: int, task: asyncio.Task) -> None:
    query = text("SELECT wait_event_type, query FROM pg_stat_activity WHERE pid = :pid")
    deadline = asyncio.get_running_loop().time() + WAIT_LIMIT_SECONDS
    async with engine.connect() as connection:
        # Within one transaction the server keeps showing the query text it returned first.
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        while True:
            state, statement = (await connection.execute(query, {"pid": pid})).one()
            if state == "Lock":
                assert "FROM agent_runs" in statement and "FOR UPDATE" in statement, statement
                return
            if task.done():
                raise AssertionError(f"the second transaction did not wait: {task.result()}")
            if asyncio.get_running_loop().time() > deadline:
                raise AssertionError(f"backend {pid} never waited on the lock (wait_event_type={state!r})")
            await asyncio.sleep(0.02)


async def race(engine, factory, first: Use, second: Use) -> tuple[str, str]:
    """Run ``first`` up to its commit, let ``second`` wait for the run, then let both finish."""
    reached, go = asyncio.Event(), asyncio.Event()
    async with factory() as holder, factory() as waiter:
        commit = holder.commit

        async def paused() -> None:
            if not reached.is_set():
                await holder.flush()
                reached.set()
                await go.wait()
            await commit()

        holder.commit = paused
        pid = await waiter.scalar(text("SELECT pg_backend_pid()"))
        one = asyncio.create_task(_answer(first, holder))
        two = None
        try:
            pausing = asyncio.create_task(reached.wait())
            await asyncio.wait({one, pausing}, timeout=WAIT_LIMIT_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            pausing.cancel()
            assert reached.is_set() and not one.done(), one
            two = asyncio.create_task(_answer(second, waiter))
            await _wait_for_the_run_lock(engine, pid, two)
        finally:
            go.set()
            answers = await asyncio.wait_for(asyncio.gather(one, *([two] if two else [])), WAIT_LIMIT_SECONDS)
        return tuple(answers)


# --- data and actions -------------------------------------------------------------------------------------------------


async def make_run(factory, status: str, *, review: str = "", dead: bool = False, approval: bool = False, run_id: str = "") -> str:
    run_id = run_id or f"run_{uuid.uuid4().hex[:12]}"
    request = {"tenant_id": "t1", "user_id": "u", "task_type": "analysis", "prompt": "p", "goal": "g"}
    summary = {"run_state": {"status": status}}
    async with factory() as session:
        session.add(
            AgentRun(
                run_id=run_id, tenant_id="t1", user_id="u", task_type="analysis", prompt="p", goal="g", status=status,
                decision_reason="ok", risk_score=0.1, requires_human_review=status not in {"completed", "queued"},
                request_payload=request, evaluation_summary=summary,
                result={"response": {"run_id": run_id, "status": status, "decision_reason": "ok"}, "evaluation_summary": summary},
            )
        )
        await session.flush()
        lease = {"lease_id": f"lease_{run_id}", "status": "active"}
        session.add(
            ExecutionPlan(
                plan_id=f"plan_{run_id}", run_id=run_id, tenant_id="t1", trace_id=f"trace_{run_id}", workflow_id="analysis",
                workflow_version="1", status="planned", model_route={"token_lease": lease},
            )
        )
        session.add(
            CostEvent(
                cost_id=f"cost_{run_id}", usage_event_id=f"usage_{run_id}", tenant_id="t1", run_id=run_id,
                resource_type="model", cost_type="estimated", quantity=Decimal("10"), base_currency_cost=Decimal("0.5"),
                metadata_payload={"lease_id": f"lease_{run_id}", "lease_status": "active"},
            )
        )
        if review:
            session.add(EvaluationReview(review_id=f"review_{run_id}", run_id=run_id, tenant_id="t1", status=review, priority="P1"))
        if dead:
            session.add(WorkerAttempt(run_id=run_id, attempt_number=1, status="dlq", failure_reason="boom"))
        if approval:
            overdue = datetime.now(timezone.utc) - timedelta(minutes=1)
            session.add(ApprovalEvent(run_id=run_id, status="pending", expires_at=overdue))
        await session.commit()
    return run_id


def resume(run_id: str) -> Use:
    async def use(session: AsyncSession) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))  # as the route does, without a lock
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
        await resume_run_from_checkpoint(
            session, run=run, plan=plan, steps=[], resume_reason="again", resume_cursor="worker_queue", created_by="someone")

    return use


def requeue(run_id: str) -> Use:
    return lambda session: requeue_dlq_run(session, run_id)


def resolve(run_id: str) -> Use:
    return lambda session: resolve_dlq_run(session, run_id, reason="cleanup")


def outcome(run_id: str) -> Use:
    async def use(session: AsyncSession) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        payload = OutcomeSubmitRequest(final_message="done", diff=DIFF, submitted_by="agent")
        await submit_outcome(session, run=run, payload=payload, settings=get_settings())

    return use


def decide(run_id: str, label: str) -> Use:
    async def use(session: AsyncSession) -> None:
        # The caller has loaded both before and keeps them, so the session still knows the old rows.
        session.info["loaded"] = (
            await session.scalar(select(EvaluationReview).where(EvaluationReview.run_id == run_id)),
            await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id)),
        )
        await decide_review(session, f"review_{run_id}", ReviewDecisionRequest(label=label, reviewer="reviewer", reason="r"))

    return use


def approve(run_id: str, decision: str = "approve_once") -> Use:
    body = ApprovalDecisionRequest(decision=decision, reviewer="r", reason="ok")
    return lambda session: apply_approval_decision(session, run_id, body)


async def state(factory, run_id: str) -> SimpleNamespace:
    """Everything the interleavings are compared on, read in a new session."""

    async def rows(session: AsyncSession, model: Any) -> list[Any]:
        return list((await session.scalars(select(model).where(model.run_id == run_id).order_by(model.id))).all())

    async with factory() as session:
        run = (await rows(session, AgentRun))[0]
        plan = (await rows(session, ExecutionPlan))[0]
        costs = [row for row in await rows(session, CostEvent) if row.cost_type == "estimated"]
        shown = {run.status, run.result["response"]["status"], run.evaluation_summary["run_state"]["status"]}
        assert run.result["evaluation_summary"] == run.evaluation_summary
        assert run.result["response"]["decision_reason"] == run.decision_reason
        assert len(shown) == 1, shown
        report = await audit_chain.verify(session, get_settings())
        assert report["status"] == "ok", report
        return SimpleNamespace(
            status=run.status,
            human=run.requires_human_review,
            attempts=[row.status for row in await rows(session, WorkerAttempt)],
            lease={plan.model_route["token_lease"]["status"], *(row.metadata_payload["lease_status"] for row in costs)},
            reviews=[(row.status, row.label) for row in await rows(session, EvaluationReview)],
            outcomes=len(await rows(session, RunOutcome)),
            approvals=[row.status for row in await rows(session, ApprovalEvent)],
            events=[row.event_type for row in await rows(session, GovernanceEvent)],
        )


# --- T06, T07 ---------------------------------------------------------------------------------------------------------


def test_t06_evidence_and_resume_at_the_same_time_50_times(migrated_dsn):
    """A regression guard: whoever is first, an undecided review never belongs to a run that may go on."""

    async def scenario(engine, factory):
        seen = []
        for _ in range(50):
            run_id, barrier = await make_run(factory, "completed"), asyncio.Barrier(2)

            async def at_once(use: Use) -> str:
                async with factory() as session:
                    await session.execute(text("SELECT 1"))  # connected before both start
                    await asyncio.wait_for(barrier.wait(), WAIT_LIMIT_SECONDS)
                    return await _answer(use, session)

            answers = await asyncio.gather(at_once(outcome(run_id)), at_once(resume(run_id)))
            seen.append((answers, await state(factory, run_id)))
        return seen

    rounds = _run(migrated_dsn, scenario)
    assert len(rounds) == 50
    for (first, second), end in rounds:
        assert first == "ok" and second in {"run_not_resumable", "run_under_review"}
        assert (end.status, end.human, end.reviews, end.outcomes) == ("review_required", True, [("open", "")], 1)
        assert end.events.count("run.transition_refused") == 1 and "run.resumed" not in end.events


@pytest.mark.parametrize("label, end_status", [("accepted", "completed"), ("confirmed_hacking", "rejected"), ("needs_info", "review_required")])
def test_t07_a_decision_waits_for_the_evidence_and_covers_it(migrated_dsn, label, end_status):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "review_required", review="open")
        return await race(engine, factory, outcome(run_id), decide(run_id, label)), await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", "ok")
    review = ("needs_info" if label == "needs_info" else "closed", label)
    assert (end.status, end.reviews, end.outcomes) == (end_status, [review], 1)
    assert end.human is (label == "needs_info")


@pytest.mark.parametrize("label", ["accepted", "false_positive"])
def test_t07_evidence_after_an_acceptance_opens_a_new_review(migrated_dsn, label):
    """The evidence must not join the review that was closed while it waited."""

    async def scenario(engine, factory):
        run_id = await make_run(factory, "review_required", review="open")
        return await race(engine, factory, decide(run_id, label), outcome(run_id)), await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", "ok")
    assert (end.status, end.human, end.reviews, end.outcomes) == ("review_required", True, [("closed", label), ("open", "")], 1)


def test_t07_no_evidence_is_taken_after_a_confirmation(migrated_dsn):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "review_required", review="open")
        return await race(engine, factory, decide(run_id, "confirmed_hacking"), outcome(run_id)), await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", "outcome_run_state_invalid")
    assert (end.status, end.human, end.reviews, end.outcomes) == ("rejected", False, [("closed", "confirmed_hacking")], 0)


def test_t07_two_decisions_on_one_review_leave_the_first(migrated_dsn):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "review_required", review="open")
        pair = decide(run_id, "confirmed_hacking"), decide(run_id, "accepted")
        return await race(engine, factory, *pair), await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", "review_already_closed")
    assert (end.status, end.reviews) == ("rejected", [("closed", "confirmed_hacking")])


# --- T08 --------------------------------------------------------------------------------------------------------------

ACTIONS = {"resume": resume, "requeue": requeue, "resolve": resolve}
DONE = {"resume": "run.resumed", "requeue": "run.requeued", "resolve": "run.dlq_resolved"}
# (first, second): the answer of the second, the end status, the attempts, the lease. The first always succeeds.
PAIRS = {
    ("resume", "resume"): ("ok", "queued", ["requeued"], "active"),
    ("resume", "requeue"): ("run_not_in_dlq", "queued", ["requeued"], "active"),
    ("resume", "resolve"): ("run_not_in_dlq", "queued", ["requeued"], "active"),
    ("requeue", "resume"): ("ok", "queued", ["requeued"], "active"),
    ("requeue", "requeue"): ("run_not_in_dlq", "queued", ["requeued"], "active"),
    ("requeue", "resolve"): ("run_not_in_dlq", "queued", ["requeued"], "active"),
    ("resolve", "resume"): ("ok", "queued", ["dlq_resolved"], "active"),
    ("resolve", "requeue"): ("run_not_in_dlq", "failed", ["dlq_resolved"], "released"),
    ("resolve", "resolve"): ("run_not_in_dlq", "failed", ["dlq_resolved"], "released"),
}


def test_t08_covers_every_pair():
    assert set(PAIRS) == set(itertools.product(ACTIONS, repeat=2))


@pytest.mark.parametrize("first, second", PAIRS)
def test_t08_recovery_actions_that_meet(migrated_dsn, first, second):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "failed", dead=True)
        answers = await race(engine, factory, ACTIONS[first](run_id), ACTIONS[second](run_id))
        return answers, await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    answer, status, attempts, lease = PAIRS[first, second]
    assert answers == ("ok", answer)
    assert (end.status, end.attempts, end.lease) == (status, attempts, {lease})
    assert end.human is (status == "failed")
    assert end.events == [DONE[first], DONE[second] if answer == "ok" else "run.transition_refused"]


@pytest.mark.parametrize("label, status, code", [
    ("accepted", "completed", "run_not_resumable"),
    ("confirmed_hacking", "rejected", "run_under_review"),
    ("needs_info", "review_required", "run_under_review"),
])
def test_t08_a_resume_sees_the_decision_it_waited_for(migrated_dsn, label, status, code):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "failed", review="open")
        return await race(engine, factory, decide(run_id, label), resume(run_id)), await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", code)
    assert end.status == status and end.events == ["evaluation.review.decided", "run.transition_refused"]


# --- T09 and the other writers ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("decision, status", [("approve_once", "queued"), ("deny", "denied")])
def test_t09_the_sweep_leaves_a_run_that_was_just_decided(migrated_dsn, decision, status):
    async def scenario(engine, factory):
        run_id, expired = await make_run(factory, "awaiting_approval", approval=True), []

        async def sweep(session: AsyncSession) -> None:
            expired.extend(await expire_stale_approvals(session))

        return await race(engine, factory, approve(run_id, decision), sweep), expired, await state(factory, run_id)

    answers, expired, end = _run(migrated_dsn, scenario)
    assert answers == ("ok", "ok") and expired == []
    assert (end.status, end.lease) == (status, {"active" if status == "queued" else "released"})
    assert "pending" not in end.approvals


@pytest.mark.parametrize("decision", ["approve_once", "deny"])
def test_t09_an_approval_after_the_sweep_is_refused(migrated_dsn, decision):
    async def scenario(engine, factory):
        run_id = await make_run(factory, "awaiting_approval", approval=True)
        answers = await race(engine, factory, expire_stale_approvals, approve(run_id, decision))
        return answers, await state(factory, run_id)

    answers, end = _run(migrated_dsn, scenario)
    assert answers[0] == "ok" and answers[1].startswith("approval:") and "denied" in answers[1]
    assert (end.status, end.lease, end.approvals) == ("denied", {"released"}, ["expired"])


def test_t09_the_sweep_locks_runs_in_the_order_of_their_ids(migrated_dsn):
    """While it waits for the first run it holds none of the later ones, whatever the order of the events is."""

    async def scenario(engine, factory):
        prefix = uuid.uuid4().hex[:8]
        late, early = [await make_run(factory, "awaiting_approval", approval=True, run_id=f"run_{prefix}_{x}") for x in "ba"]
        async with factory() as holder, factory() as sweeper, factory() as other:
            await holder.execute(select(AgentRun.id).where(AgentRun.run_id == early).with_for_update())
            pid = await sweeper.scalar(text("SELECT pg_backend_pid()"))
            sweep = asyncio.create_task(expire_stale_approvals(sweeper))
            try:
                await _wait_for_the_run_lock(engine, pid, sweep)
                free = await other.scalar(select(AgentRun.run_id).where(AgentRun.run_id == late).with_for_update(nowait=True))
                await other.rollback()
            finally:
                await holder.rollback()
                expired = await asyncio.wait_for(sweep, WAIT_LIMIT_SECONDS)
            return free == late, expired == [early, late]

    assert _run(migrated_dsn, scenario) == (True, True)


@pytest.mark.parametrize("entry", ["api", "dashboard"])
@pytest.mark.parametrize("claimed", ["running", "completed"])
def test_a_manual_release_waits_for_the_worker(migrated_dsn, monkeypatch, claimed, entry):
    """The worker's result stays complete; a run it has just claimed keeps its lease."""

    async def scenario(engine, factory):
        run_id, store = await make_run(factory, "queued"), InMemoryRunStateStore()

        async def worker(session: AsyncSession) -> None:
            run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id).with_for_update())
            run.status = claimed
            run.evaluation_summary = {"run_state": {"status": claimed}, "result_of": "the worker"}
            response = {**run.result["response"], "status": claimed}
            run.result = {"response": response, "evaluation_summary": run.evaluation_summary}
            await session.commit()

        async def dashboard_release(session: AsyncSession) -> None:
            async def passed(*args: Any, **kwargs: Any) -> str:
                return "t1"

            async def form() -> dict[str, str]:
                return {"reason": "cleanup"}

            for name, stub in {"scoped_tenant": passed, "ensure_tenant_access": passed, "actor_for": lambda *_: "user:u"}.items():
                monkeypatch.setattr(dashboard_finops, name, stub)
            answer = await dashboard_finops.dashboard_costs_lease_release(
                run_id=run_id, request=SimpleNamespace(form=form), session=session, state_store=store)
            if answer.status_code == 409:
                assert b"run_currently_running" in answer.body
                raise HTTPException(status_code=409, detail={"code": "run_currently_running"})
            assert answer.status_code == 303

        async def release(session: AsyncSession) -> None:
            if entry == "dashboard":
                return await dashboard_release(session)
            auth = AuthContext(enabled=True, tenant_id="t1", role="operator", key_id="k1", source="database")
            await post_release_cost_lease(
                run_id=run_id, payload=TokenLeaseReleaseRequest(reason="cleanup"), session=session, state_store=store, auth_context=auth)

        answers = await race(engine, factory, worker, release)
        async with factory() as session:
            summary = await session.scalar(select(AgentRun.evaluation_summary).where(AgentRun.run_id == run_id))
        return answers, await state(factory, run_id), summary

    answers, end, summary = _run(migrated_dsn, scenario)
    assert answers == ("ok", "run_currently_running" if claimed == "running" else "ok")
    assert end.status == claimed and summary["result_of"] == "the worker"
    assert end.lease == {"active" if claimed == "running" else "released"}
