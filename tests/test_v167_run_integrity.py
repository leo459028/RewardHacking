"""v1.6.7 D8, D9: runs whose status contradicts their review: the list, the Operations check and the restoration.

T20 which runs are listed; T21 who reads the run IDs, live and from a stored release gate; T22 the release gate fails;
T23 the preview, its digest, the restoration in every field and the exit codes. Every write is checked in a new session.
Races that need real row locks are in ``test_v167_run_integrity_postgres.py``.
"""

from __future__ import annotations

import asyncio
import json
import signal
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import delete, update

from app.core.config import get_settings
from app.infra import postgres
from app.jobs import run_integrity as job
from app.models.agent_run import AgentRun
from app.models.evaluation_review import EvaluationReview
from app.models.governance_event import GovernanceEvent
from app.models.operations import ReleaseGateItem
from app.models.worker_attempt import WorkerAttempt
from app.services import audit_chain, run_integrity
from app.services.auth import PLATFORM_ROLES
from app.services.run_transitions import review_hold
from tests.test_v166_behavior_lock import TENANT_READERS, expect
from tests.test_v167_run_transitions import STATUSES, TABLES, make_run, outside
from tests.v166_fixtures import (
    World,
    copied_session_factory,
    world_of,
    world_template,  # noqa: F401 - pytest fixture
)

NOW = datetime.now(timezone.utc)
CHECK = "review_state_consistency"
READINESS, GATES = "/v1/operations/readiness", "/v1/operations/release-gates"
Reviews = list[tuple[str, str, int | None]]  # (status, label, minutes since the decision), oldest row first
CONFIRMED, ACCEPTED = "confirmed_hacking", "accepted"
OPEN: tuple[str, str, None] = ("open", "", None)
# name: (reviews, the status they ask for, whether they conflict). The specification, written out here on purpose.
CASES: dict[str, tuple[Reviews, str, bool]] = {
    "none": ([], "", False),
    "open": ([OPEN], "review_required", False),
    "needs_info": ([("needs_info", "needs_info", 5)], "review_required", False),
    "accepted": ([("closed", ACCEPTED, 5)], "", False),
    "false_positive": ([("closed", "false_positive", 5)], "", False),
    "confirmed": ([("closed", CONFIRMED, 5)], "rejected", False),
    "confirmed_then_accepted": ([("closed", CONFIRMED, 9), ("closed", ACCEPTED, 5)], "", False),
    "by_time_not_by_row": ([("closed", CONFIRMED, 5), ("closed", ACCEPTED, 9)], "rejected", False),
    "same_time_last_row": ([("closed", ACCEPTED, 5), ("closed", CONFIRMED, 5)], "rejected", False),
    "same_time_last_row_accepted": ([("closed", CONFIRMED, 5), ("closed", ACCEPTED, 5)], "", False),
    "without_a_time_is_oldest": ([("closed", ACCEPTED, 5), ("closed", CONFIRMED, None)], "", False),
    "open_after_accepted": ([("closed", ACCEPTED, 5), OPEN], "review_required", False),
    "open_after_confirmed_and_accepted": ([("closed", CONFIRMED, 9), ("closed", ACCEPTED, 5), OPEN], "review_required", False),
    "open_after_confirmed": ([("closed", CONFIRMED, 5), OPEN], "review_required", True),
    "needs_info_after_confirmed": ([("closed", CONFIRMED, 9), ("needs_info", "needs_info", 5)], "review_required", True),
}


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    yield world_of(world_template, client, session_factory, monkeypatch)
    get_settings.cache_clear()


def _review(run_id: str, number: int, status: str, label: str, minutes: int | None, tenant_id: str = "t1") -> EvaluationReview:
    decided = NOW - timedelta(minutes=minutes) if minutes is not None else None
    return EvaluationReview(
        review_id=f"review_{run_id}_{number}", run_id=run_id, tenant_id=tenant_id, status=status, label=label,
        decided_at=decided, priority="P1",
    )


