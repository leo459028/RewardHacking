"""v1.6.6 D5a items 5, 12 and 13: the tenant of an execution plan, the scope of the dashboard summary, who reads the metrics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models.agent_run import AgentRun
from app.models.control_plane import ExecutionPlan
from app.services.auth import API_KEY_ROLES
from tests.v166_fixtures import World, world  # noqa: F401 - pytest fixture

PLATFORM = ("admin", "super_admin")
METRICS_READERS = (*PLATFORM, "auditor")
OTHER_ROLES = tuple(role for role in API_KEY_ROLES if role not in PLATFORM)
TENANT_READERS = tuple(role for role in OTHER_ROLES if role != "end_user")
STATUSES = ("completed", "escalated", "denied", "queued", "running", "awaiting_approval", "failed")


def expect(response, status: int, code: str | None = None):
    """Assert the exact status and error code; return the body."""
    assert response.status_code == status, response.text[:600]
    body = response.json()
    assert (body["error"]["code"] if status >= 400 else None) == code, response.text[:600]
    return body


def plan_path(run_id: str) -> str:
    return f"/v1/runs/{run_id}/execution-plan"


# --- item 5: GET /v1/runs/{run_id}/execution-plan ---------------------------------------------------------------------


def test_the_reader_roles_are_every_other_key_role():
    assert set(TENANT_READERS) == {"viewer", "operator", "reviewer", "tenant_admin", "finops_admin", "auditor"}


@pytest.mark.parametrize("run_row", [True, False], ids=["with run row", "without run row"])
@pytest.mark.parametrize("role", TENANT_READERS)
def test_execution_plan_is_read_by_its_own_tenant_only(world: World, role, run_row):  # noqa: F811
    if run_row:
        plans = world.both("execution_plan")
        own, other = plans.a, plans.b
    else:
        own = world.create("execution_plan", world.a, run_id=world.new_id("run_", world.a))
        other = world.create("execution_plan", world.b, run_id=world.new_id("run_", world.b))
    assert {row.run_id for row in world.rows(AgentRun)} == ({own.run_id, other.run_id} if run_row else set())
    assert {row.plan_id for row in world.rows(ExecutionPlan)} == {own.id, other.id}

    body = expect(world.call(role, "GET", plan_path(own.run_id)), 200)
    assert (body["plan_id"], body["run_id"], body["tenant_id"]) == (own.id, own.run_id, world.a.tenant_id)
    refused = world.call(role, "GET", plan_path(other.run_id))
    expect(refused, 403, "tenant_mismatch")
    assert world.b.slug not in refused.text
    # The same key role of the other tenant gets the mirrored answers.
    assert expect(world.call(role, "GET", plan_path(other.run_id), tenant=world.b), 200)["plan_id"] == other.id
    expect(world.call(role, "GET", plan_path(own.run_id), tenant=world.b), 403, "tenant_mismatch")


@pytest.mark.parametrize("role", TENANT_READERS)
def test_execution_plan_of_a_missing_or_purged_run_keeps_its_answers(world: World, role):  # noqa: F811
    planless, purged = world.both("run"), world.both("tombstone")
    assert expect(world.call(role, "GET", plan_path("missing")), 404, "http_error")["error"]["message"] == "Execution plan not found."
    for run in (planless.a, planless.b):
        expect(world.call(role, "GET", plan_path(run.run_id)), 404, "http_error")
    expect(world.call(role, "GET", plan_path(purged.a.run_id)), 410, "run_purged")
    expect(world.call(role, "GET", plan_path(purged.b.run_id)), 403, "tenant_mismatch")


def test_execution_plan_for_platform_callers_and_without_authentication(world: World):  # noqa: F811
    plans = world.both("execution_plan")
    gone = world.create("execution_plan", world.b, run_id=world.new_id("run_", world.b))
    for role in PLATFORM:
        for plan in (plans.a, plans.b, gone):
            assert expect(world.call(role, "GET", plan_path(plan.run_id)), 200)["plan_id"] == plan.id
    expect(world.call("end_user", "GET", plan_path(plans.a.run_id)), 403, "insufficient_role")
    world.configure(AUTH_ENABLED="false")
    for plan in (plans.a, plans.b, gone):
        assert expect(world.call(None, "GET", plan_path(plan.run_id)), 200)["plan_id"] == plan.id


@pytest.mark.parametrize(
    ("entity", "path"), (("dlq_attempt", "worker-attempts"), ("tool_execution", "tool-executions"), ("incident", "incidents")))
def test_rows_without_a_run_belong_to_no_tenant(world: World, entity, path):  # noqa: F811
    """These tables name the run only, so without the run nobody but the platform reads the rows."""
    run_id = world.new_id("run_", world.a)
    world.create(entity, world.a, run_id=run_id)
    assert not world.rows(AgentRun)
    url = f"/v1/runs/{run_id}/{path}"
    for tenant in (world.a, world.b):
        for role in TENANT_READERS:
            assert expect(world.call(role, "GET", url, tenant=tenant), 200) == []
    for role in PLATFORM:
        assert [row["run_id"] for row in expect(world.call(role, "GET", url), 200)] == [run_id]
    world.configure(AUTH_ENABLED="false")
    assert len(expect(world.call(None, "GET", url), 200)) == 1


# --- item 12: GET /v1/dashboard/summary -------------------------------------------------------------------------------


def _summary(world: World, role: str | None, tenant=None) -> tuple[dict[str, int], float, list[str]]:  # noqa: F811
    body = expect(world.call(role, "GET", "/v1/dashboard/summary", tenant=tenant), 200)
    counts = {name: body[name] for name in ("total_runs", *STATUSES)}
    return counts, body["average_risk_score"], [item["run_id"] for item in body["recent_incidents"]]


@pytest.fixture
def activity(world: World) -> dict[str, list[str]]:  # noqa: F811
    """A: one run per status and two older incidents. B: two runs per status and six newer incidents.

    Returns the run IDs of each tenant's incidents, newest first."""
    now = datetime.now(timezone.utc)
    runs = {}
    for tenant, copies, risk in ((world.a, 1, 0.2), (world.b, 2, 0.8)):
        runs[tenant.slug] = [
            world.create("run", tenant, status=status, risk_score=risk).id for status in STATUSES for _ in range(copies)
        ]
    incidents = {}
    for tenant, count, age in ((world.a, 2, timedelta(hours=5)), (world.b, 6, timedelta(hours=1))):
        incidents[tenant.slug] = runs[tenant.slug][:count]
        for place, run_id in enumerate(incidents[tenant.slug]):
            world.create("incident", tenant, run_id=run_id, created_at=now - age - timedelta(minutes=place))
    return incidents


