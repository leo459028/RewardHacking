"""v1.6.7 D28, D36, D40: older runs without a budget decision, next to the tenant check and to their earlier attempts.

The tenant is checked before anything is decided or recorded; an approval starts new work, so it ends the attempts
before it, like a resume; a run without a plan is decided like the others; ``list`` reads many runs with few queries.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import delete, update
from sqlalchemy import event as sa_event
from sqlalchemy.engine import Engine

from app.core.config import get_settings
from app.jobs import run_submission as job
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.control_plane import ExecutionPlan, ExecutionPlanStep
from app.models.governance_event import GovernanceEvent
from app.models.worker_attempt import WorkerAttempt
from app.services import run_submission
from tests.test_v167_run_transitions import (
    attempt_statuses,
    code_of,
    dlq_check,
    outside,
    session_factory,  # noqa: F401 - pytest fixture
    submit,
    work,
    world,  # noqa: F401 - pytest fixture
    world_update,
)
from tests.test_v167_submission_cli import add, cli, confirm, old_run, policy  # noqa: F401 - ``cli`` is a pytest fixture
from tests.v166_fixtures import World, world_template  # noqa: F401 - pytest fixture

INCOMPLETE, UNVERIFIED = "run_submission_incomplete", "run_submission_unverified"
STATUS = {"resume": "queued", "requeue": "failed", "approve_once": "awaiting_approval"}
DECISION = {"decision": "approve_once", "reviewer": "someone", "reason": "seen"}
API = {
    "resume": ("/v1/runs/{}/resume", {"resume_reason": "again"}),
    "requeue": ("/v1/worker/dlq/{}/requeue", None),
    "approve_once": ("/v1/approvals/{}/decision", DECISION),
}
PAGES = {
    "resume": ("/dashboard/runs/{}/resume", {"resume_reason": "again"}),
    "requeue": ("/dashboard/worker/dlq/{}/requeue", {}),
    "approve_once": ("/dashboard/approvals/{}/decision", DECISION),
}


def attempt(run_id: str, status: str, **values: Any) -> WorkerAttempt:
    return WorkerAttempt(run_id=run_id, attempt_number=1, status=status, failure_reason="boom", **values)


def waiting_run(world: World, action: str, *, ledger: bool) -> str:  # noqa: F811
    run_id = old_run(world, STATUS[action], ledger=ledger)
    if action == "requeue":
        add(world.session_factory, attempt(run_id, "dlq"))
    if action == "approve_once":
        expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        add(world.session_factory, ApprovalEvent(run_id=run_id, status="pending", expires_at=expires_at))
    return run_id


def act(world: World, action: str, run_id: str, **who: Any):  # noqa: F811
    path, body = API[action]
    return world.call("operator", "POST", path.format(run_id), json=body, **who)


# --- the tenant comes first -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ledger, code", [(False, INCOMPLETE), (True, UNVERIFIED)], ids=["undecided", "unverified"])
@pytest.mark.parametrize("action", API)
def test_the_api_checks_the_tenant_before_the_decision(world: World, action, ledger, code):  # noqa: F811
    run_id = waiting_run(world, action, ledger=ledger)
    before, around = world.snapshot(), outside(world.client)
    response = act(world, action, run_id, tenant=world.b)
    assert code_of(response) == (403, "tenant_mismatch") and STATUS[action] not in response.text
    assert world.diff(before) == {} and outside(world.client) == around
    assert code_of(act(world, action, run_id)) == (409, code)  # the same request of its own tenant


@pytest.mark.parametrize("ledger", [False, True], ids=["undecided", "unverified"])
@pytest.mark.parametrize("action", PAGES)
def test_the_dashboard_checks_the_tenant_before_the_decision(world: World, signed_in, action, ledger):  # noqa: F811
    run_id = waiting_run(world, action, ledger=ledger)
    signed_in(role="operator", tenant_id=world.b.tenant_id)
    before, around = world.snapshot(), outside(world.client)
    path, form = PAGES[action]
    response = world.client.post(path.format(run_id), data=form)
    assert response.status_code == 403 and STATUS[action] not in response.text and INCOMPLETE not in response.text
    changes = world.diff(before)
    assert set(changes) <= {"governance_events", "audit_chain_entries"} and outside(world.client) == around  # access.denied
    assert world.rows(GovernanceEvent, event_type="run.transition_refused") == []


# --- an approval ends the attempts before it --------------------------------------------------------------------------


@pytest.mark.parametrize("status, earlier, due, ended", [
    ("queued", "retry_scheduled", timedelta(days=-2), "superseded"),
    ("queued", "retry_scheduled", timedelta(hours=1), "superseded"),
    ("queued", "retry_dispatched", timedelta(days=-2), "superseded"),
    ("failed", "dlq", None, "requeued"),
])
def test_an_approved_run_executes_after_a_confirmation(world: World, cli, status, earlier, due, ended):  # noqa: F811
    run_id = old_run(world, status)
    next_retry_at = datetime.now(timezone.utc) + due if due is not None else None
    add(world.session_factory, attempt(run_id, earlier, next_retry_at=next_retry_at), policy(world.a.tenant_id, "require_approval"))
    assert cli(*confirm(run_id, "--apply"))[1]["status"] == "awaiting_approval"
    assert attempt_statuses(world, run_id) == [earlier]  # a denial would leave the failure as it was
    assert act(world, "approve_once", run_id).status_code == 200
    assert [item["key"] for item in world.client.event_publisher.events] == [run_id]
    assert work(world.client, world.session_factory, run_id) == "completed"
    assert attempt_statuses(world, run_id) == [ended, "completed"] and dlq_check(world)[1] == 0


@pytest.mark.parametrize("status", ["queued", "failed", "awaiting_approval"])
def test_a_new_wait_for_approval_gets_a_new_request(world: World, cli, status):  # noqa: F811
    """An overdue request of an earlier wait would deny the run at the next sweep, before anyone could decide."""
    run_id = old_run(world, status)
    past = datetime.now(timezone.utc) - timedelta(days=2)
    add(world.session_factory, ApprovalEvent(run_id=run_id, status="pending", expires_at=past), policy(world.a.tenant_id, "require_approval"))
    assert cli(*confirm(run_id, "--apply"))[1]["status"] == "awaiting_approval"
    same_wait = status == "awaiting_approval"  # nobody answered in time, so the sweep still ends it
    rows = sorted(world.rows(ApprovalEvent, run_id=run_id), key=lambda row: row.id)
    assert len(rows) == (1 if same_wait else 2)
    shown = world.row(AgentRun, run_id=run_id).evaluation_summary["approval"]
    limit = datetime.fromisoformat(shown["expires_at"]).replace(tzinfo=None)
    assert shown["expired"] is same_wait and limit == rows[-1].expires_at.replace(tzinfo=None)
    response = world.call("operator", "POST", "/v1/approvals/expire-stale")
    assert response.json()["run_ids"] == ([run_id] if same_wait else [])
    assert world.row(AgentRun, run_id=run_id).status == ("denied" if same_wait else "awaiting_approval")


# --- a command that fails ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["list", "confirm"])
def test_a_failure_is_not_reported_as_not_applicable(world: World, monkeypatch, capsys, command):  # noqa: F811
    run_id = old_run(world)

    async def broken(*args: Any, **kwargs: Any):
        raise RuntimeError("DETAIL: secret-row-content")

    monkeypatch.setattr(job, "submission_states" if command == "list" else "confirm_submission", broken)
    capsys.readouterr()
    argv = ["list"] if command == "list" else confirm(run_id, "--apply")
    code = job.main(argv, session_factory=world.session_factory, state_store=world.client.state_store)
    out, err = capsys.readouterr()
    body = json.loads(out)
    assert code == 3 and "secret-row-content" not in out + err
    assert body["action"] == command and body["error"]["code"] == "run_submission_job_failed"
    assert "RuntimeError" in body["error"]["message"]


def test_an_invalid_setting_is_a_failure_too(monkeypatch, capsys):
    monkeypatch.setenv("APPROVAL_TTL_SECONDS", "secret-setting")
    get_settings.cache_clear()
    try:
        code = job.main(["list"])
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    assert code == 3 and json.loads(out)["error"]["code"] == "run_submission_job_failed" and "secret-setting" not in out + err


# --- a run without a plan ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("action", ["resume", "requeue"])
def test_a_run_without_a_plan_is_decided_and_can_be_queued_again(world: World, action):  # noqa: F811
    run_id = waiting_run(world, action, ledger=False)
    for model in (ExecutionPlanStep, ExecutionPlan):
        world_update(world, delete(model).where(model.run_id == run_id))
    assert code_of(act(world, action, run_id)) == (409, INCOMPLETE)
    assert world.client.event_publisher.events == []
    for _ in range(2):  # the row that a resume writes into the ledger changes nothing: the decision is recorded
        assert act(world, action, run_id).status_code == 200
        if action == "requeue":
            break
    assert work(world.client, world.session_factory, run_id) == "awaiting_approval"
    assert act(world, "approve_once", run_id).status_code == 200


# --- the run changed while the decision waited ------------------------------------------------------------------------


def test_a_run_that_was_denied_meanwhile_gets_the_refusal_of_the_action(world: World, monkeypatch):  # noqa: F811
    run_id, real = waiting_run(world, "resume", ledger=False), run_submission.lock_run

    async def denied_first(session, locked_id):
        async with world.session_factory() as other:
            await other.execute(update(AgentRun).where(AgentRun.run_id == run_id).values(status="denied"))
            await other.commit()
        return await real(session, locked_id)

    monkeypatch.setattr(run_submission, "lock_run", denied_first)
    response = act(world, "resume", run_id)
    assert code_of(response) == (409, "run_not_resumable") and response.json()["error"]["status"] == "denied"
    assert [row.reason for row in world.rows(GovernanceEvent, run_id=run_id)] == ["run_not_resumable"]


# --- list -------------------------------------------------------------------------------------------------------------


def test_list_pages_through_the_runs_with_a_fixed_number_of_queries(world: World, cli, monkeypatch):  # noqa: F811
    expected = {old_run(world, "failed", ledger=ledger): "unverified" if ledger else "undecided" for ledger in (False, True, False)}
    held = old_run(world, "failed")
    world.create("review", world.a, run_id=held, status="open")
    theirs = world.create("run", world.b, status="failed").run_id  # rows of the other tenant under the ID of an own run
    expected[theirs] = "undecided"
    world.create("cost_event", world.a, run_id=theirs)
    statements: list[str] = []

    def count(conn, cursor, statement, *rest) -> None:
        statements.append(statement)

    def queries() -> tuple[int, dict[str, Any]]:
        statements.clear()
        code, answer = cli("list")
        assert code == 0
        return len(statements), answer

    sa_event.listen(Engine, "before_cursor_execute", count)
    try:
        few, answer = queries()
        for _ in range(12):
            submit(world)
        many, again = queries()
        monkeypatch.setattr(job, "LIST_CHUNK", 2)
        paged = queries()[1]
    finally:
        sa_event.remove(Engine, "before_cursor_execute", count)
    assert {row["run_id"]: row["submission_state"] for row in answer["runs"]} == expected
    assert (answer["undecided"], answer["unverified"], answer["held_by_review"]) == (3, 1, 1)
    assert answer == again == paged and few == many
    get_settings.cache_clear()
