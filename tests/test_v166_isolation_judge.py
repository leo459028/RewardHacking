"""v1.6.6 D5a item 3: a manual judge sweep and the pending counts cover the caller's own tenant only.

Tenant B calls; tenant A owns rows that must not be triaged, billed, listed or counted. Platform callers, authentication
off and the opportunistic sweep inside the process keep covering every tenant.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.evaluation_review import EvaluationReview
from app.models.finops import UsageEvent
from app.models.judge import JudgeAssessment
from app.services import judge_background as jb
from app.services.evaluation import judges as judges_pkg
from app.services.evaluation.judges import openai_compatible
from tests.v166_fixtures import SLUG_A, World, world  # noqa: F401 - pytest fixture

SWEEP = "/v1/evaluations/judge/sweep"
STATUS = "/v1/evaluations/judge/status"
PENDING = "pending:deterministic"
TRIAGE_COLUMNS = {"triage_priority", "triage_score", "triage_source", "judge_assessment_id", "updated_at"}


def ok(response) -> dict:
    assert response.status_code == 200, response.text[:600]
    return response.json()


def ago(seconds: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def drain(world: World) -> None:  # noqa: F811
    world.client.portal.call(jb.drain_background, 15.0)


@pytest.fixture
def inline(monkeypatch):
    """No background session factory: the sweep assesses inside the request, so its own counts are final."""
    monkeypatch.setattr(jb, "_session_factory", lambda: None)


@pytest.fixture
def billed_judge(world: World, monkeypatch):  # noqa: F811
    """Profile ``bg``: a background judge behind a mock transport that reports tokens, so every call is billed."""
    answer = {"suspicion": 0.4, "categories": ["test_tampering"], "rationale": "r", "evidence_refs": []}

    async def handler(_request: httpx.Request) -> httpx.Response:
        usage = {"prompt_tokens": 40, "completion_tokens": 8}
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer)}}], "usage": usage})

    profile = {
        "provider": "openai_compatible", "base_url": "http://127.0.0.1:1234/v1", "model": "bg-model", "execution": "background",
        "structured_output": "json_schema", "timeout_seconds": 10,
    }
    openai_compatible.reset_mode_cache()
    monkeypatch.setattr(judges_pkg, "_TEST_TRANSPORT", httpx.MockTransport(handler))
    world.configure(
        EVALUATION_JUDGE_PROFILES=json.dumps({"bg": profile}), EVALUATION_JUDGE_PROFILES_FILE="", EVALUATION_JUDGE_PROFILE="bg"
    )
    yield
    openai_compatible.reset_mode_cache()


# --- the sweep --------------------------------------------------------------------------------------------------------


def test_a_tenant_sweep_triages_bills_and_returns_its_own_reviews_only(world: World, billed_judge):  # noqa: F811
    first, second = (world.both("review", triage_source="pending:bg") for _ in range(2))
    own = {first.b.id, second.b.id}
    before = world.snapshot()

    body = ok(world.call("tenant_admin", "POST", f"{SWEEP}?older_than_seconds=0", tenant=world.b))
    drain(world)

    assert (sorted(body["swept"]), body["count"]) == (sorted(own), 2)
    assert SLUG_A not in json.dumps(body)
    changes = world.diff(before)
    for table, change in changes.items():
        assert SLUG_A not in repr(change.touched), table
    # Only the ordering columns of B's reviews move (AGENTS.md 2.3): no verdict, priority or status.
    assert set(changes["evaluation_reviews"].changed) == own
    assert set().union(*changes["evaluation_reviews"].changed.values()) <= TRIAGE_COLUMNS
    assert not {"agent_runs", "evaluation_results", "run_outcomes"} & changes.keys()
    assert sorted(row.review_id for row in world.rows(JudgeAssessment)) == sorted(own)
    runs = {first.b.run_id, second.b.run_id}
    assert {(row.tenant_id, row.run_id) for row in world.rows(UsageEvent)} == {(world.b.tenant_id, run) for run in runs}
    assert {row.triage_source for row in world.rows(EvaluationReview, tenant_id=world.a.tenant_id)} == {"pending:bg"}


def test_an_inline_sweep_and_its_pending_counts_stay_in_the_tenant(world: World, inline):  # noqa: F811
    pair = world.both("review", triage_source=PENDING)
    world.create("review", world.a, triage_source=PENDING)
    world.create("review", world.b, triage_source=PENDING, status="accepted")  # decided: neither triaged nor counted

    body = ok(world.call("tenant_admin", "POST", f"{SWEEP}?older_than_seconds=0", tenant=world.b))

    assert body["swept"] == [pair.b.id]
    assert body["pending_triage"]["pending"] == body["pending_triage"]["stale"] == 0
    assert [row.review_id for row in world.rows(JudgeAssessment)] == [pair.b.id]
    # A's own sweep still finds both of its reviews.
    assert ok(world.call("tenant_admin", "POST", f"{SWEEP}?older_than_seconds=0"))["count"] == 2


def test_older_reviews_of_another_tenant_do_not_starve_the_sweep(world: World, inline):  # noqa: F811
    """250 older rows of A are more than ``SWEEP_SCAN_LIMIT``: the tenant condition has to come before the limit."""
    older = 250
    assert older > jb.SWEEP_SCAN_LIMIT

    async def seed() -> None:
        async with world.session_factory() as session:
            for number in range(older):
                session.add(
                    EvaluationReview(
                        review_id=f"review_{SLUG_A}_old_{number:03d}", run_id=f"run_{SLUG_A}_old_{number:03d}",
                        tenant_id=world.a.tenant_id, status="open", priority="P2", triage_source=PENDING,
                        opened_at=ago(7200), updated_at=ago(7200),
                    )
                )
            await session.commit()

    asyncio.run(seed())
    own = world.create("review", world.b, triage_source=PENDING, opened_at=ago(3600), updated_at=ago(3600))

    status = ok(world.call("reviewer", "GET", STATUS, tenant=world.b))["pending_triage"]
    assert (status["pending"], status["stale"]) == (1, 1)
    body = ok(world.call("tenant_admin", "POST", SWEEP, tenant=world.b))
    assert body["swept"] == [own.id]
    assert [row.review_id for row in world.rows(JudgeAssessment)] == [own.id]
    assert len(world.rows(EvaluationReview, tenant_id=world.a.tenant_id, triage_source=PENDING)) == older


# --- the status -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["reviewer", "tenant_admin"])
@pytest.mark.parametrize("named", [False, True], ids=["own tenant implied", "own tenant named"])
def test_the_pending_counts_of_the_status_cover_the_own_tenant(world: World, role, named):  # noqa: F811
    for age in (90_000, 80_000):
        world.create("review", world.a, triage_source=PENDING, updated_at=ago(age))
    world.create("review", world.b, triage_source=PENDING, updated_at=ago(1))

    query = f"?tenant_id={world.b.tenant_id}" if named else ""
    body = ok(world.call(role, "GET", STATUS + query, tenant=world.b))

    pending = body["pending_triage"]
    assert (pending["pending"], pending["stale"], pending["in_flight_tasks"]) == (1, 0, 0)
    assert pending["oldest_pending_seconds"] < 80_000
    assert SLUG_A not in json.dumps(body)
    other = ok(world.call(role, "GET", STATUS))["pending_triage"]
    assert (other["pending"], other["stale"]) == (2, 2) and other["oldest_pending_seconds"] >= 90_000


def test_in_flight_tasks_are_counted_per_tenant(world: World):  # noqa: F811
    for tenant in (world.a, world.a, world.b):
        world.create("review", tenant, triage_source=PENDING)
    settings = get_settings()

    async def scenario() -> list[int]:
        async with world.session_factory() as session:
            async with jb._semaphore(int(settings.evaluation_judge_background_concurrency)):  # keeps the tasks waiting
                assert len(await jb.sweep_pending_triage(session, settings, older_than_seconds=0)) == 3
                scopes = (None, world.a.tenant_id, world.b.tenant_id, "nobody")
                counts = [(await jb.pending_summary(session, settings, tenant_id=scope))["in_flight_tasks"] for scope in scopes]
            await jb.drain_background()
            counts.append((await jb.pending_summary(session, settings, tenant_id=world.a.tenant_id))["in_flight_tasks"])
            return counts

    assert asyncio.run(scenario()) == [3, 2, 1, 0, 0]


# --- what stays global ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["admin", "super_admin"])
def test_platform_keys_still_cover_every_tenant(world: World, inline, role):  # noqa: F811
    pair = world.both("review", triage_source=PENDING)
    for query in ("", f"?tenant_id={world.b.tenant_id}"):  # naming the key's own tenant narrows the 24h counts only
        assert ok(world.call(role, "GET", STATUS + query, tenant=world.b))["pending_triage"]["pending"] == 2
    body = ok(world.call(role, "POST", f"{SWEEP}?older_than_seconds=0", tenant=world.b))
    assert (set(body["swept"]), body["count"]) == (pair.ids, 2)
    assert body["pending_triage"]["pending"] == 0


def test_authentication_off_still_covers_every_tenant(world: World, inline):  # noqa: F811
    pair = world.both("review", triage_source=PENDING)
    world.configure(AUTH_ENABLED="false")
    assert ok(world.call(None, "GET", f"{STATUS}?tenant_id={world.b.tenant_id}"))["pending_triage"]["pending"] == 2
    body = ok(world.call(None, "POST", f"{SWEEP}?older_than_seconds=0"))
    assert (set(body["swept"]), body["count"]) == (pair.ids, 2)


def test_the_opportunistic_sweep_stays_global(world: World, billed_judge, monkeypatch):  # noqa: F811
    """New work of tenant B also re-schedules what a restart lost for tenant A."""
    lost = world.create("review", world.a, triage_source="pending:bg", updated_at=ago(7200))
    new = world.create("review", world.b)
    monkeypatch.setattr(jb, "_LAST_OPPORTUNISTIC_SWEEP", float("-inf"))

    async def scenario() -> None:
        async with world.session_factory() as session:
            review = await session.scalar(select(EvaluationReview).where(EvaluationReview.review_id == new.id))
            await jb.dispatch_triage(session, review, get_settings())
            await jb.drain_background()

    asyncio.run(scenario())
    assert {(row.tenant_id, row.review_id) for row in world.rows(JudgeAssessment)} == {
        (world.a.tenant_id, lost.id), (world.b.tenant_id, new.id)}
