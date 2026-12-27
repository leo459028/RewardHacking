"""v1.6.7 D37, D40: a lease belongs to one run of one tenant, and Redis follows the committed database.

T55: two tenants whose ledgers hold the same run ID never touch each other's rows, through the lease functions and
through every endpoint that uses them. The copy in Redis changes after the commit only, and a failure there is counted
but does not undo or hide the committed result. ``decide_budget_from_ledger`` decides on existing rows and adds none.
"""

from __future__ import annotations

import asyncio
import copy
import logging
from decimal import Decimal
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import event, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.control_plane import ExecutionPlan
from app.models.finops import CostEvent, UsageEvent
from app.services.finops import acquire_run_budget_lease, release_run_budget_lease, settle_run_budget_lease
from app.workers.consumer import process_run_by_id
from tests.postgres_helpers import run_async
from tests.v166_fixtures import Tenant, World, copied_session_factory, world_of, world_template  # noqa: F401


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    yield world_of(world_template, client, session_factory, monkeypatch)
    get_settings.cache_clear()


def leased_run(world: World, tenant: Tenant, status: str = "failed", **values: Any) -> str:
    run_id = world.create("run", tenant, status=status, **values).run_id
    lease = {"lease_id": f"lease_{run_id}", "status": "active"}
    world.create("execution_plan", tenant, run_id=run_id, model_route={"token_lease": lease})
    world.create("cost_event", tenant, run_id=run_id)
    return run_id


def same_id_elsewhere(world: World, run_id: str) -> str:
    """The other tenant reports usage under the same run ID, with other numbers and its own lease state."""
    return world.create(
        "cost_event", world.b, run_id=run_id, quantity=Decimal("7000"), base_currency_cost=Decimal("70"),
        metadata_payload={"lease_id": "theirs", "lease_status": "held", "note": "theirs"},
    ).id


def in_session(world: World, use) -> Any:
    async def go() -> Any:
        async with world.session_factory() as session:
            answer = await use(session)
            await session.commit()
            return answer

    return asyncio.run(go())


def failures() -> float:
    return REGISTRY.get_sample_value("agent_post_commit_redis_failures_total", {"action": "lease"}) or 0.0


# --- scope ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["acquire", "settle", "release", "release_as_platform"])
def test_t55_lease_functions_change_the_rows_of_the_runs_tenant_only(world: World, name):
    run_id = leased_run(world, world.a)
    theirs = same_id_elsewhere(world, run_id)
    before = world.snapshot()

    async def use(session) -> Any:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
        if name == "acquire":
            return await acquire_run_budget_lease(session, None, run=run, plan=plan)
        if name == "settle":
            return await settle_run_budget_lease(session, None, run=run, plan=plan)
        scope = world.a.tenant_id if name == "release" else None
        return await release_run_budget_lease(session, None, run_id=run_id, only_tenant_id=scope)

    lease = in_session(world, use)
    changes = world.diff(before)
    own = world.row(CostEvent, run_id=run_id, tenant_id=world.a.tenant_id)
    assert set(changes["cost_events"].changed) == {own.cost_id}
    other = world.row(CostEvent, cost_id=theirs)
    assert other.metadata_payload == {"lease_id": "theirs", "lease_status": "held", "note": "theirs"}
    if lease is not None:  # neither the numbers nor the tenant come from the other ledger
        assert (lease.tenant_id, lease.estimated_tokens, lease.estimated_base_cost) == (world.a.tenant_id, 10, Decimal("0.5"))


