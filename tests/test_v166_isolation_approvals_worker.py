"""v1.6.6 D5a (1), (2), (4), (9): approvals and the worker DLQ stay inside the caller's tenant.

Tenant B's keys (and platform keys, which decide and requeue only in their own tenant) act on tenant A's rows. A refused
write must leave every table, the run state store and the published events as they were.
"""

from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import select

from app.api.routers import approvals, worker
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.control_plane import ExecutionPlan
from app.models.finops import CostEvent
from app.models.incident import Incident
from app.models.worker_attempt import WorkerAttempt
from app.services.audit_log import expire_stale_approvals, list_worker_attempts
from tests.v166_fixtures import LONG_AGO, SLUG_A, Change, Made, Tenant, World, world  # noqa: F401 - pytest fixture

PLATFORM = ("admin", "super_admin")
WRITERS = ("operator", *PLATFORM)  # operator is the only delegable role these writes admit
DLQ_READERS = ("viewer", "operator", "reviewer", "tenant_admin", "finops_admin", "auditor")
DECISIONS = {"approve_once": "queued", "deny": "denied", "request_changes": "awaiting_approval"}


def expect(response, status: int, code: str | None = None) -> Any:
    """Assert the exact status and error code; return the body."""
    body = response.json() if response.content else None
    actual = (response.status_code, body["error"]["code"] if response.status_code >= 400 else None)
    assert actual == (status, code), response.text[:600]
    return body


def exact(ids: list[str], expected: set[str]) -> None:
    """The ID set and the count: a duplicate row fails as well."""
    assert (set(ids), len(ids)) == (expected, len(expected))


def decision(kind: str) -> dict[str, str]:
    return {"decision": kind, "reviewer": "r", "reason": "because"}


def with_lease(world: World, entity: str, tenant: Tenant, **overrides: Any) -> Made:  # noqa: F811
    """A run with everything these writes touch: plan with a gate and lease, estimated cost, stored state and lease."""
    made = world.create(entity, tenant, **overrides)
    lease = {"lease_id": f"lease_{made.run_id}", "status": "active"}
    world.create(
        "execution_plan", tenant, run_id=made.run_id, status="requires_approval",
        approval_gates=[{"gate_id": "g", "status": "pending"}], model_route={"token_lease": lease},
    )
    world.create("cost_event", tenant, run_id=made.run_id)

    async def store() -> None:
        await world.client.state_store.set_run_state(made.run_id, "seeded")
        await world.client.state_store.acquire_token_lease({**lease, "tenant_id": tenant.tenant_id, "run_id": made.run_id})

    asyncio.run(store())
    return made


def stored(world: World) -> tuple[Any, ...]:  # noqa: F811
    """Run states, leases and published events, copied."""
    store = world.client.state_store
    return copy.deepcopy((store.run_states, store.token_leases, world.client.event_publisher.events))


def assert_never_mentions(slug: str, changes: dict[str, Change]) -> None:
    assert changes, "nothing changed at all"
    assert not [(table, row) for table, change in changes.items() for row in change.touched if slug in str(row)]


def lease_status(world: World, run_id: str) -> tuple[str, str]:  # noqa: F811
    """The lease in the ledger row and in the plan."""
    plan, cost = world.row(ExecutionPlan, run_id=run_id), world.row(CostEvent, run_id=run_id, cost_type="estimated")
    return cost.metadata_payload["lease_status"], plan.model_route["token_lease"]["status"]


def chained_decisions(world: World) -> list[str]:  # noqa: F811
    """Run IDs of the approval decisions in the audit chain."""
    entries = world.snapshot("audit_chain_entries")["audit_chain_entries"].values()
    return [entry["run_id"] for entry in entries if entry["entry_type"] == "approval_decision"]


# --- a run ID that another tenant's ledger also holds ----------------------------------------------------------------

RELEASES = {
    "deny": ("awaiting_run", {}, lambda run_id: (f"/v1/approvals/{run_id}/decision", decision("deny"))),
    "expire": ("awaiting_run", {"expires_at": LONG_AGO}, lambda run_id: ("/v1/approvals/expire-stale", None)),
    "resolve": ("dlq_attempt", {}, lambda run_id: (f"/v1/worker/dlq/{run_id}/resolve", {"reason": "r"})),
}


