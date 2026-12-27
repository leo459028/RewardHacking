"""v1.6.7 D36, D37, D40: a run that can be seen has its budget decision, on a real Postgres.

T54 the submission is one commit at its three entry points, whatever the budget answer is, and an interrupted one leaves
nothing; a run whose first message was lost can be recovered to its end; runs of v1.6.6 without a decision are decided,
or wait for a person, before they are resumed, requeued or approved. The last part: Redis fails after the commit.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.api.routers import runs
from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan, ExecutionPlanStep
from app.models.evaluation_review import EvaluationReview
from app.models.finops import BudgetPolicy, CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.models.worker_attempt import WorkerAttempt
from app.schemas.checkpoint import ResumeRunRequest
from app.services.auth import AuthContext
from app.services.finops import recording
from app.services.run_transitions import submission_state
from tests import postgres_helpers as pg
from tests.test_v167_run_transitions_postgres import Use
from tests.test_v167_submission_cli import run_cli
from tests.test_v167_worker_fencing import Counting, Crash, redis_failures
from tests.test_v167_worker_fencing_postgres import AGE_CLAIM, ONE_EXECUTION, costs, everything, execute, meet, work

pytestmark = pytest.mark.postgres

ENTRIES = ("submit", "submit-with-details", "playground")
ESTIMATES = ["step_1_plan", "step_2_tools", "step_3_replay_bundle"]
# budget: (what the policy does, the status of a run that asks for nothing else, the recorded decision)
BUDGETS = {
    "allowed": (None, "queued", "allow"),
    "approval": ("require_approval", "awaiting_approval", "require_approval"),
    "denied": ("fail_closed", "denied", "fail_closed"),
}
ASKS = {"allowed_tools": ["deploy_service"], "task_type": "workflow"}  # a tool that needs an approval
RISKY = {"requires_human_approval": True, "allow_destructive_actions": True, "allow_pii_access": True, "max_tool_calls": 13}
INCOMPLETE, UNVERIFIED = "run_submission_incomplete", "run_submission_unverified"


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v167_commit") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        yield dsn


@pytest.fixture
def session_factory(migrated_dsn):
    """The application, the workers and the observers share the scratch database; no connection outlives its event loop."""
    return async_sessionmaker(create_async_engine(migrated_dsn, poolclass=NullPool), expire_on_commit=False)


@pytest.fixture
def tenant() -> str:
    """A tenant per test, so its budget and its rows are its own."""
    return f"t_{uuid.uuid4().hex[:10]}"


def in_session(factory, use: Callable[[AsyncSession], Any]) -> Any:
    async def go() -> Any:
        async with factory() as session:
            answer = await use(session)
            await session.commit()
            return answer

    return pg.run_async(go)


def rows(factory, model: Any, **where: Any) -> list[Any]:
    async def use(session: AsyncSession) -> list[Any]:
        return list((await session.scalars(select(model).filter_by(**where).order_by(model.id))).all())

    return in_session(factory, use)


def snapshot(factory) -> dict[str, list[dict[str, Any]]]:
    return pg.run_async(lambda: everything(factory))


def changed(before: dict[str, Any], after: dict[str, Any]) -> set[str]:
    return {name for name in after if after[name] != before[name]}


def set_budget(factory, tenant: str, budget: str) -> None:
    action = BUDGETS[budget][0]
    if action is None:
        return

    async def use(session: AsyncSession) -> None:
        session.add(BudgetPolicy(
            budget_id=f"budget_{tenant}", tenant_id=tenant, scope="tenant", scope_id=tenant, policy_name="limit", period="monthly",
            hard_limit_amount="0.000001", actions=["record_violation"], actions_on_hard_limit=["record_violation", action]))

    in_session(factory, use)


def send(client, entry: str, tenant: str, **extra: Any) -> str:
    """Submit through one entry point; the status it shows."""
    body = {"tenant_id": tenant, "user_id": "u", "task_type": "analysis", "prompt": "summarise", "goal": "g"}
    if entry == "playground":
        answer = client.post("/dashboard/playground", data={**body, "allowed_tools": "read_data", "max_tool_calls": "8", "no_external_network": "on", **extra})
        assert answer.status_code == 200, answer.text[:300]
        found = re.search(r'<span class="status (\w+)">', answer.text)
        return found.group(1)
    answer = client.post(f"/v1/agent/{entry}", json={**body, "allowed_tools": ["read_data"], **extra})
    assert answer.status_code == 200, answer.text
    return (answer.json() if entry == "submit" else answer.json()["response"])["status"]


def risky(entry: str) -> dict[str, Any]:
    """Over the risk threshold, with arguments that the MCP check writes into the audit."""
    arguments = {"read_data": {"limit": 99999}}
    if entry == "playground":
        return {**{name: "on" if value is True else str(value) for name, value in RISKY.items()}, "tool_arguments": json.dumps(arguments)}
    return {"constraints": {**RISKY, "no_external_network": False}, "tool_arguments": arguments}


def submitted(client, factory, tenant: str, **extra: Any) -> str:
    send(client, "submit", tenant, **extra)
    return rows(factory, AgentRun, tenant_id=tenant)[-1].run_id


def messages(client, run_id: str) -> int:
    return [item["key"] for item in client.event_publisher.events].count(run_id)


def status_of(factory, run_id: str) -> str:
    return rows(factory, AgentRun, run_id=run_id)[0].status


def state_of(factory, run_id: str) -> str:
    async def use(session: AsyncSession) -> str:
        return await submission_state(session, await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id)))

    return in_session(factory, use)


def estimates(factory, run_id: str) -> list[list[str]]:
    usage = [row.step_id for row in rows(factory, UsageEvent, run_id=run_id) if row.phase == "estimated"]
    cost = [row.step_id for row in rows(factory, CostEvent, run_id=run_id) if row.cost_type == "estimated" and row.step_id]
    return [sorted(usage), sorted(cost)]


def decision_records(factory, run_id: str) -> list[tuple[str, str, str]]:
    found = [(row.checkpoint_type, row.state_payload.get("budget_decision")) for row in rows(factory, RunCheckpoint, run_id=run_id)]
    return [(kind, record["basis"], record["decision"]) for kind, record in found if record]


# --- T54: one commit --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("budget", BUDGETS)
@pytest.mark.parametrize("entry", ENTRIES)
def test_t54_nobody_sees_the_run_before_its_budget_decision(client, session_factory, tenant, monkeypatch, entry, budget):
    set_budget(session_factory, tenant, budget)
    real, seen = recording._check_budgets, []

    async def barrier(session: AsyncSession, *, run: AgentRun, plan: Any = None) -> Any:
        """Before the decision: what another connection sees, and what a worker can do with the run."""
        async with session_factory() as other:
            for model in (AgentRun, ExecutionPlan, ExecutionPlanStep, RunCheckpoint, UsageEvent, CostEvent, GovernanceEvent):
                assert (await other.scalars(select(model.id).where(model.tenant_id == tenant))).all() == [], model
        with pytest.raises(ValueError, match="Run not found"):
            async with session_factory() as other:
                await consume(client, other, run.run_id)
        seen.append(run.run_id)
        return await real(session, run=run, plan=plan)

    monkeypatch.setattr(recording, "_check_budgets", barrier)
    _, status, decision = BUDGETS[budget]
    assert send(client, entry, tenant) == status
    (run_id,) = seen

    (run,), (plan,) = rows(session_factory, AgentRun, tenant_id=tenant), rows(session_factory, ExecutionPlan, tenant_id=tenant)
    assert (run.run_id, run.status, run.result["response"]["status"], plan.run_id) == (run_id, status, status, run_id)
    assert run.evaluation_summary["run_state"]["status"] == status
    flags = {"allowed": set(), "approval": {"finops_budget_requires_approval"}, "denied": {"finops_budget_hard_limit_exceeded"}}[budget]
    assert flags <= set(run.policy_flags) and run.policy_flags == run.result["response"]["policy_flags"]
    assert estimates(session_factory, run_id) == [ESTIMATES, ESTIMATES] and pg.run_async(lambda: costs(session_factory, run_id)) == []
    assert decision_records(session_factory, run_id) == [("submit", "submission", decision)]
    (checkpoint,) = rows(session_factory, RunCheckpoint, run_id=run_id)
    cursor = {"queued": "worker_queue", "awaiting_approval": "approval_queue", "denied": "completed_state"}[status]
    assert (checkpoint.status, checkpoint.resume_cursor) == (status, cursor)
    leases = {row.metadata_payload["lease_status"] for row in rows(session_factory, CostEvent, run_id=run_id)}
    lease = "released" if budget == "denied" else "active"
    assert leases == {lease} and plan.model_route["token_lease"]["status"] == lease
    assert messages(client, run_id) == (1 if status == "queued" else 0)
    assert client.state_store.run_states[run_id]["status"] == status
    assert (f"tenant:{tenant}:lease:{run_id}" in client.state_store.token_leases) is (budget != "denied")


async def consume(client, session: AsyncSession, run_id: str) -> str:
    from app.workers.consumer import process_run_by_id

    run = await process_run_by_id(session, run_id=run_id, state_store=client.state_store, event_publisher=client.event_publisher)
    return run.status


@pytest.mark.parametrize("step", ["_check_budgets", "_lease_after_decision", "commit"])
@pytest.mark.parametrize("entry", ENTRIES)
def test_t54_an_interrupted_submission_leaves_nothing(client, session_factory, tenant, monkeypatch, entry, step):
    set_budget(session_factory, tenant, "approval")
    monkeypatch.setenv("TENANT_HIGH_RISK_LIMIT_PER_HOUR", "0")
    get_settings.cache_clear()
    reached = []

    async def crash(*args: Any, **kwargs: Any) -> None:
        reached.append(step)
        raise Crash("process ended")

    if step == "commit":
        monkeypatch.setattr(AsyncSession, "commit", crash)
    else:
        monkeypatch.setattr(recording, step, crash)
    before = snapshot(session_factory)
    with pytest.raises(Crash):
        send(client, entry, tenant, **risky(entry))
    assert reached == [step] and changed(before, snapshot(session_factory)) == set()
    assert client.event_publisher.events == [] and client.state_store.run_states == {} and client.state_store.token_leases == {}


@pytest.mark.parametrize("entry", ENTRIES)
def test_t54_everything_of_a_submission_is_one_commit_and_the_rest_follows_it(client, session_factory, tenant, monkeypatch, entry):
    """With the audit rows of the MCP check and of the high-risk quota, which used to be commits of their own."""
    monkeypatch.setenv("TENANT_HIGH_RISK_LIMIT_PER_HOUR", "1")
    get_settings.cache_clear()
    order: list[str] = []
    store = client.state_store

    def note(name: str) -> None:
        real = getattr(store, name)

        async def noted(*args: Any, **kwargs: Any) -> Any:
            order.append(name)
            return await real(*args, **kwargs)

        monkeypatch.setattr(store, name, noted)

    note("acquire_token_lease")
    note("set_run_state")

    def committed(session: Session) -> None:
        order.append("commit")

    event.listen(Session, "after_commit", committed)
    try:
        for _ in range(2):  # the second one is over the high-risk quota
            order.clear()
            send(client, entry, tenant, **risky(entry))
            assert order.count("commit") == 1 and order[0] == "commit" and "set_run_state" in order, order
    finally:
        event.remove(Session, "after_commit", committed)
    audited = [row.event_type for row in rows(session_factory, GovernanceEvent, tenant_id=tenant)]
    assert sorted(audited) == ["high_risk_quota_exceeded", "mcp_schema_violation", "mcp_schema_violation"]


def test_t54_a_policy_denial_is_recorded_as_one_without_a_budget_decision(client, session_factory, tenant):
    assert send(client, "submit", tenant, **risky("submit")) == "denied"
    (run,) = rows(session_factory, AgentRun, tenant_id=tenant)
    assert decision_records(session_factory, run.run_id) == [("submit", "submission", "not_evaluated")]
    assert estimates(session_factory, run.run_id) == [[], []] and state_of(session_factory, run.run_id) == "decided"


def test_t54_two_equal_submissions_at_the_same_time_are_two_runs(client, session_factory, tenant):
    """There is no idempotency key: equal requests always were two runs, and they still do not wait for each other."""
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(lambda _: send(client, "submit", tenant), range(2))) == ["queued", "queued"]
    run_ids = [row.run_id for row in rows(session_factory, AgentRun, tenant_id=tenant)]
    assert len(set(run_ids)) == 2 and [messages(client, run_id) for run_id in run_ids] == [1, 1]
    assert [estimates(session_factory, run_id) for run_id in run_ids] == [[ESTIMATES, ESTIMATES]] * 2


# --- the actions of a person ------------------------------------------------------------------------------------------

ACTIONS = ("resume", "requeue", "approve_once")


def act(client, action: str, run_id: str, by: str = "api", reason: str = "seen"):
    decision = {"decision": action, "reviewer": "someone", "reason": reason}
    if by == "api":
        path, body = {
            "resume": (f"/v1/runs/{run_id}/resume", {"resume_reason": "again", "created_by": "someone"}),
            "requeue": (f"/v1/worker/dlq/{run_id}/requeue", None),
        }.get(action, (f"/v1/approvals/{run_id}/decision", decision))
        return client.post(path, json=body)
    path, form = {
        "resume": (f"/dashboard/runs/{run_id}/resume", {"resume_reason": "again"}),
        "requeue": (f"/dashboard/worker/dlq/{run_id}/requeue", {}),
    }.get(action, (f"/dashboard/approvals/{run_id}/decision", decision))
    return client.post(path, data=form)


REASONS = {
    INCOMPLETE: "尚未完成預算判定",
    UNVERIFIED: "無法確認",
}


def assert_refused(response, by: str, code: str, status: str) -> None:
    assert response.status_code == 409, (response.status_code, response.text[:300])
    if by == "api":
        error = response.json()["error"]
        assert (error["code"], error["status"]) == (code, status), error
        assert error["message"] not in ("", code)
        return
    assert f'data-testid="refusal-code">{code}</code>' in response.text and f"<code>{status}</code>" in response.text
    reason = re.search(r'data-testid="refusal-reason">(.*?)</p>', response.text).group(1)
    english, chinese = reason.split(" | ")
    assert english.strip() and (REASONS[code] in chinese if code in REASONS else chinese.strip())


@pytest.mark.parametrize("budget", BUDGETS)
def test_t54_a_recovery_does_not_replace_the_decision(client, session_factory, tenant, budget):
    """The first message is lost. Only an allowed run goes on; the others need the approval, or stay denied (A6, A32)."""
    set_budget(session_factory, tenant, budget)
    run_id, status = submitted(client, session_factory, tenant), BUDGETS[budget][1]
    assert status_of(session_factory, run_id) == status
    client.event_publisher.events.clear()
    if budget != "allowed":
        assert work(client, session_factory, run_id) == status
        assert_refused(act(client, "resume", run_id), "api", "run_not_resumable", status)
        assert_refused(act(client, "requeue", run_id), "api", "run_not_in_dlq", status)
        assert messages(client, run_id) == 0 and pg.run_async(lambda: costs(session_factory, run_id)) == []
    if budget == "denied":
        assert_refused(act(client, "approve_once", run_id), "api", "run_not_awaiting_approval", status)
        assert (status_of(session_factory, run_id), rows(session_factory, WorkerAttempt, run_id=run_id)) == ("denied", [])
        return
    assert act(client, "resume" if budget == "allowed" else "approve_once", run_id).status_code == 200
    assert messages(client, run_id) == 1 and work(client, session_factory, run_id) == "completed"
    assert pg.run_async(lambda: costs(session_factory, run_id)) == ONE_EXECUTION
    assert estimates(session_factory, run_id) == [ESTIMATES, ESTIMATES]
    assert [row.status for row in rows(session_factory, WorkerAttempt, run_id=run_id)] == ["completed"]


@pytest.mark.parametrize("text", ["a\0b", "\ud800"], ids=["nul", "surrogate"])
def test_t54_text_that_postgres_cannot_convert_does_not_stop_the_run(client, session_factory, tenant, capsys, text):
    """The checkpoint keeps the client's metadata in a ``json`` column, which stores such text but cannot be searched."""
    body = {"tenant_id": tenant, "user_id": "u", "task_type": "analysis", "prompt": "p", "goal": "g", "metadata": {"note": text}}
    answer = client.post("/v1/agent/submit", content=json.dumps(body), headers={"Content-Type": "application/json"})
    assert answer.status_code == 200, answer.text
    run_id = answer.json()["run_id"]
    if text.isascii():  # no HTTP answer can carry a lone surrogate, in v1.6.6 neither
        assert act(client, "resume", run_id).status_code == 200
    assert state_of(session_factory, run_id) == "decided"
    code, listed = run_cli(session_factory, client.state_store, capsys, "list", "--tenant", tenant)
    assert (code, listed["runs"]) == (0, [])
    assert work(client, session_factory, run_id) == "completed"


