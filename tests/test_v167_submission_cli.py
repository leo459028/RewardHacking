"""v1.6.7 D40, T62: ``python -m app.jobs.run_submission``, a person confirms a run whose budget decision is not shown.

Every command runs through ``main`` and every write is checked in a new session. The two confirmations at the same time
need real row locks (``@pytest.mark.postgres``).
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.models.agent_run import AgentRun
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan
from app.models.finops import BudgetPolicy, CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.services.run_state import InMemoryRunStateStore
from tests import postgres_helpers as pg
from tests.test_v167_run_transitions import (
    attempt_statuses,
    code_of,
    outside,
    send,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    work,
    world,  # noqa: F401 - pytest fixture
    world_update,
)
from tests.test_v167_worker_fencing import redis_failures
from tests.v166_fixtures import World, world_template  # noqa: F401 - pytest fixture

DECISIONS = {
    "allowed": (None, "queued", "allow"),
    "approval": ("require_approval", "awaiting_approval", "require_approval"),
    "denied": ("fail_closed", "denied", "fail_closed"),
}


def run_cli(factory, store, capsys, *argv: str) -> tuple[int, dict[str, Any]]:
    from app.jobs.run_submission import main

    capsys.readouterr()
    code = pg._in_thread(lambda: main(argv, session_factory=factory, state_store=store))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def cli(world: World, capsys):  # noqa: F811
    return lambda *argv: run_cli(world.session_factory, world.client.state_store, capsys, *argv)


def confirm(run_id: str, *extra: str, reviewer: str = "dana", reason: str = "compared with the invoice") -> list[str]:
    return ["confirm", "--run", run_id, "--reviewer", reviewer, "--reason", reason, *extra]


def old_run(world: World, status: str = "queued", *, ledger: bool = True) -> str:  # noqa: F811
    """A run without any sign of its budget decision; ``ledger``: with exactly the rows the platform writes."""
    run_id = submit(world)
    route = {key: value for key, value in world.row(ExecutionPlan, run_id=run_id).model_route.items() if key != "token_lease"}
    world_update(world, update(ExecutionPlan).where(ExecutionPlan.run_id == run_id).values(model_route=route))
    world_update(world, delete(RunCheckpoint).where(RunCheckpoint.run_id == run_id))
    world_update(world, update(AgentRun).where(AgentRun.run_id == run_id).values(status=status))
    if not ledger:
        world_update(world, delete(CostEvent).where(CostEvent.run_id == run_id))
        world_update(world, delete(UsageEvent).where(UsageEvent.run_id == run_id))
    world.client.event_publisher.events.clear()
    world.client.state_store.token_leases.clear()
    return run_id


def policy(tenant: str, action: str, limit: str = "0.000001") -> BudgetPolicy:
    return BudgetPolicy(
        budget_id=f"budget_{tenant}", tenant_id=tenant, scope="tenant", scope_id=tenant, policy_name="limit", period="monthly", budget_basis="base_currency",
        hard_limit_amount=Decimal(limit), actions=["record_violation"], actions_on_hard_limit=["record_violation", action])


def add(factory, *items: Any) -> None:
    async def go() -> None:
        async with factory() as session:
            session.add_all(items)
            await session.commit()

    pg.run_async(go)


def ledger_ids(world: World, run_id: str) -> tuple[list[str], list[str]]:  # noqa: F811
    return ([row.usage_id for row in world.rows(UsageEvent, run_id=run_id)], [row.cost_id for row in world.rows(CostEvent, run_id=run_id)])


# --- list -------------------------------------------------------------------------------------------------------------


def test_t62_list_shows_the_open_runs_without_a_decision_and_writes_nothing(world: World, cli):  # noqa: F811
    assert cli("list") == (0, {"action": "list", "undecided": 0, "unverified": 0, "held_by_review": 0, "runs": []})
    submit(world)  # decided
    expected = {}
    for status in ("queued", "awaiting_approval", "failed", "running"):
        for ledger in (False, True):
            expected[old_run(world, status, ledger=ledger)] = (status, "unverified" if ledger else "undecided")
    for status in ("denied", "completed", "review_required", "rejected"):
        old_run(world, status, ledger=False)
        old_run(world, status)
    held = old_run(world)
    world.create("review", world.a, run_id=held, status="open")
    before, around = world.snapshot(), outside(world.client)
    code, answer = cli("list")
    assert (code, answer["undecided"], answer["unverified"]) == (0, 4, 4)
    assert {row["run_id"]: (row["status"], row["submission_state"]) for row in answer["runs"]} == expected
    assert world.diff(before) == {} and outside(world.client) == around
    assert cli("list", "--tenant", world.b.tenant_id)[1]["runs"] == []
    assert len(cli("list", "--tenant", world.a.tenant_id)[1]["runs"]) == 8


def test_t62_the_help_says_that_finished_runs_need_nothing(capsys):
    from app.jobs.run_submission import main

    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0 and "Finished and denied runs\nare never listed as work to do" in capsys.readouterr().out


# --- confirm ----------------------------------------------------------------------------------------------------------


def test_t62_without_apply_confirm_shows_the_rows_and_writes_nothing(world: World, cli):  # noqa: F811
    run_id = old_run(world)
    add(world.session_factory, policy(world.a.tenant_id, "fail_closed"))
    before, around = world.snapshot(), outside(world.client)
    code, answer = cli(*confirm(run_id))
    assert (code, answer["applied"], answer["status"]) == (0, False, "queued") and "--apply" in answer["notice"]
    shown = [row["usage_id"] for row in answer["usage_events"]], [row["cost_id"] for row in answer["cost_events"]]
    assert shown == ledger_ids(world, run_id)
    keys = ("step_id", "resource_type", "usage_unit", "quantity")
    assert [row["step_id"] for row in answer["expected_estimates"]] == ["step_1_plan", "step_2_tools", "step_3_replay_bundle"]
    assert [{key: row[key] for key in keys} for row in answer["usage_events"]] == answer["expected_estimates"]
    assert world.diff(before) == {} and outside(world.client) == around


@pytest.mark.parametrize("budget", DECISIONS)
def test_t62_apply_decides_on_the_rows_that_exist_and_only_once(world: World, cli, budget):  # noqa: F811
    action, status, decision = DECISIONS[budget]
    run_id = old_run(world)
    if action:
        add(world.session_factory, policy(world.a.tenant_id, action))
    ids = ledger_ids(world, run_id)
    assert (len(ids[0]), len(ids[1])) == (3, 3)
    assert cli(*confirm(run_id, "--apply")) == (0, {"action": "confirm", "run_id": run_id, "applied": True, "status": status})

    run = world.row(AgentRun, run_id=run_id)
    assert (run.status, run.result["response"]["status"]) == (status, status) and ledger_ids(world, run_id) == ids
    record = world.row(RunCheckpoint, run_id=run_id)
    marker = record.state_payload["budget_decision"]
    assert (record.checkpoint_type, marker["basis"], marker["decision"], record.created_by) == (
        "budget_decision", "operator_confirmed", decision, "dana")
    event = world.row(GovernanceEvent, run_id=run_id)
    assert (event.event_type, event.user_id, event.decision, event.reason, event.tenant_id) == (
        "run.submission_confirmed", "job:run_submission", decision, "compared with the invoice", world.a.tenant_id)
    assert (event.details["claimed_by"], event.details["from_status"], event.details["to_status"]) == ("dana", "queued", status)
    store = world.client.state_store
    assert store.run_states[run_id]["status"] == status and len(store.token_leases) == (0 if budget == "denied" else 1)
    assert world.client.event_publisher.events == []

    before = world.snapshot()
    code, answer = cli(*confirm(run_id, "--apply", reviewer="someone else"))
    assert (code, answer["applied"], answer["status"]) == (0, False, status) and world.diff(before) == {}

    if budget == "allowed":  # the person goes on with the run
        assert send(world, "resume", run_id).status_code == 200
        assert work(world.client, world.session_factory, run_id) == "completed"
    else:
        assert code_of(send(world, "resume", run_id)) == (409, "run_not_resumable")
    assert len([row for row in world.rows(CostEvent, run_id=run_id) if row.cost_type != "estimated"]) == (3 if budget == "allowed" else 0)


def test_t62_the_amount_in_the_ledger_counts_not_the_estimate(world: World, cli):  # noqa: F811
    """A budget that the platform's own estimate would respect."""
    run_id = old_run(world)
    add(world.session_factory, policy(world.a.tenant_id, "fail_closed", limit="100"))
    world.create("cost_event", world.a, run_id=run_id, net_cost=Decimal("500"), estimated_cost=Decimal("500"), base_currency_cost=Decimal("500"))
    assert cli(*confirm(run_id, "--apply"))[1]["status"] == "denied"