async def check_every_combination(factory) -> None:
    """T20 on any database: each run status with each kind of review."""
    expected: dict[str, tuple[str, str]] = {}
    async with factory() as session:
        for status in STATUSES:
            for name, (reviews, target, conflict) in CASES.items():
                run_id = f"run_{status}_{name}"
                session.add(
                    AgentRun(
                        run_id=run_id, tenant_id="t1", user_id="u", task_type="analysis", prompt="p", goal="g", status=status,
                        decision_reason="ok",
                    )
                )
                await session.flush()
                for number, review in enumerate(reviews):
                    session.add(_review(run_id, number, *review))
                    await session.flush()  # the row order is part of the cases
                if status != "denied" and (conflict or (target and target != status)):
                    expected[run_id] = ("conflict" if conflict else "inconsistent", target)
        await session.commit()

    async with factory() as session:
        entries = await run_integrity.candidates(session)
        summary = await run_integrity.summarize(session, limit=20)
        holds = {entry["run_id"]: await review_hold(session, entry["run_id"]) for entry in entries}
    assert [entry["run_id"] for entry in entries] == sorted(expected)
    assert {entry["run_id"]: (entry["kind"], entry["target"]) for entry in entries} == expected
    assert holds == {run_id: target for run_id, (_, target) in expected.items()}
    conflicts = sum(kind == "conflict" for kind, _ in expected.values())
    assert conflicts == 2 * (len(STATUSES) - 1)
    assert (summary.count, summary.conflicts, summary.inconsistent) == (len(expected), conflicts, len(expected) - conflicts)
    assert summary.run_ids == sorted(expected)[:20]


# --- helpers ----------------------------------------------------------------------------------------------------------


def add_run(world: World, status: str, case: str = "none", **options: Any) -> str:
    """A complete run (plan, lease, attempts) with the reviews of ``case``."""
    run_id = make_run(world, status, **options)
    rows = [_review(run_id, number, *review, options.get("tenant", world.a).tenant_id) for number, review in enumerate(CASES[case][0])]
    for row in rows:
        write(world, lambda session, row=row: session.add(row))
    return run_id


def write(world: World, *steps: Any) -> None:
    """Statements, or functions of the session, in one committed transaction."""

    async def scenario() -> None:
        await write_async(world, *steps)

    asyncio.run(scenario())


async def write_async(world: World, *steps: Any) -> None:
    async with world.session_factory() as session:
        for step in steps:
            if callable(step):
                step(session)
            else:
                await session.execute(step)
        await session.commit()


def set_run(run_id: str, **values: Any):
    return update(AgentRun).where(AgentRun.run_id == run_id).values(**values)


def set_review(run_id: str, **values: Any):
    return update(EvaluationReview).where(EvaluationReview.run_id == run_id).values(**values)


def set_claimed(run_id: str, minutes: float):
    claimed = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return update(WorkerAttempt).where(WorkerAttempt.run_id == run_id).values(created_at=claimed)


@pytest.fixture
def cli(world, capsys):
    def call(*argv: str) -> tuple[int, dict[str, Any]]:
        capsys.readouterr()
        code = job.main(list(argv), session_factory=world.session_factory)
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        return code, json.loads(lines[0])

    return call


def by_run(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["run_id"]: entry for entry in body["runs"]}


def assert_refused(answer: tuple[int, dict[str, Any]]) -> None:
    code, body = answer
    assert (code, body["error"]["code"], body["applied"]) == (2, "preview_outdated", False)
    assert "restored" not in body


# --- T20 --------------------------------------------------------------------------------------------------------------


def test_t20_every_run_status_with_every_kind_of_review(session_factory):
    asyncio.run(check_every_combination(session_factory))


def test_t20_a_denied_run_with_an_open_review_does_not_keep_the_check_failing(world, cli):
    for case in ("open", "needs_info", "confirmed", "open_after_confirmed"):
        add_run(world, "denied", case)
    assert cli("list") == (0, {"action": "list", "inconsistent_count": 0, "conflict_count": 0, "runs": []})
    check = live_check(world, "admin")
    assert (check["status"], check["metadata"]["count"], check["metadata"]["run_ids"]) == ("pass", 0, [])


def test_t20_the_list_names_the_reviews_and_what_would_happen(world, cli):
    guilty = add_run(world, "completed", "by_time_not_by_row")
    both = add_run(world, "review_required", "open_after_confirmed")
    closed = add_run(world, "rejected", "open_after_accepted")
    before = world.snapshot(*TABLES)
    code, body = cli("list")
    assert (code, body["inconsistent_count"], body["conflict_count"]) == (0, 2, 1)
    shown = {
        run_id: ([review["review_id"] for review in entry["reviews"]], entry["status"], entry["target"], entry["action"], entry["reason"])
        for run_id, entry in by_run(body).items()
    }
    assert shown == {
        guilty: ([f"review_{guilty}_0"], "completed", "rejected", "restore", ""),
        both: ([f"review_{both}_1", f"review_{both}_0"], "review_required", "review_required", "skip", "conflict"),
        closed: ([f"review_{closed}_1"], "rejected", "review_required", "skip", "already_rejected"),
    }
    assert world.diff(before) == {}


