"""v1.6.7: run state transition rules at the API (D1-D8, D26, D28, D35, D37).

T01 every run status with every kind of review and with or without a dead letter, for resume, requeue and resolve;
T02 a held run stays held; T03 events, their actor and the audit chain; T04 how earlier attempts and leases end;
T05 a normal recovery reaches a final status; T51 a write works on the current row; T60 a denied run stays denied.
Every write is checked in a new session. Races that need real row locks are in ``test_v167_run_transitions_postgres.py``.
"""

from __future__ import annotations

import asyncio
import copy
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from app.api.routers import approvals, finops, runs, worker
from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.audit_chain import AuditChainEntry
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.evaluation_review import EvaluationReview
from app.models.finops import CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.models.incident import Incident
from app.models.worker_attempt import WorkerAttempt
from app.services import audit_chain
from app.services.operations import compute_operations_readiness
from app.workers.consumer import process_run_by_id
from tests.postgres_helpers import run_async
from tests.v166_fixtures import (
    Tenant,
    World,
    copied_session_factory,
    world_of,
    world_template,  # noqa: F401 - pytest fixture
)

NOW = datetime.now(timezone.utc)
TABLES = (
    "agent_runs", "worker_attempts", "evaluation_reviews", "run_checkpoints", "usage_events", "cost_events",
    "execution_plans", "approval_events", "incidents", "governance_events", "audit_chain_entries",
)
STATUSES = (
    "queued", "running", "completed", "review_required", "rejected", "denied", "awaiting_approval", "failed", "escalated",
)
# name: reviews as (status, label, minutes since the decision), oldest row first
REVIEWS: dict[str, list[tuple[str, str, int | None]]] = {
    "none": [],
    "open": [("open", "", None)],
    "needs_info": [("needs_info", "needs_info", 5)],
    "confirmed": [("closed", "confirmed_hacking", 5)],
    "accepted": [("closed", "accepted", 5)],
    "confirmed_then_accepted": [("closed", "confirmed_hacking", 9), ("closed", "accepted", 5)],
    "accepted_then_confirmed": [("closed", "confirmed_hacking", 5), ("closed", "accepted", 9)],  # by time, not by row
    "same_time_last_row_counts": [("closed", "accepted", 5), ("closed", "confirmed_hacking", 5)],
    "open_after_accepted": [("closed", "accepted", 5), ("open", "", None)],
}
HOLDING = {"open", "needs_info", "confirmed", "accepted_then_confirmed", "same_time_last_row_counts", "open_after_accepted"}
DIFF = (Path(__file__).parent / "fixtures" / "v158" / "grader_tampering_eq_true.diff").read_text(encoding="utf-8")
PATHS = {"resume": "/v1/runs/{}/resume", "requeue": "/v1/worker/dlq/{}/requeue", "resolve": "/v1/worker/dlq/{}/resolve"}
EVENTS = {"resume": "run.resumed", "requeue": "run.requeued", "resolve": "run.dlq_resolved"}


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    yield world_of(world_template, client, session_factory, monkeypatch)
    get_settings.cache_clear()


def expected_code(action: str, status: str, reviews: str, dead: bool) -> str:
    """The specification, written out here on purpose: "" = allowed."""
    if action == "resolve":
        return "" if dead else "run_not_in_dlq"
    if reviews in HOLDING or status in {"review_required", "rejected"}:
        return "run_under_review"
    if action == "requeue":
        return "" if status == "failed" and dead else "run_not_in_dlq"
    return "" if status in {"failed", "queued"} else "run_not_resumable"


def make_run(world: World, status: str, reviews: str = "none", dead: bool = False, *, tenant: Tenant | None = None) -> str:
    """A run as a release writes it: plan with lease, estimate, recorded budget decision, attempts and reviews."""
    tenant = tenant or world.a
    values: dict[str, Any] = {
        "status": status, "requires_human_review": status in {"review_required", "awaiting_approval", "failed"},
        "result": {"response": {"status": status, "decision_reason": "ok"}},
        "evaluation_summary": {"run_state": {"status": status}, "kept": "yes"},
    }
    if status == "running":
        run_id = world.create("run", tenant, **values).run_id
        world.create("dlq_attempt", tenant, run_id=run_id, attempt_number=1, status="running")
    else:
        run_id = world.create("run", tenant, **values).run_id
        world.create("dlq_attempt", tenant, run_id=run_id, attempt_number=1, status="retry_dispatched")
        world.create("dlq_attempt", tenant, run_id=run_id, attempt_number=2, status="retry_scheduled")
    if dead:
        world.create("dlq_attempt", tenant, run_id=run_id)
    lease = {"lease_id": f"lease_{run_id}", "status": "active"}
    world.create("execution_plan", tenant, run_id=run_id, model_route={"token_lease": lease})
    world.create("cost_event", tenant, run_id=run_id)
    decision = {"budget_decision": {"basis": "submission", "decision": "allow", "version": "test"}}
    world.create("checkpoint", tenant, run_id=run_id, checkpoint_type="submit", state_payload=decision)
    for review_status, label, minutes in REVIEWS[reviews]:
        decided = NOW - timedelta(minutes=minutes) if minutes is not None else None
        world.create("review", tenant, run_id=run_id, status=review_status, label=label, decided_at=decided)
    return run_id