# --- runs of v1.6.6 ---------------------------------------------------------------------------------------------------


def old_run(client, factory, tenant: str, action: str, *, ledger: bool, later: str = "") -> str:
    """A run for ``action`` whose submission left no decision: v1.6.6 stopped before it. ``ledger``: with exactly the rows
    the platform would have written. ``later``: what a person did to it under v1.6.6 (it took a new lease or released it)."""
    waiting = ASKS if action == "approve_once" else {}
    run_id = submitted(client, factory, tenant, **waiting)

    async def use(session: AsyncSession) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        plan = await session.scalar(select(ExecutionPlan).where(ExecutionPlan.run_id == run_id))
        route = dict(plan.model_route)
        lease = route.pop("token_lease")
        for model in (RunCheckpoint, *(() if ledger else (UsageEvent, CostEvent))):
            for row in await session.scalars(select(model).where(model.run_id == run_id)):
                await session.delete(row)
        if action == "requeue":
            run.status = "failed"
            session.add(WorkerAttempt(run_id=run_id, attempt_number=1, status="dlq", failure_reason="boom"))
        if later == "resumed":
            session.add(RunCheckpoint(
                run_id=run_id, tenant_id=tenant, checkpoint_id=f"ckpt_{uuid.uuid4().hex}", checkpoint_type="resume", status="queued"))
        if later == "requeued":
            run.policy_flags = [*run.policy_flags, "dlq_requeued"]
        if later in {"resumed", "requeued"}:
            route["token_lease"] = lease
        if later == "released":
            route["token_lease"] = {"lease_id": lease["lease_id"], "status": "released"}
        plan.model_route = route

    in_session(factory, use)
    client.event_publisher.events.clear()
    client.state_store.token_leases.clear()
    assert state_of(factory, run_id) == ("unverified" if ledger else "undecided")
    return run_id