@pytest.mark.parametrize("action", ["resume", "requeue", "resolve", "approve_once", "deny", "expire", "release", "worker"])
def test_t55_no_endpoint_changes_the_ledger_of_the_other_tenant(world: World, action):
    waiting = action in {"approve_once", "deny", "expire"}
    if action == "worker":
        response = world.call("operator", "POST", "/v1/agent/submit", json={
            "user_id": "u", "task_type": "analysis", "prompt": "p", "goal": "g", "allowed_tools": ["read_data"]})
        run_id = response.json()["run_id"]
    else:
        run_id = leased_run(world, world.a, "awaiting_approval" if waiting else "queued" if action == "release" else "failed")
    if action in {"requeue", "resolve"}:
        world.create("dlq_attempt", world.a, run_id=run_id)
    if action == "expire":
        from app.models.approval_event import ApprovalEvent

        async def add(session) -> None:
            session.add(ApprovalEvent(run_id=run_id, status="pending", expired=True))

        in_session(world, add)
    same_id_elsewhere(world, run_id)
    before = {row.id: row.metadata_payload for row in world.rows(CostEvent, tenant_id=world.b.tenant_id)}
    store = world.client.state_store
    theirs = {"tenant_id": world.b.tenant_id, "run_id": run_id, "status": "active"}
    asyncio.run(store.acquire_token_lease(theirs))
    kept = copy.deepcopy(store.token_leases[f"tenant:{world.b.tenant_id}:lease:{run_id}"])
    asyncio.run(store.acquire_token_lease({**theirs, "tenant_id": world.a.tenant_id}))  # the copy the action must end

    decision = {"decision": action, "reviewer": "r", "reason": "ok"}
    requests = {
        "resume": (f"/v1/runs/{run_id}/resume", {"resume_reason": "again"}),
        "requeue": (f"/v1/worker/dlq/{run_id}/requeue", None),
        "resolve": (f"/v1/worker/dlq/{run_id}/resolve", {"reason": "cleanup"}),
        "approve_once": (f"/v1/approvals/{run_id}/decision", decision),
        "deny": (f"/v1/approvals/{run_id}/decision", decision),
        "expire": ("/v1/approvals/expire-stale", None),
        "release": (f"/v1/cost/leases/{run_id}/release", {"reason": "cleanup"}),
    }
    if action == "worker":
        async def go() -> str:
            async with world.session_factory() as session:
                return (await process_run_by_id(session, run_id=run_id, state_store=store, event_publisher=world.client.event_publisher)).status

        assert run_async(go) == "completed"
    else:
        path, body = requests[action]
        response = world.call("operator", "POST", path, json=body)
        assert response.status_code == 200, response.text
    assert {row.id: row.metadata_payload for row in world.rows(CostEvent, tenant_id=world.b.tenant_id)} == before
    assert store.token_leases[f"tenant:{world.b.tenant_id}:lease:{run_id}"] == kept
    own = {row.metadata_payload["lease_status"] for row in world.rows(CostEvent, tenant_id=world.a.tenant_id, cost_type="estimated")}
    active = action in {"resume", "requeue", "approve_once"}
    assert own == {"active" if active else "settled" if action == "worker" else "released"}
    assert (f"tenant:{world.a.tenant_id}:lease:{run_id}" in store.token_leases) is active


@pytest.mark.parametrize("name, wrong", [  # a release looks the plan up by the run ID itself
    ("acquire", "other_run"), ("settle", "other_run"),
    ("acquire", "other_tenant"), ("settle", "other_tenant"), ("release", "other_tenant"),
])
def test_t55_a_plan_of_another_run_or_tenant_is_refused(world: World, name, wrong):
    run_id = leased_run(world, world.a)
    if wrong == "other_run":
        plan_of = leased_run(world, world.a)
    else:
        plan_of = run_id

        async def move(session) -> None:
            plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
            plan.tenant_id = world.b.tenant_id

        in_session(world, move)
    before = world.snapshot()

    async def use(session) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == plan_of))
        if name == "release":
            await release_run_budget_lease(session, None, run_id=run_id)
        else:
            await (acquire_run_budget_lease if name == "acquire" else settle_run_budget_lease)(session, None, run=run, plan=plan)

    with pytest.raises(ValueError, match="does not belong"):
        in_session(world, use)
    assert world.diff(before) == {}


def test_t55_a_run_that_is_gone_can_still_be_cleaned_up(world: World):
    for tenant in (world.a, world.b):
        world.create("cost_event", tenant, run_id="run_gone")

    def statuses() -> dict[str, str]:
        return {row.tenant_id: row.metadata_payload["lease_status"] for row in world.rows(CostEvent, run_id="run_gone")}

    own = world.call("operator", "POST", "/v1/cost/leases/run_gone/release", json={"reason": "cleanup"})
    assert own.status_code == 200 and statuses() == {world.a.tenant_id: "released", world.b.tenant_id: "active"}
    in_session(world, lambda session: release_run_budget_lease(session, None, run_id="run_gone"))
    assert statuses() == {world.a.tenant_id: "released", world.b.tenant_id: "released"}