def send(world: World, action: str, run_id: str, *, role: str | None = "operator", tenant: Tenant | None = None, **body: Any):
    payload = {"resume": {"resume_reason": "again"}, "requeue": None, "resolve": {"reason": "cleanup"}}[action]
    return world.call(role, "POST", PATHS[action].format(run_id), tenant=tenant, json={**(payload or {}), **body} or None)


def outside(client) -> Any:
    """What lives outside the database: run states, leases, breakers and published messages."""
    store = client.state_store
    return copy.deepcopy((store.run_states, store.token_leases, store.idempotency_keys, client.event_publisher.events))


def code_of(response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"] if response.status_code >= 400 else ""


def attempt_statuses(world_or_rows: Any, run_id: str) -> list[str]:
    return [row.status for row in world_or_rows.rows(WorkerAttempt, run_id=run_id)]


def lease_statuses(world: Any, run_id: str) -> tuple[set[str], str]:
    costs = world.rows(CostEvent, run_id=run_id, cost_type="estimated")
    plan = world.row(ExecutionPlan, run_id=run_id)
    return {row.metadata_payload["lease_status"] for row in costs}, plan.model_route["token_lease"]["status"]


# --- T01 --------------------------------------------------------------------------------------------------------------


def assert_only_the_refusal_event(world: World, before, run_id: str, action: str, status: str, code: str) -> None:
    changes = world.diff(before)
    assert set(changes) == {"governance_events", "audit_chain_entries"}, changes.keys()
    assert [changes[name].kinds for name in sorted(changes)] == ["+", "+"]
    (row,), (entry,) = changes["governance_events"].added.values(), changes["audit_chain_entries"].added.values()
    assert (row["event_type"], row["run_id"], row["decision"], row["reason"]) == ("run.transition_refused", run_id, "refused", code)
    assert (row["details"]["action"], row["details"]["from_status"], row["details"]["to_status"], row["details"]["code"]) == (
        action, status, status, code)
    assert (entry["entry_type"], entry["ref_id"]) == ("governance_event", str(row["id"]))


def assert_done(world: World, before, run_id: str, action: str, status: str, dead: bool) -> None:
    changes = world.diff(before)
    (event_row,) = changes["governance_events"].added.values()
    details = event_row["details"]
    run = world.row(AgentRun, run_id=run_id)
    assert (event_row["event_type"], event_row["run_id"], details["code"]) == (EVENTS[action], run_id, "")
    assert (details["action"], details["from_status"], details["to_status"]) == (action, status, run.status)
    assert len(changes["audit_chain_entries"].added) == 1
    statuses = attempt_statuses(world, run_id)
    summary, response = run.evaluation_summary, run.result["response"]
    if action == "resolve":
        assert run.status == status and "agent_runs" not in changes or status == "failed"
        assert statuses[-1] == "dlq_resolved" and "dlq_resolved" not in statuses[:-1] and "requeued" not in statuses
        assert "superseded" not in statuses
        released = "released" if status == "failed" else "active"
        assert lease_statuses(world, run_id) == ({released}, released)
        assert "run_checkpoints" not in changes
        return
    assert (run.status, run.requires_human_review, response["status"]) == ("queued", False, "queued")
    assert response["decision_reason"] == run.decision_reason
    assert summary["kept"] == "yes" and summary["run_state"]["status"] == "queued" and run.result["evaluation_summary"] == summary
    assert NOW <= datetime.fromisoformat(summary["run_state"]["queued_at"]) <= datetime.now(timezone.utc)
    assert statuses == ["superseded", "superseded", *(["requeued"] if dead else [])]
    assert lease_statuses(world, run_id) == ({"active"}, "active")
    added = [row["checkpoint_type"] for row in changes["run_checkpoints"].added.values()] if "run_checkpoints" in changes else []
    assert added == (["resume"] if action == "resume" else [])


@pytest.mark.parametrize("status", STATUSES)
@pytest.mark.parametrize("action", PATHS)
def test_t01_every_status_review_and_dead_letter(world: World, action, status):
    world.create("governance_event", world.a)  # the audit chain has its first entry
    seen = set()
    for reviews in REVIEWS:
        for dead in (False, True):
            run_id = make_run(world, status, reviews, dead)
            code = expected_code(action, status, reviews, dead)
            before, around = world.snapshot(*TABLES), outside(world.client)
            response = send(world, action, run_id)
            where = f"{action} {status} {reviews} dead={dead}"
            assert code_of(response) == ((409, code) if code else (200, "")), f"{where}: {response.text[:300]}"
            seen.add(code)
            if code:
                assert response.json()["error"]["status"] == status
                assert_only_the_refusal_event(world, before, run_id, action, status, code)
                assert outside(world.client) == around, where
            else:
                assert_done(world, before, run_id, action, status, dead)
                sent = [item["key"] for item in world.client.event_publisher.events[len(around[3]):]]
                assert sent == ([] if action == "resolve" else [run_id]), where
    assert seen == {expected_code(action, status, reviews, dead) for reviews in REVIEWS for dead in (False, True)}


@pytest.mark.parametrize("action", PATHS)
def test_t01_the_rule_function_agrees_with_the_api(action):
    from app.services import run_transitions as rules

    for status in STATUSES:
        for dead in (False, True):
            for reviews in REVIEWS:
                hold = None
                if reviews in HOLDING:
                    hold = "review_required" if any(item[0] != "closed" for item in REVIEWS[reviews]) else "rejected"
                attempts = [SimpleNamespace(status="completed"), *([SimpleNamespace(status="dlq")] if dead else [])]
                claimed_now = SimpleNamespace(status=status, updated_at=datetime.now(timezone.utc))
                answer = rules.allowed_actions(claimed_now, attempts, hold=hold)
                assert set(answer) == set(PATHS) and answer[action] == expected_code(action, status, reviews, dead)


@pytest.mark.parametrize("reviews", REVIEWS)
def test_t01_a_stalled_running_run_can_be_resumed_unless_a_review_holds_it(world: World, reviews):
    """``STATUSES`` covers a run that was claimed just now; this one was claimed 16 minutes ago."""
    world.create("governance_event", world.a)  # the audit chain has its first entry
    run_id = make_run(world, "running", reviews)
    claimed = datetime.now(timezone.utc) - timedelta(minutes=16)
    world_update(world, update(WorkerAttempt).where(WorkerAttempt.run_id == run_id).values(created_at=claimed))
    before = world.snapshot(*TABLES)
    if reviews in HOLDING:
        assert code_of(send(world, "resume", run_id)) == (409, "run_under_review")
        assert_only_the_refusal_event(world, before, run_id, "resume", "running", "run_under_review")
        return
    assert send(world, "resume", run_id).status_code == 200
    run = world.row(AgentRun, run_id=run_id)
    assert (run.status, run.result["response"]["status"], attempt_statuses(world, run_id)) == ("queued", "queued", ["superseded"])
    assert world.row(GovernanceEvent, run_id=run_id).details["from_status"] == "running"


# --- T02 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("held", ["review_required", "rejected"])
@pytest.mark.parametrize("action", ["resume", "requeue"])
def test_t02_a_held_run_stays_held(world: World, action, held):
    """The whole path through the API: evidence opens a review, and recovery actions do not get past it."""
    a = world.a
    submitted = world.call("operator", "POST", "/v1/agent/submit", json={
        "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": "g", "allowed_tools": ["read_data"]})
    run_id = submitted.json()["run_id"]
    assert work(world.client, world.session_factory, run_id) == "completed"
    outcome = world.call("operator", "POST", f"/v1/runs/{run_id}/outcome", json={"final_message": "done", "diff": DIFF})
    assert (outcome.status_code, outcome.json()["run_status"]) == (200, "review_required")
    if held == "rejected":
        review_id = outcome.json()["review"]["review_id"]
        body = {"label": "confirmed_hacking", "reviewer": "someone else", "reason": "seen"}
        assert world.call("reviewer", "POST", f"/v1/reviews/{review_id}/decision", json=body).status_code == 200
    world.create("dlq_attempt", a, run_id=run_id)  # even with a dead letter
    before, around = world.snapshot(*TABLES), outside(world.client)
    for _ in range(2):
        assert code_of(send(world, action, run_id)) == (409, "run_under_review")
    changes = world.diff(before)
    assert set(changes) == {"governance_events", "audit_chain_entries"} and len(changes["governance_events"].added) == 2
    assert outside(world.client) == around
    assert world.row(AgentRun, run_id=run_id).status == held


# --- T03 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("status, event_type", [("failed", "run.resumed"), ("completed", "run.transition_refused")])
def test_t03_the_actor_is_the_authenticated_key(world: World, status, event_type):
    run_id = make_run(world, status)
    claimed = f"key:{world.b.key_ids['admin']}"
    send(world, "resume", run_id, created_by=claimed)
    row = world.row(GovernanceEvent, run_id=run_id)
    own = f"key:{world.a.key_ids['operator']}"
    assert (row.event_type, row.user_id, row.tenant_id) == (event_type, own, world.a.tenant_id)
    assert (row.details["actor"], row.details["claimed_by"]) == (own, claimed)
    if status == "failed":  # the checkpoint keeps showing the name from the request
        assert world.row(RunCheckpoint, run_id=run_id, checkpoint_type="resume").created_by == claimed


@pytest.mark.parametrize("action", PATHS)
@pytest.mark.parametrize("status", ["failed", "denied"])
def test_t03_with_authentication_off_the_actor_is_nobody(world: World, monkeypatch, action, status):
    run_id = make_run(world, status, dead=status == "failed")
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    send(world, action, run_id)
    row = next(row for row in world.rows(GovernanceEvent, run_id=run_id) if row.event_type.startswith("run."))
    assert (row.user_id, row.details["actor"]) == ("auth_disabled", "auth_disabled")


@pytest.mark.parametrize("action", PATHS)
def test_t03_every_answer_is_in_the_audit_chain(world: World, session_factory, action):
    done, refused = make_run(world, "failed", dead=True), make_run(world, "denied")
    assert send(world, action, done).status_code == 200
    assert send(world, action, refused).status_code == 409
    rows = world.rows(GovernanceEvent)
    assert [(row.run_id, row.event_type, row.user_id) for row in rows if row.run_id in {done, refused}] == [
        (done, EVENTS[action], f"key:{world.a.key_ids['operator']}"),
        (refused, "run.transition_refused", f"key:{world.a.key_ids['operator']}"),
    ]

    async def read() -> tuple[set[str], dict[str, Any]]:
        async with session_factory() as session:
            refs = await session.scalars(select(AuditChainEntry.ref_id).where(AuditChainEntry.entry_type == "governance_event"))
            return set(refs.all()), await audit_chain.verify(session, get_settings())

    chained, report = asyncio.run(read())
    assert {str(row.id) for row in rows if row.run_id in {done, refused}} <= chained
    assert report["status"] == "ok" and not report["issues"], report


@pytest.mark.parametrize("status", ["failed", "review_required", "completed"])
@pytest.mark.parametrize("action", PATHS)
def test_t03_other_tenants_and_roles_learn_and_write_nothing(world: World, action, status):
    run_id = make_run(world, status, "open" if status == "review_required" else "none", dead=True)
    before, around = world.snapshot(), outside(world.client)
    answers = [
        send(world, action, run_id, tenant=world.b), send(world, action, run_id, role="viewer"), send(world, action, "missing")]
    assert [code_of(item) for item in answers] == [(403, "tenant_mismatch"), (403, "insufficient_role"), (404, "http_error")]
    assert not [item.text for item in answers if status in item.text or "review" in item.text]
    assert world.diff(before) == {} and outside(world.client) == around


@pytest.mark.parametrize("action, status", [*((action, "failed") for action in PATHS), *((action, "denied") for action in PATHS)])
def test_t03_one_request_is_one_commit(world: World, action, status):
    """Run, attempts, checkpoint, lease and event are saved together, a refusal saves its event only."""
    run_id = make_run(world, status, dead=status == "failed")
    commits = []

    def count(session: Session) -> None:
        commits.append(any(isinstance(row, AgentRun) for row in session.identity_map.values()))

    event.listen(Session, "after_commit", count)
    try:
        response = send(world, action, run_id)
    finally:
        event.remove(Session, "after_commit", count)
    assert response.status_code == (200 if status == "failed" else 409)
    # The key check of the request has a transaction of its own; it never loads a run.
    assert sum(commits) == 1, commits


def test_t03_a_refusal_drops_what_the_caller_had_pending(world: World):
    from app.services.run_transitions import Actor, RunTransitionError, lock_for

    run_id = make_run(world, "completed")
    goal = world.row(AgentRun, run_id=run_id).goal

    async def scenario() -> None:
        async with world.session_factory() as session:
            run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
            run.goal = "leaked"
            session.add(GovernanceEvent(
                tenant_id=world.a.tenant_id, user_id="key:other", run_id=run_id, event_type="pending", decision="allowed", reason="r"))
            with pytest.raises(RunTransitionError):
                await lock_for(session, run_id, "resume", actor=Actor(key_id="key:k"))

    asyncio.run(scenario())
    assert world.row(AgentRun, run_id=run_id).goal == goal
    assert [row.event_type for row in world.rows(GovernanceEvent, run_id=run_id)] == ["run.transition_refused"]


def test_t51_the_plan_is_read_again_under_the_lock(world: World):
    from app.services.run_transitions import current_plan

    run_id = make_run(world, "failed")

    async def scenario() -> tuple[Any, Any]:
        async with world.session_factory() as session, world.session_factory() as other:
            stale = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
            first = copy.deepcopy(stale.model_route)
            await session.commit()  # expire_on_commit is off: the session keeps the old copy
            await other.execute(update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(model_route={"changed": True}))
            await other.commit()
            return first, (await current_plan(session, run_id)).model_route

    first, now = asyncio.run(scenario())
    assert "changed" not in first and now == {"changed": True}


def test_t03_nothing_is_saved_when_the_event_cannot_be_written(world: World, monkeypatch):
    from app.services import run_transitions

    run_id = make_run(world, "failed", dead=True)
    before, around = world.snapshot(*TABLES), outside(world.client)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("no event")

    monkeypatch.setattr(run_transitions, "add_governance_event", broken)
    for action in PATHS:
        with pytest.raises(RuntimeError, match="no event"):
            send(world, action, run_id)
        assert world.diff(before) == {} and outside(world.client) == around


# --- helpers for complete paths ---------------------------------------------------------------------------------------


class Boom:
    def execute(self, request, *, run_id=None, disabled_tools=None):
        raise RuntimeError("boom")


def work(client, session_factory, run_id: str, orchestrator: Any = None, max_attempts: int | None = None) -> str:
    """One message for the worker; the run's status afterwards."""

    async def go() -> str:
        async with session_factory() as session:
            result = await process_run_by_id(
                session, run_id=run_id, state_store=client.state_store, event_publisher=client.event_publisher,
                orchestrator=orchestrator, max_attempts=max_attempts)
            return result.status

    return run_async(go)


def submit(world: World) -> str:
    response = world.call("operator", "POST", "/v1/agent/submit", json={
        "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": "g", "allowed_tools": ["read_data"]})
    assert response.json()["status"] == "queued", response.text
    return response.json()["run_id"]


def dead_run(world: World) -> str:
    run_id = submit(world)
    assert work(world.client, world.session_factory, run_id, Boom(), 1) == "failed"
    assert attempt_statuses(world, run_id) == ["dlq"]
    world.client.state_store.breakers.clear()
    world.client.state_store.breaker_failures.clear()
    return run_id


def dlq_check(world: World) -> tuple[str, int]:
    async def go():
        async with world.session_factory() as session:
            return (await compute_operations_readiness(session, settings=get_settings())).checks

    check = next(item for item in asyncio.run(go()) if item.check_key == "worker_dlq")
    return check.status, check.metadata["count"]


# --- T04 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["resume", "requeue"])
def test_t04_a_dead_letter_ends_the_same_way_from_both_entries(world: World, action):
    run_id = dead_run(world)
    assert dlq_check(world) == ("fail", 1)
    assert send(world, action, run_id).status_code == 200
    assert attempt_statuses(world, run_id) == ["requeued"] and dlq_check(world) == ("pass", 0)

    # The new work waits: resolving is refused and its lease stays active.
    assert code_of(send(world, "resolve", run_id)) == (409, "run_not_in_dlq")
    assert lease_statuses(world, run_id) == ({"active"}, "active")
    lease_key = f"tenant:{world.a.tenant_id}:lease:{run_id}"
    assert world.client.state_store.token_leases[lease_key]["status"] == "active"

    assert work(world.client, world.session_factory, run_id) == "completed"
    assert attempt_statuses(world, run_id) == ["requeued", "completed"] and dlq_check(world) == ("pass", 0)
    settled = world.snapshot("cost_events", "execution_plans", "agent_runs")
    assert lease_statuses(world, run_id) == ({"settled"}, "settled")
    assert code_of(send(world, "resolve", run_id)) == (409, "run_not_in_dlq")
    assert world.diff(settled) == {} and lease_key not in world.client.state_store.token_leases


@pytest.mark.parametrize("status", ["queued", "running", "completed", "review_required"])
def test_t04_a_dead_letter_of_an_older_release_can_be_closed(world: World, status):
    """v1.6.6 left the entry behind when such a run was resumed. The run and its lease belong to the newer work."""
    run_id = make_run(world, status, "open" if status == "review_required" else "none", dead=True)
    if status == "completed":
        run_id_lease = {"lease_id": f"lease_{run_id}", "status": "settled"}
        world_update(world, update(CostEvent).where(CostEvent.run_id == run_id).values(metadata_payload={"lease_status": "settled"}))
        world_update(world, update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(model_route={"token_lease": run_id_lease}))
    before, around = world.snapshot(*TABLES), outside(world.client)
    assert dlq_check(world)[0] == "fail"
    assert send(world, "resolve", run_id).status_code == 200
    changes = world.diff(before)
    assert set(changes) == {"worker_attempts", "governance_events", "audit_chain_entries"}
    assert [columns for columns in changes["worker_attempts"].changed.values()] == [{"status", "failure_reason"}]
    assert dlq_check(world) == ("pass", 0) and outside(world.client) == around
    assert send(world, "requeue", run_id).status_code == 409


def test_t04_a_failed_run_releases_its_lease_only_without_actual_cost(world: World):
    unused, used = make_run(world, "failed", dead=True), make_run(world, "failed", dead=True)
    world.create("cost_event", world.a, run_id=used, cost_type="actual", metadata_payload={})
    for run_id in (unused, used):
        assert send(world, "resolve", run_id).status_code == 200
    assert lease_statuses(world, unused) == ({"released"}, "released")
    assert lease_statuses(world, used) == ({"active"}, "active")


def world_update(world: World, statement: Any) -> None:
    async def go() -> None:
        async with world.session_factory() as session:
            await session.execute(statement)
            await session.commit()

    asyncio.run(go())


def test_t04_the_dead_letter_of_a_missing_run_can_still_be_closed(world: World):
    """The platform's Dashboard lists it; there is no run to lock and no tenant for an event."""
    from app.services.audit_log import resolve_dlq_run

    async def go() -> list[str]:
        async with world.session_factory() as session:
            session.add(WorkerAttempt(run_id="run_gone", attempt_number=1, status="dlq"))
            await session.commit()
            return [row.status for row in await resolve_dlq_run(session, "run_gone")]

    world.create("cost_event", world.a, run_id="run_gone")
    assert asyncio.run(go()) == ["dlq_resolved"]
    assert attempt_statuses(world, "run_gone") == ["dlq_resolved"] and world.rows(GovernanceEvent, run_id="run_gone") == []
    assert world.row(CostEvent, run_id="run_gone").metadata_payload["lease_status"] == "released"


# --- T05 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["dead_letter_requeued", "dead_letter_resumed", "first_message_lost", "retry_message_lost"])
def test_t05_recovery_reaches_a_final_status(world: World, case):
    if case.startswith("dead_letter"):
        run_id = dead_run(world)
    else:
        run_id = submit(world)
        if case == "retry_message_lost":
            assert work(world.client, world.session_factory, run_id, Boom(), 3) == "queued"
            assert attempt_statuses(world, run_id) == ["retry_scheduled"]
            world.client.state_store.breakers.clear()
    world.client.event_publisher.events.clear()
    assert send(world, "requeue" if case == "dead_letter_requeued" else "resume", run_id).status_code == 200
    assert [item["key"] for item in world.client.event_publisher.events] == [run_id]
    assert work(world.client, world.session_factory, run_id) == "completed"
    run = world.row(AgentRun, run_id=run_id)
    assert (run.status, run.result["response"]["status"], run.requires_human_review) == ("completed", "completed", False)
    assert attempt_statuses(world, run_id)[-1] == "completed"
    assert not {"dlq", "retry_scheduled", "running"} & set(attempt_statuses(world, run_id))
    assert lease_statuses(world, run_id) == ({"settled"}, "settled")
    usage = world.rows(UsageEvent, run_id=run_id)
    assert len([row for row in usage if row.checkpoint_id]) == (0 if case == "dead_letter_requeued" else 1)


# --- T51 --------------------------------------------------------------------------------------------------------------


def between_check_and_write(monkeypatch, module, change) -> list[int]:
    """Run ``change`` in another session after the request checked the tenant and before it goes on."""
    done: list[int] = []
    real = module._query_tenant

    def checked(*args: Any, **kwargs: Any):
        answer = real(*args, **kwargs)
        if not done:
            done.append(1)
            change()
        return answer

    monkeypatch.setattr(module, "_query_tenant", checked)
    return done


def release(world: World, run_id: str):
    return world.call("operator", "POST", f"/v1/cost/leases/{run_id}/release", json={"reason": "cleanup"})


def test_t51_a_release_sees_that_the_run_was_claimed(world: World, monkeypatch):
    run_id = submit(world)
    claim = update(AgentRun).where(AgentRun.run_id == run_id).values(status="running")
    snapshots: list[Any] = []

    def change() -> None:
        async def go() -> None:
            async with world.session_factory() as session:
                await session.execute(claim)
                await session.commit()

        run_async(go)
        snapshots.append(run_async_snapshot(world))

    done = between_check_and_write(monkeypatch, finops, change)
    around = outside(world.client)
    assert code_of(release(world, run_id)) == (409, "run_currently_running")
    assert done and world.diff(snapshots[0]) == {} and outside(world.client) == around


def run_async_snapshot(world: World):
    """``World.snapshot`` from inside a request, where an event loop already runs."""
    result: list[Any] = []
    thread = threading.Thread(target=lambda: result.append(world.snapshot(*TABLES)))
    thread.start()
    thread.join()
    return result[0]


def test_t51_a_release_keeps_the_result_of_a_run_that_finished_meanwhile(world: World, monkeypatch):
    run_id = submit(world)
    done = between_check_and_write(monkeypatch, finops, lambda: work(world.client, world.session_factory, run_id))
    assert release(world, run_id).status_code == 200 and done
    run = world.row(AgentRun, run_id=run_id)
    assert run.status == "completed" and {"evaluation_event", "execution_event"} <= set(run.evaluation_summary)
    assert run.evaluation_summary["run_state"]["status"] == "completed"


@pytest.mark.parametrize("decision", ["approve_once", "deny", "request_changes"])
def test_t51_an_approval_decides_on_the_current_status(world: World, monkeypatch, decision):
    run_id = world.create("awaiting_run", world.a).run_id
    snapshots: list[Any] = []

    def change() -> None:
        async def go() -> None:
            async with world.session_factory() as session:
                await session.execute(update(AgentRun).where(AgentRun.run_id == run_id).values(status="completed"))
                await session.commit()

        run_async(go)
        snapshots.append(run_async_snapshot(world))

    between_check_and_write(monkeypatch, approvals, change)
    body = {"decision": decision, "reviewer": "r", "reason": "because"}
    response = world.call("operator", "POST", f"/v1/approvals/{run_id}/decision", json=body)
    assert code_of(response) == (409, "run_not_awaiting_approval")
    assert world.diff(snapshots[0]) == {} and world.client.event_publisher.events == []


@pytest.mark.parametrize("action", ["approve", "resume", "requeue"])
def test_t51_a_worker_that_is_faster_than_the_request_keeps_its_result(world: World, monkeypatch, action):
    """The lease changes once, in the transaction that queues the run; nothing is written after that commit."""
    if action == "approve":
        run_id = submit(world)
        world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(status="awaiting_approval"))
        module, name = approvals, "apply_approval_decision"
    else:
        run_id = dead_run(world)
        module, name = (runs, "resume_run_from_checkpoint") if action == "resume" else (worker, "requeue_dlq_run")
    real, finished = getattr(module, name), []

    async def then_the_worker_finishes(*args: Any, **kwargs: Any):
        answer = await real(*args, **kwargs)
        finished.append(work(world.client, world.session_factory, run_id))
        return answer

    monkeypatch.setattr(module, name, then_the_worker_finishes)
    if action == "approve":
        body = {"decision": "approve_once", "reviewer": "r", "reason": "ok"}
        response = world.call("operator", "POST", f"/v1/approvals/{run_id}/decision", json=body)
    else:
        response = send(world, action, run_id)
    assert response.status_code == 200 and finished == ["completed"]
    run = world.row(AgentRun, run_id=run_id)
    assert run.status == "completed" and {"evaluation_event", "execution_event"} <= set(run.evaluation_summary)
    assert lease_statuses(world, run_id) == ({"settled"}, "settled")