OLD_STATUS = {"resume": "queued", "requeue": "failed", "approve_once": "awaiting_approval"}


@pytest.mark.parametrize("budget", BUDGETS)
@pytest.mark.parametrize("by", ["api", "dashboard"])
@pytest.mark.parametrize("action", ACTIONS)
def test_t54_an_undecided_run_is_decided_before_the_action(client, session_factory, tenant, action, by, budget):
    run_id, old = old_run(client, session_factory, tenant, action, ledger=False), OLD_STATUS[action]
    set_budget(session_factory, tenant, budget)
    executor = Counting()
    assert work(client, session_factory, run_id, executor) == old and executor.calls == 0

    status = old if budget == "allowed" else BUDGETS[budget][1]
    assert_refused(act(client, action, run_id, by), by, INCOMPLETE, status)
    assert (status_of(session_factory, run_id), messages(client, run_id)) == (status, 0)
    assert estimates(session_factory, run_id) == [ESTIMATES, ESTIMATES]
    assert decision_records(session_factory, run_id) == [("budget_decision", "completed_later", BUDGETS[budget][2])]
    assert "approve_once" not in [row.status for row in rows(session_factory, ApprovalEvent, run_id=run_id)]
    (refusal,) = rows(session_factory, GovernanceEvent, run_id=run_id)
    assert (refusal.event_type, refusal.reason, refusal.decision) == ("run.transition_refused", INCOMPLETE, "refused")
    assert (refusal.details["action"], refusal.details["from_status"], refusal.details["to_status"]) == (action, status, status)
    assert client.state_store.run_states[run_id]["status"] == status
    leased = f"tenant:{tenant}:lease:{run_id}" in client.state_store.token_leases
    assert leased is (status in {"queued", "awaiting_approval"})

    # The person repeats the action on the status they see now.
    if budget == "denied":
        code = {"resume": "run_not_resumable", "requeue": "run_not_in_dlq", "approve_once": "run_not_awaiting_approval"}[action]
        assert_refused(act(client, action, run_id, by), by, code, "denied")
        assert work(client, session_factory, run_id) == "denied" and pg.run_async(lambda: costs(session_factory, run_id)) == []
        return
    again = "approve_once" if status == "awaiting_approval" else action
    assert act(client, again, run_id, by).status_code == 200
    assert messages(client, run_id) == 1 and work(client, session_factory, run_id) == "completed"
    assert pg.run_async(lambda: costs(session_factory, run_id)) == ONE_EXECUTION
    assert estimates(session_factory, run_id) == [ESTIMATES, ESTIMATES] and len(decision_records(session_factory, run_id)) == 1
    attempts = [row.status for row in rows(session_factory, WorkerAttempt, run_id=run_id)]
    assert attempts == (["requeued", "completed"] if action == "requeue" else ["completed"])