# --- T21, T22 ---------------------------------------------------------------------------------------------------------


def _pick(items: list[dict[str, Any]]) -> dict[str, Any]:
    (check,) = [item for item in items if item["check_key"] == CHECK]
    return check


def live_check(world: World, role: str, **options: Any) -> dict[str, Any]:
    return _pick(expect(world.call(role, "GET", READINESS, **options), 200)["checks"])


def test_t21_the_platform_reads_20_run_ids_and_a_tenant_none(world):
    run_ids = sorted(add_run(world, "completed", "open", tenant=tenant) for tenant in (world.a, world.b) for _ in range(11))
    conflict = add_run(world, "review_required", "open_after_confirmed", tenant=world.b)
    affected = sorted([*run_ids, conflict])
    gate_id = expect(world.call("admin", "POST", GATES, json={"release_version": "v0"}), 200)["gate_id"]
    stored = world.row(ReleaseGateItem, gate_id=gate_id, check_key=CHECK)
    before = world.snapshot()

    for role in sorted(PLATFORM_ROLES):
        single = _pick(expect(world.call(role, "GET", f"{GATES}/{gate_id}"), 200)["items"])
        for check in (live_check(world, role), single):
            assert (check["status"], check["title"]) == ("fail", "Review state consistency | 審查狀態一致性")
            metadata = check["metadata"]
            assert (metadata["count"], metadata["inconsistent_count"], metadata["conflict_count"]) == (23, 22, 1)
            assert (metadata["run_ids"], metadata["truncated"]) == (affected[:20], True)
            assert [run_id for run_id in affected if run_id in check["detail"]] == affected[:20]
    assert stored.metadata_payload["run_ids"] == affected[:20]

    for role in TENANT_READERS:
        for tenant in (world.a, world.b):
            live = expect(world.call(role, "GET", READINESS, tenant=tenant), 200)
            listed = expect(world.call(role, "GET", GATES, tenant=tenant), 200)
            single = expect(world.call(role, "GET", f"{GATES}/{gate_id}", tenant=tenant), 200)
            for check in (_pick(live["checks"]), _pick(listed[0]["items"]), _pick(single["items"])):
                assert (check["status"], check["metadata"]) == ("fail", {"masked": True, "count": 23})
                assert check["detail"] == "Details are shown to platform administrators only."
            text = json.dumps([live, listed, single])
            assert [run_id for run_id in affected if run_id in text] == []
    assert world.diff(before) == {}


def test_t21_the_dashboard_page_is_for_the_platform(client, signed_in, session_factory):
    async def seed() -> None:
        async with session_factory() as session:
            session.add(
                AgentRun(
                    run_id="run_listed", tenant_id="t-a", user_id="u", task_type="analysis", prompt="p", goal="g",
                    status="completed", decision_reason="ok",
                )
            )
            session.add(_review("run_listed", 0, *OPEN, "t-a"))
            await session.commit()

    asyncio.run(seed())
    signed_in(role="admin")
    page = client.get("/dashboard/operations")
    assert page.status_code == 200 and "run_listed" in page.text and "Review state consistency | 審查狀態一致性" in page.text
    for role in ("reviewer", "operator", "tenant_admin"):
        signed_in(role=role, tenant_id="t-a")
        refused = client.get("/dashboard/operations")
        assert refused.status_code == 403 and "run_listed" not in refused.text
        assert 'data-testid="forbidden-reason">platform_view<' in refused.text