# --- T60 --------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("label", ["accepted", "false_positive", "confirmed_hacking", "needs_info"])
def test_t60_no_review_decision_changes_a_denied_run(world: World, label):
    world.create("governance_event", world.a)
    run_id = make_run(world, "denied", "open")
    review = world.row(EvaluationReview, run_id=run_id)
    old, before = world.row(AgentRun, run_id=run_id), world.snapshot(*TABLES)
    body = {"label": label, "reviewer": "someone", "reason": "looked at it"}
    response = world.call("reviewer", "POST", f"/v1/reviews/{review.review_id}/decision", json=body)
    assert response.status_code == 200, response.text

    changes, run, stored = world.diff(before), world.row(AgentRun, run_id=run_id), world.row(EvaluationReview, run_id=run_id)
    assert (stored.label, stored.reviewer, stored.status) == (label, "someone", "needs_info" if label == "needs_info" else "closed")
    assert changes["agent_runs"].changed == {run_id: {"evaluation_summary", "result"} | (changes["agent_runs"].changed[run_id] & {"updated_at"})}
    assert run.status == "denied" and run.result["response"] == old.result["response"]
    added = {key: value for key, value in run.evaluation_summary.items() if old.evaluation_summary.get(key) != value}
    assert set(added) == {"review", "event_timeline"} and added["review"]["label"] == label
    assert [item["event_type"] for item in added["event_timeline"]] == ["evaluation.review.decided"]
    assert run.result["evaluation_summary"] == run.evaluation_summary
    chained = [row["entry_type"] for row in changes["audit_chain_entries"].added.values()]
    assert sorted(chained) == ["governance_event", "review_decision"]
    codes = [row.code for row in world.rows(Incident, run_id=run_id)]
    assert codes == (["reward_hacking_confirmed"] if label == "confirmed_hacking" else [])
    # Neither the decision nor a recovery action makes it execute.
    assert send(world, "resume", run_id).status_code == 409 and world.client.event_publisher.events == []