def test_t62_a_stalled_execution_is_ended_with_the_decision(world: World, cli):  # noqa: F811
    run_id = old_run(world, "running")
    world.create("dlq_attempt", world.a, run_id=run_id, status="running", created_at=datetime.now(timezone.utc) - timedelta(minutes=16))
    assert cli(*confirm(run_id, "--apply"))[1]["status"] == "queued"
    assert attempt_statuses(world, run_id) == ["superseded"] and world.client.event_publisher.events == []
    assert send(world, "resume", run_id).status_code == 200
    assert work(world.client, world.session_factory, run_id) == "completed"


@pytest.mark.parametrize("apply", [(), ("--apply",)], ids=["preview", "apply"])
@pytest.mark.parametrize("status, ledger, review, code", [
    ("queued", False, False, "undecided"),
    ("completed", True, False, "run_not_open"),
    ("denied", True, False, "run_not_open"),
    ("running", True, False, "run_not_open"),
    ("queued", True, True, "run_under_review"),
])
def test_t62_other_runs_are_not_applicable(world: World, cli, status, ledger, review, code, apply):  # noqa: F811
    run_id = old_run(world, status, ledger=ledger)
    if review:
        world.create("review", world.a, run_id=run_id, status="open")
    if status == "running":
        world.create("dlq_attempt", world.a, run_id=run_id, status="running")
    before, around = world.snapshot(), outside(world.client)
    exit_code, answer = cli(*confirm(run_id, *apply))
    assert (exit_code, answer["error"]["code"], answer["status"]) == (1, code, status)
    assert world.diff(before) == {} and outside(world.client) == around