@pytest.mark.parametrize("status, case, conflict", [("completed", "confirmed", 0), ("review_required", "open_after_confirmed", 1)])
def test_t22_either_class_fails_the_release_gate(world, status, case, conflict):
    def gate() -> tuple[str, str, int, int]:
        body = expect(world.call("admin", "POST", GATES, json={"release_version": "v0"}), 200)
        check = _pick(body["items"])
        return body["status"], check["status"], check["metadata"]["count"], check["metadata"]["conflict_count"]

    clean = gate()
    assert clean[0] != "fail" and clean[1:] == ("pass", 0, 0)
    run_id = add_run(world, status, case)
    assert gate() == ("fail", "fail", 1, conflict)
    write(world, delete(EvaluationReview).where(EvaluationReview.run_id == run_id))
    assert gate() == clean


# --- T23: the preview -------------------------------------------------------------------------------------------------


def test_t23_the_preview_writes_nothing_and_a_missing_digest_refuses(world, cli):
    run_id = add_run(world, "completed", "open")
    before, others = world.snapshot(), outside(world.client)
    code, body = cli("restore")
    assert (code, body["applied"], list(by_run(body)), len(body["preview"])) == (0, False, [run_id], 64)
    assert cli("restore")[1]["preview"] == body["preview"]
    assert_refused(cli("restore", "--apply"))
    assert_refused(cli("restore", "--apply", "--preview", ""))
    assert_refused(cli("restore", "--apply", "--preview", "0" * 64))
    with pytest.raises(SystemExit) as stopped:  # a digest without --apply is a mistake of the caller
        job.main(["restore", "--preview", body["preview"]], session_factory=world.session_factory)
    assert stopped.value.code == 2
    assert world.diff(before) == {} and outside(world.client) == others


def test_t23_a_missing_digest_refuses_also_when_there_is_nothing_to_do(cli):
    assert_refused(cli("restore", "--apply"))
    code, body = cli("restore")
    assert (code, body["runs"]) == (0, [])
    done = {"action": "restore", "applied": True, "restored": [], "skipped": [], "unknown": []}
    assert cli("restore", "--apply", "--preview", body["preview"]) == (0, done)


def _another_review(world: World, run_id: str) -> None:
    write(
        world, set_review(run_id, status="closed", label=ACCEPTED, decided_at=NOW),
        lambda session: session.add(_review(run_id, 7, *OPEN, world.a.tenant_id)),
    )


CHANGES = {
    "a_new_candidate": lambda world, run_id: add_run(world, "completed", "open"),
    "a_new_conflict": lambda world, run_id: add_run(world, "rejected", "open_after_confirmed"),
    "one_candidate_less": lambda world, run_id: write(world, set_review(run_id, status="closed", label=ACCEPTED, decided_at=NOW)),
    "another_run_status": lambda world, run_id: write(world, set_run(run_id, status="failed")),
    "another_review_status": lambda world, run_id: write(world, set_review(run_id, status="needs_info", label="needs_info")),
    "another_review": _another_review,
    "another_target": lambda world, run_id: write(world, set_review(run_id, status="closed", label=CONFIRMED, decided_at=NOW)),
    "now_running": lambda world, run_id: write(world, set_run(run_id, status="running")),
}


@pytest.mark.parametrize("change", CHANGES)
def test_t23_any_difference_from_the_preview_refuses_the_whole_batch(world, cli, change):
    add_run(world, "completed", "confirmed")
    run_id = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]
    CHANGES[change](world, run_id)
    before = world.snapshot()
    assert_refused(cli("restore", "--apply", "--preview", preview))
    assert world.diff(before) == {}
    assert cli("restore")[1]["preview"] != preview


def test_t23_a_new_decision_that_confirms_again_needs_a_new_preview(world, cli):
    run_id = add_run(world, "completed", "confirmed")
    preview = cli("restore")[1]["preview"]
    write(world, set_review(run_id, decided_at=NOW))
    assert_refused(cli("restore", "--apply", "--preview", preview))


# --- T23: the restoration ---------------------------------------------------------------------------------------------


def assert_every_field(world: World, run_id: str, target: str) -> None:
    run = world.row(AgentRun, run_id=run_id)
    summary = run.evaluation_summary
    assert (run.status, run.requires_human_review) == (target, target == "review_required")
    assert (summary["run_state"]["status"], summary["event_timeline"][-1]["status"], summary["kept"]) == (target, target, "yes")
    assert run.decision_reason not in ("", "ok")
    assert run.result["response"] == {"status": target, "decision_reason": run.decision_reason}
    assert run.result["evaluation_summary"] == summary