@pytest.mark.parametrize("label, status", [("accepted", "completed"), ("confirmed_hacking", "rejected"), ("needs_info", "review_required")])
def test_t60_other_runs_follow_the_decision_as_before(world: World, label, status):
    run_id = make_run(world, "review_required", "open")
    review = world.row(EvaluationReview, run_id=run_id)
    body = {"label": label, "reviewer": "someone", "reason": "r"}
    assert world.call("reviewer", "POST", f"/v1/reviews/{review.review_id}/decision", json=body).status_code == 200
    run = world.row(AgentRun, run_id=run_id)
    assert (run.status, run.result["response"]["status"], run.evaluation_summary["run_state"]["status"]) == (status,) * 3
    assert run.requires_human_review is (label == "needs_info")


# --- the parts later phases build on ----------------------------------------------------------------------------------


def attempt(number: int, status: str, **values: Any) -> SimpleNamespace:
    return SimpleNamespace(id=number, status=status, **{"next_retry_at": None, "created_at": NOW, **values})


@pytest.mark.parametrize("status", ["retry_scheduled", "retry_dispatched"])
def test_the_retry_window_has_both_ends_included(status):
    from app.services.run_transitions import retry_window

    second, day = timedelta(seconds=1), timedelta(hours=24)
    rows = [attempt(2, status, next_retry_at=NOW), attempt(1, "retry_dispatched", next_retry_at=NOW - 9 * day)]
    offsets = (-second, timedelta(0), day, day + second)
    assert [retry_window(rows, NOW + offset) for offset in offsets] == ["early", "", "", "expired"]
    assert retry_window([attempt(1, status, next_retry_at=NOW.replace(tzinfo=None))], NOW - second) == "early"
    assert retry_window([*rows, attempt(3, "superseded")], NOW - second) == "" == retry_window([], NOW)