# --- Redis after the commit -------------------------------------------------------------------------------------------


class Recorder:
    """Notes whether a store write came before or after the commit that queued the run."""

    def __init__(self, order: list[str], fail: bool = False) -> None:
        self.order, self.fail = order, fail

    async def acquire_token_lease(self, lease: dict[str, Any], ttl_seconds: int = 7200) -> None:
        self.order.append(f"acquire {lease['run_id']}")
        if self.fail:
            raise ConnectionError("redis is away")

    async def release_token_lease(self, tenant_id: str, run_id: str, status: str = "released", reason: str = "") -> None:
        self.order.append(f"{status} {run_id}")


def test_t55_redis_changes_after_the_commit_and_in_order(world: World):
    from app.services.finops.leases import apply_lease_effects

    run_id, order = leased_run(world, world.a), []

    async def go() -> None:
        async with world.session_factory() as session:
            run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
            await release_run_budget_lease(session, None, run_id=run_id)
            await acquire_run_budget_lease(session, None, run=run)
            assert order == []
            await session.commit()
            order.append("commit")
            await apply_lease_effects(session, Recorder(order))
            await apply_lease_effects(session, Recorder(order))  # once only

    asyncio.run(go())
    assert order == ["commit", f"released {run_id}", f"acquire {run_id}"]


def test_t55_a_rollback_forgets_the_redis_change(world: World):
    from app.services.finops.leases import apply_lease_effects

    first, second, order = leased_run(world, world.a), leased_run(world, world.a), []

    async def go() -> None:
        async with world.session_factory() as session:
            await release_run_budget_lease(session, None, run_id=first)
            await session.rollback()
            await release_run_budget_lease(session, None, run_id=second)
            await session.commit()
            await apply_lease_effects(session, Recorder(order))

    asyncio.run(go())
    assert order == [f"released {second}"]


def test_t55_a_redis_failure_is_counted_and_the_rest_goes_on(world: World, caplog):
    from app.services.finops.leases import apply_lease_effects

    run_id, order, before = leased_run(world, world.a), [], failures()

    async def go() -> None:
        async with world.session_factory() as session:
            run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
            await acquire_run_budget_lease(session, None, run=run)
            await release_run_budget_lease(session, None, run_id=run_id)
            await session.commit()
            await apply_lease_effects(session, Recorder(order, fail=True))

    with caplog.at_level(logging.ERROR):
        asyncio.run(go())
    assert order == [f"acquire {run_id}", f"released {run_id}"] and failures() == before + 1
    assert "acquire_token_lease" in caplog.text


@pytest.mark.parametrize("action", ["resume", "requeue", "approve_once"])
def test_t55_the_answer_stands_when_only_redis_fails(world: World, monkeypatch, action):
    run_id = leased_run(world, world.a, "awaiting_approval" if action == "approve_once" else "failed")
    world.create("dlq_attempt", world.a, run_id=run_id)
    store, before, seen = world.client.state_store, failures(), []

    async def away(*args: Any, **kwargs: Any) -> None:
        seen.append(world_status())
        raise ConnectionError("redis is away")

    def world_status() -> str:
        async def go() -> str:
            async with world.session_factory() as session:
                return await session.scalar(select(AgentRun.status).where(AgentRun.run_id == run_id))

        return run_async(go)

    monkeypatch.setattr(store, "acquire_token_lease", away)
    commits: list[int] = []

    def count(session: Session) -> None:
        commits.append(len(seen))

    event.listen(Session, "after_commit", count)
    try:
        if action == "approve_once":
            body = {"decision": action, "reviewer": "r", "reason": "ok"}
            response = world.call("operator", "POST", f"/v1/approvals/{run_id}/decision", json=body)
        elif action == "resume":
            response = world.call("operator", "POST", f"/v1/runs/{run_id}/resume", json={"resume_reason": "again"})
        else:
            response = world.call("operator", "POST", f"/v1/worker/dlq/{run_id}/requeue")
    finally:
        event.remove(Session, "after_commit", count)
    assert response.status_code == 200, response.text
    # Exactly one lease write, it saw the committed status, and no commit of the request came after it.
    assert seen == ["queued"] and set(commits) == {0} and failures() == before + 1
    assert world.row(AgentRun, run_id=run_id).status == "queued"
    assert [item["key"] for item in world.client.event_publisher.events] == [run_id]


