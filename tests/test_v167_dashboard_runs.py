"""v1.6.7: run state transition rules on the Dashboard (D3, D6, D7, D28, D35, D37).

T10 the buttons and their reasons on Run Detail and Worker, the answer to a refused form post and the actor of the
governance event; T53 the manual lease release and the approval decision work on the current row. Every write is
checked in a new session.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.finops import UsageEvent
from app.models.governance_event import GovernanceEvent
from app.ui import security
from app.ui.routers import approvals, finops, runs, worker
from tests.test_v167_run_transitions import (
    TABLES,
    attempt_statuses,
    lease_statuses,
    make_run,
    outside,
    submit,
    work,
)
from tests.v166_fixtures import (
    World,
    copied_session_factory,
    world_of,
    world_template,  # noqa: F401 - pytest fixture
)

UNDER_REVIEW = (
    "The run is held by its post-execution review; see its review page. | 此執行受事後審查限制，請查看審查頁面。")
NOT_RESUMABLE = "Only a failed or queued run, or one that has been running for more than 15 minutes, can be resumed. | 只有失敗、排隊中，或執行超過 15 分鐘的執行可以恢復。"
NOT_IN_DLQ = "The run has no dead-letter entry that this action applies to. | 此執行沒有可套用此操作的死信紀錄。"


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    yield world_of(world_template, client, session_factory, monkeypatch)
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fresh_denial_log():
    security.reset_denial_log()
    yield
    security.reset_denial_log()


def forms(html: str) -> set[str]:
    return set(re.findall(r'<form method="post" action="([^"]+)"', html))


def blocked(html: str, action: str) -> list[tuple[bool, str]]:
    """Each blocked action on the page: (its button is disabled, the reason shown)."""
    found = re.findall(rf'<div[^>]*data-testid="{action}-blocked">(.*?)</div>', html, re.S)
    return [
        (bool(re.search(r"<button[^>]*\sdisabled[\s>]", block)), re.search(r'class="muted">(.*?)</span>', block, re.S).group(1))
        for block in found
    ]


def dlq_row(html: str, run_id: str) -> str:
    table = html.split("Dead Letter Queue", 1)[1].split("Recent Attempts", 1)[0]
    (row,) = [part for part in table.split("<tr>") if f'href="/dashboard/runs/{run_id}"' in part]
    return row


def post(world: World, path: str, **data: str):
    return world.client.post(path, data=data, follow_redirects=False)


def resume(world: World, run_id: str, **data: str):
    return post(world, f"/dashboard/runs/{run_id}/resume", **data)


def requeue(world: World, run_id: str, **data: str):
    return post(world, f"/dashboard/worker/dlq/{run_id}/requeue", **data)


def resolve(world: World, run_id: str, **data: str):
    return post(world, f"/dashboard/worker/dlq/{run_id}/resolve", **data)


def release(world: World, run_id: str):
    return post(world, f"/dashboard/costs/leases/{run_id}/release", reason="cleanup")


def lease_copy(world: World, run_id: str) -> dict[str, Any] | None:
    """The lease in the state store; a released or settled one is gone from it."""
    return world.client.state_store.token_leases.get(f"tenant:{world.a.tenant_id}:lease:{run_id}")


def decide(world: World, run_id: str, decision: str):
    return post(world, f"/dashboard/approvals/{run_id}/decision", decision=decision, reason="seen", reviewer="someone")


def assert_refusal_page(response, code: str, reason: str, back: str) -> None:
    assert response.status_code == 409, (response.status_code, response.text[:300])
    assert response.headers["content-type"].startswith("text/html")
    assert f'data-testid="refusal-code">{code}</code>' in response.text
    assert reason in response.text and f'href="{back}"' in response.text


# --- T10: what the pages offer ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, reviews, reason",
    [
        ("failed", "none", ""),
        ("queued", "none", ""),
        ("completed", "none", NOT_RESUMABLE),
        ("running", "none", NOT_RESUMABLE),
        ("rejected", "confirmed", UNDER_REVIEW),
        ("review_required", "open", UNDER_REVIEW),
        ("queued", "open", UNDER_REVIEW),
        ("failed", "confirmed", UNDER_REVIEW),
    ],
)
def test_t10_run_detail_offers_resume_or_shows_why_not(world: World, signed_in, status, reviews, reason):
    run_id = make_run(world, status, reviews)
    signed_in(role="operator")
    html = world.client.get(f"/dashboard/runs/{run_id}").text
    assert (f"/dashboard/runs/{run_id}/resume" in forms(html)) is (not reason)
    assert ("Resume from Checkpoint</button>" in html) is (not reason)
    assert blocked(html, "resume") == ([(True, reason)] if reason else [])


def test_t10_a_role_that_may_not_act_sees_neither_button_nor_reason(world: World, signed_in):
    run_id = make_run(world, "failed", dead=True)
    signed_in(role="auditor")
    detail = world.client.get(f"/dashboard/runs/{run_id}").text
    page = world.client.get("/dashboard/worker").text
    assert f"/dashboard/runs/{run_id}/resume" not in forms(detail) and blocked(detail, "resume") == []
    assert not [path for path in forms(page) if "/worker/dlq/" in path] and blocked(page, "requeue") == []


@pytest.mark.parametrize(
    "status, reviews, reason",
    [
        ("failed", "none", ""),
        ("completed", "none", NOT_IN_DLQ),  # an entry that an older release left behind
        ("queued", "none", NOT_IN_DLQ),
        ("rejected", "confirmed", UNDER_REVIEW),
        ("failed", "open", UNDER_REVIEW),
    ],
)
def test_t10_the_worker_page_offers_requeue_or_shows_why_not(world: World, signed_in, status, reviews, reason):
    other = make_run(world, "failed", dead=True)
    run_id = make_run(world, status, reviews, dead=True)
    signed_in(role="admin")
    html = world.client.get("/dashboard/worker").text
    row = dlq_row(html, run_id)
    expected = {f"/dashboard/worker/dlq/{run_id}/resolve"}
    if not reason:
        expected.add(f"/dashboard/worker/dlq/{run_id}/requeue")
    assert forms(row) == expected and blocked(row, "requeue") == ([(True, reason)] if reason else [])
    assert ("Requeue Run</button>" in row) is (not reason)
    assert f"/dashboard/worker/dlq/{other}/requeue" in forms(dlq_row(html, other))  # each run is judged on its own


def test_t10_the_entry_of_a_missing_run_can_only_be_resolved(world: World, signed_in):
    world.create("dlq_attempt", world.a, run_id="run_gone")
    signed_in(role="admin")
    row = dlq_row(world.client.get("/dashboard/worker").text, "run_gone")
    assert forms(row) == {"/dashboard/worker/dlq/run_gone/resolve"}
    assert blocked(row, "requeue") == [(True, "The run no longer exists. | 此執行已不存在。")]


def test_t10_the_worker_page_asks_the_database_as_often_for_many_runs(world: World):
    def statements() -> int:
        seen: list[str] = []

        def record(conn, cursor, statement, *args: Any) -> None:
            seen.append(statement)

        sa_event.listen(Engine, "before_cursor_execute", record)
        try:
            assert world.client.get("/dashboard/worker").status_code == 200
        finally:
            sa_event.remove(Engine, "before_cursor_execute", record)
        return len(seen)

    make_run(world, "failed", dead=True)
    one = statements()
    for reviews in ("none", "open", "confirmed", "accepted"):
        make_run(world, "failed", reviews, dead=True)
    assert statements() == one


def test_t10_the_worker_page_opens_with_a_dead_letter_of_a_running_run(world: World):
    run_id = make_run(world, "running", dead=True)
    page = world.client.get("/dashboard/worker")
    assert page.status_code == 200 and forms(dlq_row(page.text, run_id)) == {f"/dashboard/worker/dlq/{run_id}/resolve"}


def test_t10_a_refusal_page_escapes_what_it_shows():
    page = runs.refusal_page('<b>"', "<i>", '/x"><script>').body.decode()
    assert "<b>" not in page and "<i>" not in page and "<script>" not in page
    assert "This action is not available now. | 目前無法執行此操作。" in page


# --- T10: what a form post does ---------------------------------------------------------------------------------------


def assert_only_refused(world: World, before, around, run_id: str, action: str, status: str, code: str, actor: str) -> None:
    changes = world.diff(before)
    assert set(changes) == {"governance_events", "audit_chain_entries"}, changes.keys()
    (event,) = changes["governance_events"].added.values()
    assert (event["event_type"], event["run_id"], event["user_id"], event["reason"]) == (
        "run.transition_refused", run_id, actor, code)
    assert (event["details"]["action"], event["details"]["from_status"]) == (action, status)
    assert outside(world.client) == around


@pytest.mark.parametrize(
    "status, reviews, code, reason",
    [
        ("rejected", "confirmed", "run_under_review", UNDER_REVIEW),
        ("review_required", "open", "run_under_review", UNDER_REVIEW),
        ("completed", "none", "run_not_resumable", NOT_RESUMABLE),
    ],
)
def test_t10_a_refused_resume_is_a_readable_409(world: World, signed_in, status, reviews, code, reason):
    run_id = make_run(world, status, reviews, dead=True)
    user = signed_in(role="operator").user
    before, around = world.snapshot(*TABLES), outside(world.client)
    assert_refusal_page(resume(world, run_id), code, reason, f"/dashboard/runs/{run_id}")
    assert_only_refused(world, before, around, run_id, "resume", status, code, f"user:{user.username}")


def test_t10_a_second_requeue_is_a_readable_409(world: World, signed_in):
    run_id = make_run(world, "failed", dead=True)
    user = signed_in(role="admin").user
    assert requeue(world, run_id).status_code == 200
    assert world.row(AgentRun, run_id=run_id).status == "queued"
    assert lease_statuses(world, run_id) == ({"active"}, "active")
    assert world.client.state_store.run_states[run_id]["status"] == "queued"
    assert [item["key"] for item in world.client.event_publisher.events] == [run_id]
    before, around = world.snapshot(*TABLES), outside(world.client)
    assert_refusal_page(requeue(world, run_id), "run_not_in_dlq", NOT_IN_DLQ, "/dashboard/worker")
    assert_only_refused(world, before, around, run_id, "requeue", "queued", "run_not_in_dlq", f"user:{user.username}")


def test_t10_a_held_run_is_not_requeued(world: World, signed_in):
    run_id = make_run(world, "rejected", "confirmed", dead=True)
    user = signed_in(role="admin").user
    before, around = world.snapshot(*TABLES), outside(world.client)
    assert_refusal_page(requeue(world, run_id), "run_under_review", UNDER_REVIEW, "/dashboard/worker")
    assert_only_refused(world, before, around, run_id, "requeue", "rejected", "run_under_review", f"user:{user.username}")


def test_t10_resolve_closes_an_old_entry_and_leaves_the_run_and_lease(world: World, signed_in):
    run_id = make_run(world, "completed", dead=True)
    user = signed_in(role="admin").user
    assert resolve(world, run_id).status_code == 200
    assert world.row(AgentRun, run_id=run_id).status == "completed"
    assert attempt_statuses(world, run_id)[-1] == "dlq_resolved"
    assert lease_statuses(world, run_id) == ({"active"}, "active")
    assert world.client.event_publisher.events == [] and world.client.state_store.token_leases == {}
    event = world.row(GovernanceEvent, run_id=run_id)
    assert (event.event_type, event.user_id) == ("run.dlq_resolved", f"user:{user.username}")
    before = world.snapshot(*TABLES)
    assert_refusal_page(resolve(world, run_id), "run_not_in_dlq", NOT_IN_DLQ, "/dashboard/worker")
    assert set(world.diff(before)) == {"governance_events", "audit_chain_entries"}


def test_t10_resolve_of_a_failed_run_releases_the_lease_and_its_copy(world: World, signed_in):
    run_id = submit(world)  # the submission takes the lease and its copy
    _set_run(world, run_id, status="failed")
    world.create("dlq_attempt", world.a, run_id=run_id)
    signed_in(role="admin")
    assert lease_copy(world, run_id) is not None
    assert resolve(world, run_id).status_code == 200
    assert lease_statuses(world, run_id) == ({"released"}, "released")
    assert lease_copy(world, run_id) is None


ACTIONS = {
    "resume": (resume, "run.resumed", "operator"),
    "requeue": (requeue, "run.requeued", "admin"),
    "resolve": (resolve, "run.dlq_resolved", "admin"),
}


@pytest.mark.parametrize("action", ACTIONS)
def test_t10_the_actor_is_the_signed_in_account_and_the_form_name_a_claim(world: World, signed_in, action):
    send, event_type, role = ACTIONS[action]
    run_id = make_run(world, "failed", dead=True)
    user = signed_in(role=role).user
    assert send(world, run_id, created_by="user:somebody-else").status_code == 200
    event = world.row(GovernanceEvent, run_id=run_id)
    own = f"user:{user.username}"
    assert (event.event_type, event.user_id) == (event_type, own)
    assert (event.details["actor"], event.details["claimed_by"]) == (own, "user:somebody-else")


@pytest.mark.parametrize("action", ACTIONS)
def test_t10_without_a_sign_in_the_actor_is_nobody(world: World, action):
    send, event_type, _ = ACTIONS[action]
    run_id = make_run(world, "failed", dead=True)
    assert send(world, run_id, created_by="me").status_code == 200
    event = world.row(GovernanceEvent, run_id=run_id)
    assert (event.event_type, event.user_id, event.details["claimed_by"]) == (event_type, "auth_disabled", "me")


def test_t10_a_resume_records_its_usage_once(world: World, signed_in):
    run_id = make_run(world, "failed")
    signed_in(role="operator")
    before = len(world.rows(UsageEvent, run_id=run_id))
    assert resume(world, run_id).status_code == 200
    assert len(world.rows(UsageEvent, run_id=run_id)) == before + 1
    assert world.row(AgentRun, run_id=run_id).status == "queued"
    assert lease_copy(world, run_id)["status"] == "active"
    assert [item["key"] for item in world.client.event_publisher.events] == [run_id]


@pytest.mark.parametrize("status", ["failed", "rejected"])
def test_t10_another_tenant_is_refused_before_the_state_is_looked_at(world: World, signed_in, status):
    run_id = make_run(world, status)
    signed_in(role="operator", tenant_id=world.b.tenant_id)
    before, around = world.snapshot(*TABLES), outside(world.client)
    response = resume(world, run_id)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "tenant_scope_denied")
    changes = world.diff(before)
    added = [row["event_type"] for row in changes.pop("governance_events").added.values()]
    changes.pop("audit_chain_entries", None)
    assert added == ["access.denied"] and changes == {} and outside(world.client) == around


@pytest.mark.parametrize("action", ["approve", "resume", "requeue"])
def test_t10_a_worker_that_is_faster_than_the_request_keeps_its_result(world: World, monkeypatch, action):
    """The lease changes once, in the transaction that queues the run; nothing is written after that commit."""
    run_id = submit(world)
    values = {"status": "awaiting_approval" if action == "approve" else "failed"}
    _set_run(world, run_id, **values)
    if action == "requeue":
        world.create("dlq_attempt", world.a, run_id=run_id)
    module, name = {
        "approve": (approvals, "apply_approval_decision"),
        "resume": (runs, "resume_run_from_checkpoint"),
        "requeue": (worker, "requeue_dlq_run"),
    }[action]
    real, finished = getattr(module, name), []

    async def then_the_worker_finishes(*args: Any, **kwargs: Any):
        answer = await real(*args, **kwargs)
        finished.append(await asyncio.to_thread(work, world.client, world.session_factory, run_id))
        return answer

    monkeypatch.setattr(module, name, then_the_worker_finishes)
    send = {"approve": lambda: decide(world, run_id, "approve_once"), "resume": lambda: resume(world, run_id),
            "requeue": lambda: requeue(world, run_id)}[action]
    assert send().status_code == 200 and finished == ["completed"]
    run = world.row(AgentRun, run_id=run_id)
    assert run.status == "completed" and {"evaluation_event", "execution_event"} <= set(run.evaluation_summary)
    assert lease_statuses(world, run_id) == ({"settled"}, "settled")


def _set_run(world: World, run_id: str, **values: Any) -> None:
    async def go() -> None:
        async with world.session_factory() as session:
            await session.execute(update(AgentRun).where(AgentRun.run_id == run_id).values(**values))
            await session.commit()

    asyncio.run(go())


# --- T53: manual release and approval decision ------------------------------------------------------------------------


def after_the_tenant_check(monkeypatch, module, change) -> list[Any]:
    """Await ``change`` after the request checked the tenant and before it goes on."""
    done: list[Any] = []
    real = module.ensure_tenant_access

    async def checked(*args: Any, **kwargs: Any):
        await real(*args, **kwargs)
        if not done:
            done.append(1)
            done.append(await asyncio.to_thread(change))

    monkeypatch.setattr(module, "ensure_tenant_access", checked)
    return done


def test_t53_a_release_sees_that_the_run_was_claimed(world: World, monkeypatch):
    run_id = submit(world)

    def claim() -> Any:
        _set_run(world, run_id, status="running")
        return world.snapshot(*TABLES)

    done = after_the_tenant_check(monkeypatch, finops, claim)
    around = outside(world.client)
    assert_refusal_page(
        release(world, run_id), "run_currently_running",
        "The lease of a running run cannot be released. | 執行中的 run 無法釋放租約。", "/dashboard/costs")
    assert world.diff(done[1]) == {} and outside(world.client) == around


def test_t53_a_release_keeps_the_result_of_a_run_that_finished_meanwhile(world: World, monkeypatch):
    run_id = submit(world)
    done = after_the_tenant_check(monkeypatch, finops, lambda: work(world.client, world.session_factory, run_id))
    assert release(world, run_id).status_code == 303 and done[1] == "completed"
    run = world.row(AgentRun, run_id=run_id)
    assert run.status == "completed" and {"evaluation_event", "execution_event"} <= set(run.evaluation_summary)
    assert run.evaluation_summary["run_state"]["status"] == "completed"
    assert lease_statuses(world, run_id) == ({"released"}, "released")


def test_t53_a_release_updates_the_copy_after_the_commit(world: World, monkeypatch, signed_in):
    run_id = submit(world)
    assert lease_copy(world, run_id) is not None
    user = signed_in(role="admin").user
    store, written, at_commit = world.client.state_store, [], []
    real = store.release_token_lease

    async def recorded(*args: Any, **kwargs: Any) -> Any:
        written.append(args[:2])
        return await real(*args, **kwargs)

    def committed(_: Session) -> None:
        at_commit.append(len(written))

    monkeypatch.setattr(store, "release_token_lease", recorded)
    sa_event.listen(Session, "after_commit", committed)
    try:
        assert post(world, f"/dashboard/costs/leases/{run_id}/release", reason="cleanup", actor="x", created_by="x").status_code == 303
    finally:
        sa_event.remove(Session, "after_commit", committed)
    assert written == [(world.a.tenant_id, run_id)] and at_commit and set(at_commit) == {0}
    (row,) = [row for row in world.rows(GovernanceEvent, run_id=run_id) if row.event_type == "finops_token_lease_released"]
    assert row.user_id == f"user:{user.username}"
    assert lease_statuses(world, run_id) == ({"released"}, "released")
    assert lease_copy(world, run_id) is None


@pytest.mark.parametrize("status", ["running", "failed"])
def test_t53_a_tenant_account_cannot_release_and_learns_nothing_of_the_state(world: World, signed_in, status):
    run_id = make_run(world, status)
    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    before = world.snapshot("cost_events", "agent_runs", "execution_plans")
    response = release(world, run_id)
    assert (response.status_code, response.json()["error"]["code"]) == (403, "permission_denied")
    assert world.diff(before) == {}


@pytest.mark.parametrize("decision", ["approve_once", "deny", "request_changes"])
def test_t53_an_approval_decides_on_the_current_status(world: World, monkeypatch, decision):
    run_id = world.create("awaiting_run", world.a).run_id

    def finish() -> Any:
        _set_run(world, run_id, status="completed")
        return world.snapshot(*TABLES)

    done = after_the_tenant_check(monkeypatch, approvals, finish)
    assert_refusal_page(
        decide(world, run_id, decision), "run_not_awaiting_approval",
        "Only a run that awaits approval can be decided. | 只有等待核准的執行可以決定。", "/dashboard/approvals")
    assert world.diff(done[1]) == {} and world.client.event_publisher.events == []


@pytest.mark.parametrize("decision, status, lease", [("approve_once", "queued", "active"), ("deny", "denied", "released")])
def test_t53_an_approval_changes_the_lease_and_its_copy_once(world: World, signed_in, decision, status, lease):
    run_id = submit(world)
    _set_run(world, run_id, status="awaiting_approval")
    user = signed_in(role="operator").user
    assert lease_copy(world, run_id) is not None
    if decision == "approve_once":
        world.client.state_store.token_leases.clear()  # so that the copy seen afterwards is the approval's
    assert decide(world, run_id, decision).status_code == 200
    assert world.row(AgentRun, run_id=run_id).status == status
    decided = [row.reviewer for row in world.rows(ApprovalEvent, run_id=run_id) if row.status == decision]
    assert decided == [f"user:{user.username}"]  # the form said "someone"
    assert lease_statuses(world, run_id) == ({lease}, lease)
    assert (lease_copy(world, run_id) or {}).get("status") == ("active" if lease == "active" else None)


def test_t53_an_expired_approval_releases_the_copy(world: World):
    run_id = submit(world)
    _set_run(world, run_id, status="awaiting_approval")
    world.create("awaiting_run", world.a)  # not overdue

    async def overdue() -> None:
        from datetime import datetime, timedelta, timezone

        from app.models.approval_event import ApprovalEvent

        async with world.session_factory() as session:
            past = datetime.now(timezone.utc) - timedelta(hours=1)
            session.add(ApprovalEvent(run_id=run_id, status="pending", expires_at=past))
            await session.commit()

    asyncio.run(overdue())
    assert lease_copy(world, run_id) is not None
    assert post(world, "/dashboard/approvals/expire-stale").status_code == 200
    assert world.row(AgentRun, run_id=run_id).status == "denied"
    assert lease_copy(world, run_id) is None
    assert world.client.state_store.run_states[run_id]["status"] == "denied"