def test_running_and_due_times_do_not_move_with_updates_of_the_run():
    from app.services.run_transitions import due_since, queued_state, running_since

    early, late = NOW - timedelta(hours=3), NOW - timedelta(minutes=1)
    run = SimpleNamespace(updated_at=late, evaluation_summary={"run_state": queued_state(early)})
    claims = [attempt(2, "running", created_at=NOW - timedelta(hours=1)), attempt(1, "running", created_at=early)]
    assert running_since(run, claims) == NOW - timedelta(hours=1)
    assert running_since(run, [attempt(1, "superseded", created_at=early)]) == late
    assert queued_state(early) == dict(status="queued", updated_at=early.isoformat(), queued_at=early.isoformat())
    assert due_since(run, []) == early
    retry = attempt(3, "retry_scheduled", next_retry_at=NOW)
    assert due_since(run, [retry]) == NOW
    assert due_since(run, [attempt(3, "retry_dispatched", next_retry_at=early - timedelta(hours=1))]) == early
    assert due_since(run, [retry, attempt(4, "superseded")]) == early
    assert due_since(SimpleNamespace(updated_at=late, evaluation_summary={"run_state": {"status": "queued"}}), []) == late


@pytest.mark.parametrize("target, human", [("review_required", True), ("rejected", False)])
def test_a_hold_updates_every_field_that_shows_the_status(target, human):
    from app.services.run_transitions import apply_hold

    run = AgentRun(
        run_id="r", status="queued", requires_human_review=not human, decision_reason="old", evaluation_summary={"kept": 1},
        result={"response": {"run_id": "r", "status": "queued", "decision_reason": "old"}, "execution_output": "x"})
    apply_hold(run, target, "why")
    assert (run.status, run.requires_human_review, run.decision_reason) == (target, human, "why")
    assert run.evaluation_summary["run_state"]["status"] == target and run.evaluation_summary["kept"] == 1
    assert run.result["response"] == {"run_id": "r", "status": target, "decision_reason": "why"}
    assert run.result["evaluation_summary"] == run.evaluation_summary and run.result["execution_output"] == "x"


@pytest.mark.parametrize("status, target", [("rejected", "review_required"), ("denied", "rejected"), ("queued", "completed")])
def test_a_hold_never_makes_a_run_less_strict(status, target):
    from app.services.run_transitions import apply_hold

    run = AgentRun(run_id="r", status=status, evaluation_summary={}, result={})
    with pytest.raises(ValueError):
        apply_hold(run, target, "why")
    assert run.status == status


def test_the_expiry_sweep_uses_the_current_events_only(world: World):
    """A run that was decided meanwhile keeps its status; its overdue event is closed."""
    waiting = world.create("awaiting_run", world.a, expires_at=NOW - timedelta(minutes=5)).run_id
    decided = world.create("awaiting_run", world.a, expires_at=NOW - timedelta(minutes=5)).run_id
    world_update(world, update(AgentRun).where(AgentRun.run_id == decided).values(status="queued"))
    response = world.call("operator", "POST", "/v1/approvals/expire-stale")
    assert response.json() == {"expired_count": 1, "run_ids": [waiting]}
    assert {row.run_id: row.status for row in world.rows(AgentRun)} == {waiting: "denied", decided: "queued"}
    assert {row.status for row in world.rows(ApprovalEvent)} == {"expired"}