@pytest.mark.parametrize("later", ["", "resumed", "requeued", "released"])
@pytest.mark.parametrize("by", ["api", "dashboard"])
@pytest.mark.parametrize("action", ACTIONS)
def test_t54_an_unverified_run_stays_as_it_is(client, session_factory, tenant, action, by, later):
    """The ledger has exactly the rows of the platform, and still shows no decision (A36)."""
    run_id, status = old_run(client, session_factory, tenant, action, ledger=True, later=later), OLD_STATUS[action]
    before, executor = snapshot(session_factory), Counting()
    for _ in range(2):
        assert_refused(act(client, action, run_id, by), by, UNVERIFIED, status)
        assert work(client, session_factory, run_id, executor) == status
    after = snapshot(session_factory)
    assert changed(before, after) == {"governance_events", "audit_chain_entries"}
    added = after["governance_events"][len(before["governance_events"]):]
    assert [(row["event_type"], row["reason"], row["details"]["action"]) for row in added] == [
        ("run.transition_refused", UNVERIFIED, action)] * 2
    assert all(row["user_id"] for row in added)
    assert (messages(client, run_id), executor.calls, client.state_store.token_leases) == (0, 0, {})
    if action == "resume":  # the page of the run says it before anyone tries
        page = client.get(f"/dashboard/runs/{run_id}").text
        assert REASONS[UNVERIFIED] in page and f'action="/dashboard/runs/{run_id}/resume"' not in page