def test_t23_apply_restores_every_field_once(world, cli):
    guilty = add_run(world, "completed", "confirmed", dead=True)
    waiting = add_run(world, "failed", "open", dead=True, tenant=world.b)
    queued = add_run(world, "queued", "needs_info")
    decided = add_run(world, "review_required", "confirmed")
    left = [add_run(world, "completed", "accepted"), add_run(world, "rejected", "confirmed"), add_run(world, "denied", "open")]
    before, others = world.snapshot(), outside(world.client)
    code, body = cli("restore")
    assert code == 0 and set(by_run(body)) == {guilty, waiting, queued, decided}

    code, done = cli("restore", "--apply", "--preview", body["preview"])
    targets = {guilty: "rejected", waiting: "review_required", queued: "review_required", decided: "rejected"}
    assert (code, done["applied"], done["skipped"]) == (0, True, [])
    assert {row["run_id"]: (row["from_status"], row["to_status"]) for row in done["restored"]} == {
        run_id: (by_run(body)[run_id]["status"], target) for run_id, target in targets.items()
    }
    for run_id, target in targets.items():
        assert_every_field(world, run_id, target)
        (event,) = world.rows(GovernanceEvent, run_id=run_id)
        assert (event.event_type, event.decision, event.user_id) == ("run.review_state_restored", "allowed", "job:run_integrity")
        assert event.tenant_id == world.row(AgentRun, run_id=run_id).tenant_id
        entry = by_run(body)[run_id]
        assert event.details == {
            "action": "restore", "from_status": entry["status"], "to_status": target, "actor": "job:run_integrity",
            "review_ids": [review["review_id"] for review in entry["reviews"]], "preview_digest": body["preview"],
        }
    # A dead letter is closed with ``rejected`` only; whatever could still execute the run is closed always.
    statuses = {run_id: [row.status for row in world.rows(WorkerAttempt, run_id=run_id)] for run_id in targets}
    assert statuses == {
        guilty: ["superseded", "superseded", "requeued"], waiting: ["superseded", "superseded", "dlq"],
        queued: ["superseded"] * 2, decided: ["superseded"] * 2,
    }
    changed = world.diff(before)
    assert set(changed) == {"agent_runs", "worker_attempts", "governance_events", "audit_chain_entries"}
    assert changed["agent_runs"].kinds == "~" and {row["run_id"] for row in changed["agent_runs"].touched} == set(targets)
    assert not {row["run_id"] for row in changed["worker_attempts"].touched} & set(left)
    assert outside(world.client) == others  # nothing is dispatched and no lease moves

    async def verify() -> dict[str, Any]:
        async with world.session_factory() as session:
            return await audit_chain.verify(session, get_settings())

    assert asyncio.run(verify())["status"] == "ok"

    after = world.snapshot()
    assert_refused(cli("restore", "--apply", "--preview", body["preview"]))  # the same preview a second time
    code, empty = cli("restore")
    assert (code, empty["runs"]) == (0, [])
    assert cli("restore", "--apply", "--preview", empty["preview"])[0] == 0
    assert world.diff(after) == {}
    assert live_check(world, "admin")["status"] == "pass"


def test_t23_a_conflict_and_a_rejected_run_are_left_to_a_person(world, cli):
    restored = add_run(world, "completed", "open")
    conflict = add_run(world, "completed", "open_after_confirmed")
    rejected = add_run(world, "rejected", "open")
    before = world.snapshot("evaluation_reviews")
    code, body = cli("restore")
    assert code == 1
    code, done = cli("restore", "--apply", "--preview", body["preview"])
    assert (code, [row["run_id"] for row in done["restored"]]) == (1, [restored])
    assert {row["run_id"]: row["reason"] for row in done["skipped"]} == {conflict: "conflict", rejected: "already_rejected"}
    assert [world.row(AgentRun, run_id=run_id).status for run_id in (conflict, rejected)] == ["completed", "rejected"]
    assert world.rows(GovernanceEvent, run_id=conflict) == [] and world.diff(before) == {}

    # Once a person has decided the review, the run is no conflict any more.
    decision = {"label": CONFIRMED, "reviewer": "r", "reason": "again"}
    expect(world.call("admin", "POST", f"/v1/reviews/review_{conflict}_1/decision", json=decision), 200)
    assert set(by_run(cli("list")[1])) == {rejected}