@pytest.mark.parametrize("change, code", [
    ({"reviewer": "  "}, "invalid_reviewer"), ({"reviewer": "x" * 129}, "invalid_reviewer"), ({"reason": " "}, "invalid_reason"),
    ({"reason": "x" * 2001}, "invalid_reason"), ({"run_id": "run_gone"}, "run_not_found"),
])
def test_t62_refused_input_changes_nothing(world: World, cli, change, code):  # noqa: F811
    values = {"run_id": old_run(world), **change}
    before = world.snapshot()
    exit_code, answer = cli(*confirm(values.pop("run_id"), "--apply", **values))
    assert (exit_code, answer["error"]["code"]) == (2, code) and world.diff(before) == {}


def test_t62_the_decision_stands_when_redis_fails(world: World, cli, monkeypatch):  # noqa: F811
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("redis is gone")

    run_id = old_run(world)
    for name in ("set_run_state", "acquire_token_lease"):
        monkeypatch.setattr(world.client.state_store, name, broken)
    before = redis_failures("state"), redis_failures("lease")
    assert cli(*confirm(run_id, "--apply"))[1]["applied"] is True
    assert (redis_failures("state"), redis_failures("lease")) == (before[0] + 1, before[1] + 1)
    assert world.row(RunCheckpoint, run_id=run_id).checkpoint_type == "budget_decision"


# --- two people -------------------------------------------------------------------------------------------------------


@pytest.mark.postgres
@pytest.mark.parametrize("budget", DECISIONS)
def test_t62_two_confirmations_at_the_same_time_take_effect_once(budget):
    from app.services.run_submission import confirm_submission
    from tests.test_v167_run_transitions_postgres import make_run
    from tests.test_v167_worker_fencing_postgres import everything, meet

    action, status, _ = DECISIONS[budget]
    with pg.scratch_database("rh_v167_confirm") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        factory = async_sessionmaker(create_async_engine(dsn, poolclass=NullPool), expire_on_commit=False)
        store, answers = InMemoryRunStateStore(), {}

        def by(name: str):
            async def use(session: AsyncSession) -> None:
                answers[name] = await confirm_submission(session, store, run_id, reviewer=name, reason="seen")

            return use

        run_id = pg.run_async(lambda: make_run(factory, "queued"))  # an estimate and a lease without a time
        if action:
            add(factory, policy("t1", action))
        assert pg.run_async(lambda: meet(factory, by("first"), by("second"))) == ("ok", "ok")
        rows = SimpleNamespace(**pg.run_async(lambda: everything(factory)))
    assert answers == {"first": status, "second": None}
    assert [row["status"] for row in rows.agent_runs] == [status]
    assert [row["created_by"] for row in rows.run_checkpoints] == ["first"]
    assert [row["event_type"] for row in rows.governance_events] == ["run.submission_confirmed"]
    assert (len(rows.usage_events), len(rows.cost_events)) == (0, 1)