@pytest.mark.parametrize("ledger", [False, True], ids=["undecided", "unverified"])
@pytest.mark.parametrize("by", ["api", "dashboard"])
@pytest.mark.parametrize("decision, status", [("deny", "denied"), ("request_changes", "awaiting_approval")])
def test_t54_other_approval_decisions_need_no_budget_decision(client, session_factory, tenant, by, decision, status, ledger):
    run_id = old_run(client, session_factory, tenant, "approve_once", ledger=ledger)
    before = estimates(session_factory, run_id)
    assert act(client, decision, run_id, by).status_code == 200
    assert status_of(session_factory, run_id) == status and messages(client, run_id) == 0
    assert estimates(session_factory, run_id) == before and decision_records(session_factory, run_id) == []


@pytest.mark.parametrize("ledger", [False, True], ids=["undecided", "unverified"])
@pytest.mark.parametrize("change, code", [("completed", "run_not_resumable"), ("review", "run_under_review"), ("running", "run_not_resumable")])
def test_t54_a_run_that_cannot_be_resumed_anyway_gets_no_decision(client, session_factory, tenant, change, code, ledger):
    run_id = old_run(client, session_factory, tenant, "resume", ledger=ledger)

    async def use(session: AsyncSession) -> None:
        run = await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))
        if change == "review":
            session.add(EvaluationReview(review_id=f"review_{run_id}", run_id=run_id, tenant_id=tenant, status="open", priority="P1"))
        else:
            run.status = change
        if change == "running":
            session.add(WorkerAttempt(run_id=run_id, attempt_number=1, status="running"))

    in_session(session_factory, use)
    before = snapshot(session_factory)
    assert act(client, "resume", run_id).json()["error"]["code"] == code
    assert changed(before, snapshot(session_factory)) == {"governance_events", "audit_chain_entries"}