@pytest.mark.parametrize("action", ["resolve", "deny", "expire", "release"])
def test_t55_a_released_lease_leaves_redis_after_the_last_commit(world: World, monkeypatch, action):
    waiting = action in {"deny", "expire"}
    run_id = leased_run(world, world.a, "awaiting_approval" if waiting else "queued" if action == "release" else "failed")
    if action == "resolve":
        world.create("dlq_attempt", world.a, run_id=run_id)
    if action == "expire":
        from app.models.approval_event import ApprovalEvent

        async def add(session) -> None:
            session.add(ApprovalEvent(run_id=run_id, status="pending", expired=True))

        in_session(world, add)
    store, released, before = world.client.state_store, [], failures()

    async def away(tenant_id: str, released_run: str, **kwargs: Any) -> None:
        released.append((tenant_id, released_run))
        raise ConnectionError("redis is away")

    monkeypatch.setattr(store, "release_token_lease", away)
    commits: list[int] = []

    def count(session: Session) -> None:
        commits.append(len(released))

    path, body = {
        "resolve": (f"/v1/worker/dlq/{run_id}/resolve", {"reason": "cleanup"}),
        "deny": (f"/v1/approvals/{run_id}/decision", {"decision": "deny", "reviewer": "r", "reason": "no"}),
        "expire": ("/v1/approvals/expire-stale", None),
        "release": (f"/v1/cost/leases/{run_id}/release", {"reason": "cleanup"}),
    }[action]
    event.listen(Session, "after_commit", count)
    try:
        response = world.call("operator", "POST", path, json=body)
    finally:
        event.remove(Session, "after_commit", count)
    assert response.status_code == 200, response.text
    assert released == [(world.a.tenant_id, run_id)] and commits and set(commits) == {0}
    assert failures() == before + 1


# --- D40: a decision on the rows that exist ----------------------------------------------------------------------------


@pytest.mark.parametrize("budget, status, lease", [
    (None, "queued", "active"),
    ({"approval_required": True}, "awaiting_approval", "active"),
    ({"actions_on_hard_limit": ["fail_closed"]}, "denied", "released"),
])
def test_a_budget_is_decided_without_new_ledger_rows(world: World, budget, status, lease):
    from app.services.finops.recording import decide_budget_from_ledger

    run_id = leased_run(world, world.a, "queued")
    same_id_elsewhere(world, run_id)
    if budget:
        limits = {"limit_amount": Decimal("0.1"), "hard_limit_amount": Decimal("0.2")}
        world.create("budget", world.a, **limits, **budget)
    before, commits = world.snapshot(), []

    async def use(session, *, keep: bool) -> str:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
        event.listen(session.sync_session, "after_commit", lambda _: commits.append(1))
        await decide_budget_from_ledger(session, run=run, plan=plan)
        assert commits == []
        await (session.commit() if keep else session.rollback())
        return run.status if keep else ""

    async def go(keep: bool) -> str:
        async with world.session_factory() as session:
            return await use(session, keep=keep)

    asyncio.run(go(False))
    assert world.diff(before) == {}
    assert asyncio.run(go(True)) == status
    changes = world.diff(before)
    assert "usage_events" not in changes and not changes["cost_events"].added
    assert world.row(CostEvent, run_id=run_id, tenant_id=world.a.tenant_id).metadata_payload["lease_status"] == lease
    assert world.row(CostEvent, run_id=run_id, tenant_id=world.b.tenant_id).metadata_payload["lease_status"] == "held"
    assert world.rows(UsageEvent, run_id=run_id) == []


@pytest.mark.parametrize("status", ["denied", "review_required", "rejected", "running", "completed"])
def test_a_budget_decision_never_moves_these_runs(world: World, status):
    from app.services.finops.recording import decide_budget_from_ledger

    run_id = leased_run(world, world.a, status)
    world.create("budget", world.a, limit_amount=Decimal("0.1"), hard_limit_amount=Decimal("0.2"), approval_required=True)
    before = world.snapshot()

    async def use(session) -> str:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
        return (await decide_budget_from_ledger(session, run=run, plan=plan)).decision

    assert in_session(world, use) == "allow" and world.diff(before) == {}