@pytest.mark.parametrize("role", TENANT_READERS)
def test_summary_counts_the_own_tenant_only(world: World, activity, role):  # noqa: F811
    expected_a = ({"total_runs": 7, **dict.fromkeys(STATUSES, 1)}, 0.2, activity[world.a.slug])
    expected_b = ({"total_runs": 14, **dict.fromkeys(STATUSES, 2)}, 0.8, activity[world.b.slug][:5])
    assert _summary(world, role) == expected_a  # its incidents are older than the five newest of the installation
    assert _summary(world, role, world.b) == expected_b
    response = world.call(role, "GET", "/v1/dashboard/summary")
    assert world.b.slug not in response.text


@pytest.mark.parametrize("role", TENANT_READERS)
def test_summary_of_a_tenant_without_runs_is_empty(world: World, role):  # noqa: F811
    world.create("incident", world.b)
    assert _summary(world, role) == ({"total_runs": 0, **dict.fromkeys(STATUSES, 0)}, 0.0, [])


def test_summary_for_platform_callers_and_without_authentication(world: World, activity):  # noqa: F811
    everything = ({"total_runs": 21, **dict.fromkeys(STATUSES, 3)}, 0.6, activity[world.b.slug][:5])
    for role in PLATFORM:
        assert _summary(world, role) == everything
    expect(world.call("end_user", "GET", "/v1/dashboard/summary"), 403, "insufficient_role")
    world.configure(AUTH_ENABLED="false")
    assert _summary(world, None) == everything


# --- item 13: GET /v1/metrics -----------------------------------------------------------------------------------------

FORMATS = {"text/plain": "text/plain; version=0.0.4", "application/openmetrics-text; version=1.0.0": "application/openmetrics-text"}


@pytest.mark.parametrize("accept", FORMATS)
@pytest.mark.parametrize("role", API_KEY_ROLES)
def test_metrics_are_for_platform_roles_and_the_auditor(world: World, role, accept):  # noqa: F811
    response = world.client.get("/v1/metrics", headers={"X-API-Key": world.a.keys[role], "Accept": accept})
    if role in METRICS_READERS:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith(FORMATS[accept]) and "# TYPE" in response.text
    else:
        expect(response, 403, "insufficient_role")
        assert "# TYPE" not in response.text


def test_metrics_need_a_key_unless_authentication_is_off(world: World):  # noqa: F811
    expect(world.call(None, "GET", "/v1/metrics"), 401, "auth_required")
    world.configure(AUTH_ENABLED="false")
    assert "# TYPE" in world.call(None, "GET", "/v1/metrics").text