def test_t23_only_a_stalled_execution_is_restored(world, cli):
    live, stalled = add_run(world, "running", "confirmed"), add_run(world, "running", "confirmed")
    write(world, set_claimed(live, 14.5), set_claimed(stalled, 15.1))
    code, body = cli("restore")
    assert (code, {run_id: entry["reason"] for run_id, entry in by_run(body).items()}) == (1, {live: "running", stalled: ""})
    code, done = cli("restore", "--apply", "--preview", body["preview"])
    assert (code, done["skipped"]) == (1, [{"run_id": live, "reason": "running"}])
    assert [row["run_id"] for row in done["restored"]] == [stalled]
    assert_every_field(world, stalled, "rejected")
    assert [world.row(WorkerAttempt, run_id=run_id).status for run_id in (live, stalled)] == ["running", "superseded"]
    assert world.row(AgentRun, run_id=live).status == "running"


def test_t23_exactly_15_minutes_is_not_stalled():
    class Row:
        def __init__(self, **values: Any) -> None:
            self.__dict__.update(values)

    run = Row(run_id="r", tenant_id="t", status="running", updated_at=NOW)
    review = Row(id=1, review_id="v", status="open", label="", decided_at=None)
    attempt = Row(id=1, status="running", created_at=NOW)
    edge = NOW + timedelta(minutes=15)
    reasons = [run_integrity._entry(run, [review], [attempt], at)["reason"] for at in (edge, edge + timedelta(microseconds=1))]
    assert reasons == ["running", ""]


# --- T23: something changes after the digest was checked --------------------------------------------------------------


async def _decided(world: World, run_id: str) -> None:
    await write_async(world, set_review(run_id, status="closed", label=ACCEPTED, decided_at=NOW))


async def _replaced(world: World, run_id: str) -> None:
    """The run keeps its status and its target; only the review behind them is another one."""
    await _decided(world, run_id)
    await write_async(world, lambda session: session.add(_review(run_id, 7, *OPEN, world.a.tenant_id)))


async def _denied(world: World, run_id: str) -> None:
    await write_async(world, set_run(run_id, status="denied"))


async def _claimed(world: World, run_id: str) -> None:
    attempt = WorkerAttempt(run_id=run_id, attempt_number=9, status="running")
    await write_async(world, set_run(run_id, status="running"), lambda session: session.add(attempt))


async def _confirmed_too(world: World, run_id: str) -> None:
    row = _review(run_id, 7, "closed", CONFIRMED, 1, world.a.tenant_id)
    await write_async(world, lambda session: session.add(row))


async def _purged(world: World, run_id: str) -> None:
    await write_async(world, delete(AgentRun).where(AgentRun.run_id == run_id))


@pytest.mark.parametrize(
    "change, reason, status",
    [
        (_decided, "changed_since_preview", "completed"),
        (_replaced, "changed_since_preview", "completed"),
        (_denied, "denied", "denied"),
        (_claimed, "running", "running"),
        (_confirmed_too, "conflict", "completed"),
        (_purged, "run_not_found", None),
    ],
)
def test_t23_a_run_that_changes_during_the_restoration_is_skipped(world, cli, monkeypatch, change, reason, status):
    first, changing, last = (add_run(world, "completed", "open") for _ in range(3))
    preview = cli("restore")[1]["preview"]
    lock_run, seen = run_integrity.lock_run, []

    async def lock_later(session, run_id: str):
        if run_id == changing:
            await change(world, run_id)
            seen.append(run_id)
        return await lock_run(session, run_id)

    monkeypatch.setattr(run_integrity, "lock_run", lock_later)
    code, done = cli("restore", "--apply", "--preview", preview)
    assert (seen, code) == ([changing], 1)
    assert done["skipped"] == [{"run_id": changing, "reason": reason}]
    assert [row["run_id"] for row in done["restored"]] == [first, last]
    assert world.rows(GovernanceEvent, run_id=changing) == []
    rows = world.rows(AgentRun, run_id=changing)
    assert [(row.status, row.decision_reason) for row in rows] == ([(status, "ok")] if status else [])