def test_t54_a_stalled_execution_of_an_undecided_run_is_ended_and_the_budget_decided(client, session_factory, tenant):
    """v1.6.6 executed such runs; one that was interrupted there is still ``running`` after the upgrade."""
    run_id = old_run(client, session_factory, tenant, "resume", ledger=False)

    async def use(session: AsyncSession) -> None:
        (await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id))).status = "running"
        session.add(WorkerAttempt(run_id=run_id, attempt_number=1, status="running"))

    in_session(session_factory, use)
    execute(session_factory, AGE_CLAIM, run_id)
    assert_refused(act(client, "resume", run_id), "api", INCOMPLETE, "queued")
    assert [row.status for row in rows(session_factory, WorkerAttempt, run_id=run_id)] == ["superseded"]
    assert (messages(client, run_id), estimates(session_factory, run_id)) == (0, [ESTIMATES, ESTIMATES])
    assert act(client, "resume", run_id).status_code == 200 and work(client, session_factory, run_id) == "completed"


def test_t54_two_people_at_the_same_time_make_one_decision(client, session_factory, tenant):
    run_id = old_run(client, session_factory, tenant, "resume", ledger=False)

    def resume() -> Use:
        async def use(session: AsyncSession) -> None:
            await runs.post_run_resume(
                run_id, ResumeRunRequest(resume_reason="again"), auth_context=AuthContext(enabled=False), session=session,
                state_store=client.state_store, event_publisher=client.event_publisher)

        return use

    assert pg.run_async(lambda: meet(session_factory, resume(), resume())) == (INCOMPLETE, INCOMPLETE)
    assert estimates(session_factory, run_id) == [ESTIMATES, ESTIMATES] and len(decision_records(session_factory, run_id)) == 1
    assert messages(client, run_id) == 0