@pytest.mark.parametrize("cost_type", ("estimated", "actual"))
@pytest.mark.parametrize("kind", RELEASES)
def test_a_release_leaves_the_ledger_of_another_tenant_alone(world: World, kind, cost_type):  # noqa: F811
    """Run IDs in the ledger come from clients. A foreign row is not released and does not stop the own release."""
    entity, values, request = RELEASES[kind]
    run_id = with_lease(world, entity, world.a, **values).run_id
    foreign = world.create("cost_event", world.b, run_id=run_id, cost_type=cost_type).id
    path, body = request(run_id)
    expect(world.call("operator", "POST", path, json=body), 200)
    status = {row.tenant_id: row.metadata_payload["lease_status"] for row in world.rows(CostEvent, run_id=run_id)}
    assert status == {world.a.tenant_id: "released", world.b.tenant_id: "active"}
    assert world.row(CostEvent, cost_id=foreign).metadata_payload == {"lease_id": f"lease_{run_id}", "lease_status": "active"}
    assert world.row(ExecutionPlan, run_id=run_id).model_route["token_lease"]["status"] == "released"


# --- (9) approval decisions -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", WRITERS)
@pytest.mark.parametrize("kind", DECISIONS)
def test_decision_on_another_tenants_run_saves_nothing(world: World, kind, role):  # noqa: F811
    run = with_lease(world, "awaiting_run", world.a)
    before, before_store = world.snapshot(), stored(world)
    path = f"/v1/approvals/{run.id}/decision"
    expect(world.call(role, "POST", path, tenant=world.b, json=decision(kind)), 403, "tenant_mismatch")
    assert world.diff(before) == {}
    assert stored(world) == before_store
    assert world.row(AgentRun, run_id=run.id).status == "awaiting_approval"
    assert [event.status for event in world.rows(ApprovalEvent, run_id=run.id)] == ["pending"]

    # The same request with a key of the run's own tenant works, so the refusal above was about the tenant.
    assert expect(world.call(role, "POST", path, json=decision(kind)), 200)["status"] == DECISIONS[kind]
    assert world.row(AgentRun, run_id=run.id).status == DECISIONS[kind]
    assert world.row(ApprovalEvent, run_id=run.id, status=kind).reviewer == "r"
    assert chained_decisions(world) == [run.id]
    assert len(world.rows(Incident, run_id=run.id, code="approval_denied")) == (kind == "deny")
    assert lease_status(world, run.id) == (("released",) * 2 if kind == "deny" else ("active",) * 2)
    assert [event["key"] for event in world.client.event_publisher.events] == ([run.id] if kind == "approve_once" else [])
    lease_key = f"tenant:{world.a.tenant_id}:lease:{run.id}"
    assert (lease_key in world.client.state_store.token_leases) == (kind != "deny")
    assert world.client.state_store.run_states[run.id]["status"] == DECISIONS[kind]


@pytest.mark.parametrize("role", WRITERS)
def test_decision_refusal_does_not_tell_the_state_of_another_tenants_run(world: World, role):  # noqa: F811
    run = world.create("run", world.a)
    path = f"/v1/approvals/{run.id}/decision"
    expect(world.call(role, "POST", path, tenant=world.b, json=decision("deny")), 403, "tenant_mismatch")
    expect(world.call(role, "POST", path, json=decision("deny")), 409, "run_not_awaiting_approval")


# --- (1) DLQ requeue, and resolve next to it ------------------------------------------------------------------------


@pytest.mark.parametrize("role", WRITERS)
@pytest.mark.parametrize("action, attempt_status, run_status", [("requeue", "requeued", "queued"), ("resolve", "dlq_resolved", "failed")])
def test_dead_letter_of_another_tenant_is_left_alone(world: World, action, attempt_status, run_status, role):  # noqa: F811
    run = with_lease(world, "dlq_attempt", world.a)
    before, before_store = world.snapshot(), stored(world)
    path = f"/v1/worker/dlq/{run.id}/{action}"
    expect(world.call(role, "POST", path, tenant=world.b), 403, "tenant_mismatch")
    assert world.diff(before) == {}
    assert stored(world) == before_store
    assert (world.row(AgentRun, run_id=run.id).status, world.row(WorkerAttempt, run_id=run.id).status) == ("failed", "dlq")

    expect(world.call(role, "POST", path), 200)
    assert world.row(AgentRun, run_id=run.id).status == run_status
    assert world.row(WorkerAttempt, run_id=run.id).status == attempt_status
    requeued = action == "requeue"
    assert lease_status(world, run.id) == (("active",) * 2 if requeued else ("released",) * 2)
    assert [event["key"] for event in world.client.event_publisher.events] == ([run.id] if requeued else [])