def test_t23_an_error_on_one_run_does_not_hide_the_others(world, cli, monkeypatch):
    first, failing, last = (add_run(world, "completed", "open") for _ in range(3))
    preview = cli("restore")[1]["preview"]
    close = run_integrity.close_open_attempts

    async def fail_once(session, run_id: str, **options: Any) -> None:
        if run_id == failing:
            raise RuntimeError("private detail")
        await close(session, run_id, **options)

    monkeypatch.setattr(run_integrity, "close_open_attempts", fail_once)
    code, done = cli("restore", "--apply", "--preview", preview)
    assert (code, done["skipped"]) == (1, [{"run_id": failing, "reason": "error", "error": "RuntimeError"}])
    assert [row["run_id"] for row in done["restored"]] == [first, last]
    assert world.row(AgentRun, run_id=failing).status == "completed"


def test_t23_a_job_that_cannot_run_ends_with_2(cli, monkeypatch):
    async def broken(session) -> None:
        raise RuntimeError("private detail")

    monkeypatch.setattr(run_integrity, "candidates", broken)
    error = {"code": "run_integrity_job_failed", "message": "RuntimeError"}
    assert cli("list") == (2, {"action": "list", "error": error})
    assert cli("restore", "--apply", "--preview", "0" * 64) == (2, {"action": "restore", "error": error})


# --- T23: the report survives errors around the runs ------------------------------------------------------------------


def test_t23_a_digest_is_compared_without_spaces_and_case(world, cli):
    run_id = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]
    code, done = cli("restore", "--apply", "--preview", f"  {preview.upper()}\n")
    assert (code, [row["run_id"] for row in done["restored"]]) == (0, [run_id])
    (event,) = world.rows(GovernanceEvent, run_id=run_id)
    assert event.details["preview_digest"] == preview


def closing_badly(factory, *, after: int):
    """A session factory whose sessions raise while closing, from the one after the first ``after``."""
    opened = []

    @asynccontextmanager
    async def session_scope():
        opened.append(1)
        number = len(opened)
        async with factory() as session:
            yield session
        if number > after:
            raise ConnectionError("private detail")

    return session_scope


def test_t23_an_error_while_closing_does_not_change_what_is_reported(world, monkeypatch):
    first, changing, last = (add_run(world, "completed", "open") for _ in range(3))
    lock_run = run_integrity.lock_run

    async def lock_later(session, run_id: str):
        if run_id == changing:
            await _denied(world, run_id)
        return await lock_run(session, run_id)

    monkeypatch.setattr(run_integrity, "lock_run", lock_later)

    async def scenario() -> dict[str, Any]:
        async with world.session_factory() as session:
            preview = run_integrity.preview_digest(await run_integrity.candidates(session))
        return await run_integrity.restore(closing_badly(world.session_factory, after=1), preview)

    done = asyncio.run(scenario())
    assert [row["run_id"] for row in done["restored"]] == [first, last]
    assert (done["skipped"], done["unknown"]) == ([{"run_id": changing, "reason": "denied"}], [])
    assert [world.row(AgentRun, run_id=run_id).status for run_id in (first, last)] == ["review_required"] * 2


def _own_engine(world: World, monkeypatch, close: Any) -> None:
    """Let the job open and close "its" engine: the database of the test and ``close``."""
    monkeypatch.setattr(postgres, "init_engine", lambda settings: None)
    monkeypatch.setattr(postgres, "SessionLocal", world.session_factory)
    monkeypatch.setattr(postgres, "close_engine", close)


def test_t23_the_report_is_printed_when_the_engine_does_not_close(world, cli, monkeypatch, capsys):
    run_id = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]

    async def close() -> None:
        raise ConnectionError("private detail")

    _own_engine(world, monkeypatch, close)
    code = job.main(["restore", "--apply", "--preview", preview])
    done = json.loads(capsys.readouterr().out)
    assert (code, done["applied"], done["skipped"], done["unknown"]) == (0, True, [], [])
    assert [row["run_id"] for row in done["restored"]] == [run_id]
    assert job.main(["list"]) == 0 and json.loads(capsys.readouterr().out)["runs"] == []