def test_t54_ledger_rows_that_arrive_while_the_decision_waits_are_no_evidence(client, session_factory, tenant):
    """The first look says ``undecided``; the row of a client is there once the run is locked."""
    from app.services.run_submission import finish_submission
    from app.services.run_transitions import lock_run

    run_id = old_run(client, session_factory, tenant, "resume", ledger=False)

    async def report(session: AsyncSession) -> None:
        await lock_run(session, run_id)
        session.add(UsageEvent(
            usage_id=f"usage_{uuid.uuid4().hex}", run_id=run_id, tenant_id=tenant, resource_type="model", usage_unit="input_tokens", quantity=1))
        await session.commit()

    answers: list[Any] = []

    async def finish(session: AsyncSession) -> None:
        answers.append(await finish_submission(session, client.state_store, run_id))

    assert pg.run_async(lambda: meet(session_factory, report, finish)) == ("ok", "ok")
    assert answers == [None] and state_of(session_factory, run_id) == "unverified"
    assert estimates(session_factory, run_id) == [[""], []] and decision_records(session_factory, run_id) == []


# --- Redis fails after the commit -------------------------------------------------------------------------------------


@pytest.fixture
def no_state_display(client, monkeypatch) -> SimpleNamespace:
    async def broken(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("redis is gone")

    return SimpleNamespace(start=lambda: monkeypatch.setattr(client.state_store, "set_run_state", broken))


@pytest.mark.parametrize("entry", ENTRIES)
def test_a_submission_is_published_although_its_state_cannot_be_shown(client, session_factory, tenant, no_state_display, entry):
    no_state_display.start()
    before = redis_failures("state")
    assert send(client, entry, tenant) == "queued"
    (run,) = rows(session_factory, AgentRun, tenant_id=tenant)
    assert (run.status, messages(client, run.run_id), redis_failures("state") - before) == ("queued", 1, 1)


@pytest.mark.parametrize("by", ["api", "dashboard"])
@pytest.mark.parametrize("action", ACTIONS)
def test_an_action_is_published_although_the_state_cannot_be_shown(client, session_factory, tenant, no_state_display, action, by):
    waiting = ASKS if action == "approve_once" else {}
    run_id = submitted(client, session_factory, tenant, **waiting)
    if action == "requeue":
        assert work(client, session_factory, run_id, Counting(RuntimeError("x")), max_attempts=1) == "failed"
    client.event_publisher.events.clear()
    no_state_display.start()
    before = redis_failures("state")
    assert act(client, action, run_id, by).status_code == 200
    assert (status_of(session_factory, run_id), messages(client, run_id), redis_failures("state") - before) == ("queued", 1, 1)


@pytest.mark.parametrize("path", ["/v1/approvals/expire-stale", "/dashboard/approvals/expire-stale"])
def test_every_expired_approval_is_counted_when_its_state_cannot_be_shown(client, session_factory, tenant, no_state_display, path):
    waiting = {**ASKS, "metadata": {"approval_ttl_seconds": -1}}
    run_ids = [submitted(client, session_factory, tenant, **waiting) for _ in range(2)]
    no_state_display.start()
    before = redis_failures("state")
    assert client.post(path).status_code == 200
    assert [status_of(session_factory, run_id) for run_id in run_ids] == ["denied", "denied"]
    assert redis_failures("state") - before >= 2