@pytest.mark.parametrize("kind", ["decision", "requeue"])
def test_the_tenant_check_does_not_make_the_write_work_on_old_data(world: World, session_factory, monkeypatch, kind):  # noqa: F811
    """Another session commits between the tenant check and the write: the write sees the committed row."""
    made = world.create("awaiting_run" if kind == "decision" else "dlq_attempt", world.b)
    module, name = (approvals, "apply_approval_decision") if kind == "decision" else (worker, "requeue_dlq_run")
    real = getattr(module, name)

    async def after_another_commit(session, run_id, *args):
        async with session_factory() as other:
            run = await other.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
            run.status, run.evaluation_summary = "queued", {"written_by_other": True}
            await other.commit()
        return await real(session, run_id, *args)

    monkeypatch.setattr(module, name, after_another_commit)
    if kind == "decision":
        response = world.call("operator", "POST", f"/v1/approvals/{made.run_id}/decision", tenant=world.b, json=decision("deny"))
        expect(response, 409, "run_not_awaiting_approval")
    else:
        expect(world.call("operator", "POST", f"/v1/worker/dlq/{made.run_id}/requeue", tenant=world.b), 409, "run_not_in_dlq")
    row = world.row(AgentRun, run_id=made.run_id)
    assert row.status == "queued" and row.evaluation_summary == {"written_by_other": True}


@pytest.mark.parametrize("role", WRITERS)
def test_unknown_and_purged_runs_keep_their_answers(world: World, role):  # noqa: F811
    purged = world.both("tombstone")
    before, before_store = world.snapshot(), stored(world)
    for run_id in ("missing", purged.a.id, purged.b.id):
        expect(world.call(role, "POST", f"/v1/approvals/{run_id}/decision", json=decision("deny")), 404, "http_error")
        expect(world.call(role, "POST", f"/v1/worker/dlq/{run_id}/requeue"), 404, "http_error")
    for run_id, answer in (
        ("missing", (404, "http_error")), (purged.a.id, (410, "run_purged")), (purged.b.id, (403, "tenant_mismatch"))
    ):
        expect(world.call(role, "POST", f"/v1/worker/dlq/{run_id}/resolve"), *answer)
    assert world.diff(before) == {} and stored(world) == before_store


# --- (2) expiry of stale approvals ----------------------------------------------------------------------------------