@pytest.mark.parametrize("close_fails", [False, True])
def test_t23_an_interruption_still_reports_the_runs_handled_before(world, cli, monkeypatch, capsys, close_fails):
    first, second, third = (add_run(world, "completed", "open") for _ in range(3))
    preview = cli("restore")[1]["preview"]
    lock_run = run_integrity.lock_run

    async def interrupted(session, run_id: str):
        if run_id == second:
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(5)
        return await lock_run(session, run_id)

    async def close() -> None:
        if close_fails:
            raise ConnectionError("private detail")

    monkeypatch.setattr(run_integrity, "lock_run", interrupted)
    _own_engine(world, monkeypatch, close)
    code = job.main(["restore", "--apply", "--preview", preview])
    done = json.loads(capsys.readouterr().out)
    assert (code, done["interrupted"], done["applied"], done["unknown"]) == (1, True, True, [])
    assert [row["run_id"] for row in done["restored"]] == [first]
    assert done["skipped"] == [{"run_id": second, "reason": "error", "error": "CancelledError"}]
    assert [world.row(AgentRun, run_id=run_id).status for run_id in (first, second, third)] == ["review_required", "completed", "completed"]


def test_t23_an_interruption_during_a_commit_is_checked_and_a_second_one_leaves_it_unknown(world, cli, monkeypatch):
    first = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]

    async def interrupted(*args: Any) -> bool:
        raise KeyboardInterrupt  # the second one ends the loop at once

    @asynccontextmanager
    async def session_scope():
        async with world.session_factory() as session:
            commit = session.commit

            async def cancelled() -> None:
                await commit()
                raise asyncio.CancelledError

            session.commit = cancelled
            yield session

    report = run_integrity.RestoreReport()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_integrity.restore(session_scope, preview, report))
    assert report.interrupted and [row["run_id"] for row in report.as_dict()["restored"]] == [first]

    second = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]
    monkeypatch.setattr(run_integrity, "_event_saved", interrupted)
    report = run_integrity.RestoreReport()
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(run_integrity.restore(session_scope, preview, report))
    assert report.as_dict() == {"restored": [], "skipped": [], "unknown": [{"run_id": second, "error": "CancelledError"}]}


@pytest.mark.parametrize(
    "fault, saved, listed",
    [("none", True, "restored"), ("close", True, "restored"), ("commit", True, "restored"), ("commit", False, "skipped")],
)
def test_t23_a_run_is_in_the_report_at_every_moment(world, cli, fault, saved, listed):
    """It leaves ``unknown`` only after it is listed elsewhere, so an interruption in between does not hide it."""
    run_id = add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]
    report, seen = run_integrity.RestoreReport(), []

    class Watched(list):
        def append(self, item: dict[str, str]) -> None:
            seen.append((item["run_id"], [row["run_id"] for row in report.unknown]))
            super().append(item)

    report.restored, report.skipped = Watched(), Watched()

    @asynccontextmanager
    async def session_scope():
        async with world.session_factory() as session:
            commit = session.commit

            async def answer_lost() -> None:
                await (commit() if saved else session.rollback())
                raise ConnectionError("private detail")

            if fault == "commit":
                session.commit = answer_lost
            yield session
        if fault == "close":
            raise ConnectionError("private detail")

    async def scenario() -> None:
        if fault != "close":
            await run_integrity.restore(session_scope, preview, report)
            return
        async with world.session_factory() as session:
            (entry,) = await run_integrity.candidates(session)
        await run_integrity._restore_run(session_scope, entry, preview, report)

    asyncio.run(scenario())
    assert seen == [(run_id, [run_id])]
    assert [row["run_id"] for row in report.as_dict()[listed]] == [run_id] and report.unknown == []


def test_t23_an_interruption_before_the_first_run_has_nothing_to_report(world, monkeypatch, capsys):
    async def interrupted(session) -> None:
        signal.raise_signal(signal.SIGINT)
        await asyncio.sleep(5)

    monkeypatch.setattr(run_integrity, "candidates", interrupted)
    with pytest.raises(KeyboardInterrupt):
        job.main(["restore", "--apply", "--preview", "0" * 64], session_factory=world.session_factory)
    assert capsys.readouterr().out == ""


def test_t23_an_unknown_result_ends_with_1_and_asks_for_a_new_preview(world, cli, monkeypatch):
    add_run(world, "completed", "open")
    preview = cli("restore")[1]["preview"]

    async def restore(factory, digest: str, report: Any) -> dict[str, Any]:
        return {"restored": [], "skipped": [], "unknown": [{"run_id": "run_x", "error": "ConnectionError"}]}

    monkeypatch.setattr(run_integrity, "restore", restore)
    code, done = cli("restore", "--apply", "--preview", preview)
    assert (code, done["unknown"]) == (1, [{"run_id": "run_x", "error": "ConnectionError"}])
    assert "new preview" in done["message"]