def _ago(**delta: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def test_operator_expires_only_its_own_stale_approvals(world: World):  # noqa: F811
    stale_a = with_lease(world, "awaiting_run", world.a, expires_at=_ago(minutes=10))
    stale_b = with_lease(world, "awaiting_run", world.b, expires_at=_ago(minutes=5))
    fresh = world.both("awaiting_run")
    before = world.snapshot()
    body = expect(world.call("operator", "POST", "/v1/approvals/expire-stale", tenant=world.b), 200)
    assert body == {"expired_count": 1, "run_ids": [stale_b.id]}

    changes = world.diff(before)
    assert_never_mentions(SLUG_A, changes)
    assert set(changes["agent_runs"].changed) == {stale_b.id}
    assert {row.run_id: row.status for row in world.rows(AgentRun)} == {
        stale_a.id: "awaiting_approval", stale_b.id: "denied", **dict.fromkeys(fresh.ids, "awaiting_approval")}
    assert {row.run_id: (row.status, row.expired) for row in world.rows(ApprovalEvent)} == {
        stale_a.id: ("pending", False), stale_b.id: ("expired", True), **dict.fromkeys(fresh.ids, ("pending", False))}
    assert chained_decisions(world) == [stale_b.id]
    assert (lease_status(world, stale_a.id), lease_status(world, stale_b.id)) == (("active",) * 2, ("released",) * 2)
    store = world.client.state_store
    assert {key: value["status"] for key, value in store.run_states.items()} == {stale_a.id: "seeded", stale_b.id: "denied"}
    assert set(store.token_leases) == {f"tenant:{world.a.tenant_id}:lease:{stale_a.id}"}
    assert world.client.event_publisher.events == []

    # A's item is still there for A, and B has nothing left.
    assert expect(world.call("operator", "POST", "/v1/approvals/expire-stale", tenant=world.b), 200)["run_ids"] == []
    assert expect(world.call("operator", "POST", "/v1/approvals/expire-stale"), 200)["run_ids"] == [stale_a.id]


def test_a_backlog_of_another_tenant_does_not_hide_own_stale_approvals(world: World):  # noqa: F811
    backlog = {world.create("awaiting_run", world.a, expires_at=_ago(days=2, minutes=n)).id for n in range(250)}
    own = world.create("awaiting_run", world.b, expires_at=_ago(minutes=5))
    body = expect(world.call("operator", "POST", "/v1/approvals/expire-stale", tenant=world.b), 200)
    assert body == {"expired_count": 1, "run_ids": [own.id]}
    exact([row.run_id for row in world.rows(ApprovalEvent, status="pending")], backlog)
    exact([row.run_id for row in world.rows(AgentRun, status="awaiting_approval")], backlog)


def test_an_approval_without_a_run_belongs_to_no_tenant(world: World, session_factory):  # noqa: F811
    async def seed() -> None:
        async with session_factory() as session:
            session.add(ApprovalEvent(run_id="run_gone", status="pending", expires_at=LONG_AGO))
            await session.commit()

    asyncio.run(seed())
    assert expect(world.call("operator", "POST", "/v1/approvals/expire-stale"), 200)["run_ids"] == []
    assert world.row(ApprovalEvent, run_id="run_gone").status == "pending"
    assert expect(world.call("admin", "POST", "/v1/approvals/expire-stale"), 200)["run_ids"] == []
    assert world.row(ApprovalEvent, run_id="run_gone").status == "expired"  # the platform sweep, as before


# --- (4) the DLQ list -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", DLQ_READERS)
def test_dlq_list_shows_only_own_attempts(world: World, role):  # noqa: F811
    attempts = world.both("dlq_attempt")
    second = world.create("dlq_attempt", world.b)
    world.create("dlq_attempt", world.b, status="requeued")
    response = world.call(role, "GET", "/v1/worker/dlq", tenant=world.b)
    exact([item["run_id"] for item in expect(response, 200)], {attempts.b.id, second.id})
    assert SLUG_A not in response.text
    exact([item["run_id"] for item in expect(world.call(role, "GET", "/v1/worker/dlq"), 200)], {attempts.a.id})


def test_an_attempt_without_a_run_belongs_to_no_tenant(world: World, session_factory):  # noqa: F811
    async def seed() -> None:
        async with session_factory() as session:
            session.add(WorkerAttempt(run_id="run_gone", attempt_number=1, status="dlq"))
            await session.commit()

    asyncio.run(seed())
    for tenant in (world.a, world.b):
        assert expect(world.call("viewer", "GET", "/v1/worker/dlq", tenant=tenant), 200) == []
    assert [item["run_id"] for item in expect(world.call("admin", "GET", "/v1/worker/dlq"), 200)] == ["run_gone"]


def test_newer_attempts_of_another_tenant_do_not_push_own_ones_out(world: World):  # noqa: F811
    own = world.create("dlq_attempt", world.b, created_at=LONG_AGO)
    newer = {world.create("dlq_attempt", world.a).id for _ in range(101)}
    exact([item["run_id"] for item in expect(world.call("viewer", "GET", "/v1/worker/dlq", tenant=world.b), 200)], {own.id})
    platform = [item["run_id"] for item in expect(world.call("admin", "GET", "/v1/worker/dlq", tenant=world.b), 200)]
    assert len(platform) == len(set(platform)) == 100 and set(platform) < newer


# --- callers that act for the platform keep their global view -------------------------------------------------------


@pytest.mark.parametrize("caller", [*PLATFORM, "auth_off", "dashboard", "service"])
def test_platform_callers_expire_and_list_for_every_tenant(world: World, session_factory, caller):  # noqa: F811
    stale, attempts = world.both("awaiting_run", expires_at=_ago(minutes=5)), world.both("dlq_attempt")
    if caller == "service":

        async def direct() -> tuple[list[str], list[str]]:
            async with session_factory() as session:
                listed = [row.run_id for row in await list_worker_attempts(session, status="dlq")]
                return listed, await expire_stale_approvals(session)

        listed, expired = asyncio.run(direct())
        exact(listed, attempts.ids)
        exact(expired, stale.ids)
    elif caller == "dashboard":
        page = world.client.get("/dashboard/worker")
        assert page.status_code == 200 and all(run_id in page.text for run_id in attempts.ids)
        assert world.client.post("/dashboard/approvals/expire-stale").status_code == 200
    else:
        if caller == "auth_off":
            world.configure(AUTH_ENABLED="false")
        role = None if caller == "auth_off" else caller
        exact([item["run_id"] for item in expect(world.call(role, "GET", "/v1/worker/dlq"), 200)], attempts.ids)
        exact(expect(world.call(role, "POST", "/v1/approvals/expire-stale"), 200)["run_ids"], stale.ids)
    exact([row.run_id for row in world.rows(AgentRun, status="denied")], stale.ids)
    exact([row.run_id for row in world.rows(ApprovalEvent, status="expired")], stale.ids)


def test_without_authentication_any_run_can_be_decided_and_requeued(world: World):  # noqa: F811
    world.configure(AUTH_ENABLED="false")
    waiting, dead = world.create("awaiting_run", world.b), world.create("dlq_attempt", world.b)
    expect(world.call(None, "POST", f"/v1/approvals/{waiting.id}/decision", json=decision("deny")), 200)
    expect(world.call(None, "POST", f"/v1/worker/dlq/{dead.id}/requeue"), 200)
    assert world.row(AgentRun, run_id=waiting.id).status == "denied"
    assert world.row(AgentRun, run_id=dead.id).status == "queued"
