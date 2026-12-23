"""v1.6.6 D5a items 8, 10 and 11, and the cost adjustment repeat lookup: FinOps acts on the caller's own tenant only.

What platform callers get is locked in ``tests/test_v166_behavior_lock.py``; the tests here are about the other roles.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from app.api.routers import finops as finops_router
from app.models.control_plane import ExecutionPlan
from app.models.finops import BudgetViolation, CostEvent
from app.models.governance_event import GovernanceEvent
from app.schemas.finops import CostAdjustmentCreateRequest, PricingImportRequest
from app.services.access import permissions, users
from app.services.finops import create_cost_adjustment, release_run_budget_lease
from app.services.finops.core import _decimal_json, _money
from tests.v166_fixtures import SLUG_A, SLUG_B, Tenant, World, world  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]

RELEASERS = ("operator", "finops_admin")
READERS = ("viewer", "operator", "reviewer", "tenant_admin", "finops_admin", "auditor")
PURGED = "run_purged_v166"  # no agent_runs row: only ledger rows are left
DEFAULT_FILE = "app/seeds/model_pricing_seed.yaml"


def expect(response, status: int, code: str | None = None):
    assert response.status_code == status, response.text
    body = response.json()
    if code is not None:
        assert body["error"]["code"] == code, body
    return body


# --- item 10: lease release -------------------------------------------------------------------------------------------


def lease_key(tenant: Tenant, run_id: str) -> str:
    return f"tenant:{tenant.tenant_id}:lease:{run_id}"


def hold_lease(world: World, tenant: Tenant, run_id: str) -> None:  # noqa: F811
    world.client.state_store.token_leases[lease_key(tenant, run_id)] = {
        "lease_id": f"lease_{run_id}", "run_id": run_id, "tenant_id": tenant.tenant_id, "status": "active",
        "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
    }


@pytest.fixture
def released_keys(world: World, monkeypatch) -> list[tuple[str, str]]:  # noqa: F811
    """Every ``(tenant, run)`` whose lease the state store was asked to release."""
    store, calls = world.client.state_store, []
    original = store.release_token_lease

    async def spy(tenant_id, run_id, **kwargs):
        calls.append((tenant_id, run_id))
        return await original(tenant_id, run_id, **kwargs)

    monkeypatch.setattr(store, "release_token_lease", spy)
    return calls


def plan_with_lease(world: World, tenant: Tenant, run_id: str) -> str:  # noqa: F811
    route = {"model": "m", "token_lease": {"lease_id": f"lease_{run_id}", "status": "active"}}
    return world.create("execution_plan", tenant, run_id=run_id, model_route=route).id


def release(world: World, role: str, tenant: Tenant, run_id: str, **body):  # noqa: F811
    return world.call(role, "POST", f"/v1/cost/leases/{run_id}/release", tenant=tenant, json=body or None)


@pytest.mark.parametrize("role", RELEASERS)
def test_a_purged_run_of_another_tenant_cannot_be_released(world: World, released_keys, role):  # noqa: F811
    """The key case: the run row is gone and only tenant A's ledger rows are left."""
    cost = world.create("cost_event", world.a, run_id=PURGED)
    plan_id = plan_with_lease(world, world.a, PURGED)
    hold_lease(world, world.a, PURGED)
    leases, before = dict(world.client.state_store.token_leases), world.snapshot()

    refused = release(world, role, world.b, PURGED, reason="not mine", released_by="key:forged")
    unknown = release(world, role, world.b, "run_never_seen", reason="not mine")

    assert expect(refused, 404, "http_error")["error"] == expect(unknown, 404, "http_error")["error"]
    assert SLUG_A not in refused.text
    assert world.diff(before) == {}
    assert world.client.state_store.token_leases == leases
    assert released_keys == []

    body = expect(release(world, role, world.a, PURGED, reason="own cleanup"), 200)
    assert (body["tenant_id"], body["run_id"], body["status"]) == (world.a.tenant_id, PURGED, "released")
    stored = world.row(CostEvent, cost_id=cost.id).metadata_payload
    assert (stored["lease_status"], stored["lease_released_reason"]) == ("released", "own cleanup")
    assert world.row(ExecutionPlan, plan_id=plan_id).model_route["token_lease"]["status"] == "released"
    assert world.client.state_store.token_leases == {}
    assert released_keys == [(world.a.tenant_id, PURGED)]
    event = world.row(GovernanceEvent, event_type="finops_token_lease_released")
    assert (event.tenant_id, event.run_id, event.reason) == (world.a.tenant_id, PURGED, "own cleanup")


@pytest.mark.parametrize("plan_owner", (SLUG_A, SLUG_B))
def test_a_shared_run_id_releases_only_the_own_lease(world: World, released_keys, plan_owner):  # noqa: F811
    """Both tenants use the same external run ID. ``execution_plans.run_id`` is unique, so one of them owns the plan."""
    earlier = datetime.now(timezone.utc) - timedelta(hours=1)
    cost_a = world.create("cost_event", world.a, run_id=PURGED, created_at=earlier, user_id=f"user-{SLUG_A}")
    cost_b = world.create("cost_event", world.b, run_id=PURGED, user_id=f"user-{SLUG_B}")
    plan_with_lease(world, world.a if plan_owner == SLUG_A else world.b, PURGED)
    for tenant in (world.a, world.b):
        hold_lease(world, tenant, PURGED)
    before = world.snapshot()

    response = release(world, "operator", world.b, PURGED)

    body = expect(response, 200)
    assert (body["tenant_id"], body["user_id"]) == (world.b.tenant_id, f"user-{SLUG_B}")
    assert Decimal(body["estimated_base_cost"]) == Decimal("0.5") and body["estimated_tokens"] == 10
    assert SLUG_A not in response.text
    changes = world.diff(before)
    assert changes["cost_events"].changed == {cost_b.id: {"metadata_payload"}}
    assert ("execution_plans" in changes) == (plan_owner == SLUG_B)
    assert [row["tenant_id"] for row in changes["governance_events"].added.values()] == [world.b.tenant_id]
    assert world.row(CostEvent, cost_id=cost_a.id).metadata_payload["lease_status"] == "active"
    assert set(world.client.state_store.token_leases) == {lease_key(world.a, PURGED)}
    assert released_keys == [(world.b.tenant_id, PURGED)]


def test_a_tenant_without_a_stored_lease_leaves_the_lease_of_the_other_tenant(world: World, released_keys):  # noqa: F811
    world.both("cost_event", run_id=PURGED)
    hold_lease(world, world.a, PURGED)
    expect(release(world, "operator", world.b, PURGED), 200)
    assert released_keys == [(world.b.tenant_id, PURGED)]
    assert set(world.client.state_store.token_leases) == {lease_key(world.a, PURGED)}


def test_releasing_an_own_run_leaves_foreign_ledger_rows_alone(world: World):  # noqa: F811
    """Ledger rows carry a run ID the client chose, so another tenant can have rows under this tenant's run."""
    own = world.create("cost_event", world.a)
    foreign = world.create("cost_event", world.b, run_id=own.run_id)
    before = world.snapshot("cost_events")
    body = expect(release(world, "operator", world.a, own.run_id), 200)
    assert body["estimated_tokens"] == 10
    assert set(world.diff(before)["cost_events"].changed) == {own.id}
    assert world.row(CostEvent, cost_id=foreign.id).metadata_payload["lease_status"] == "active"
    # The run row decides first: tenant B is refused although it has a ledger row under that run ID.
    before = world.snapshot()
    expect(release(world, "operator", world.b, own.run_id), 403, "tenant_mismatch")
    assert world.diff(before) == {}


@pytest.mark.parametrize("role", RELEASERS)
@pytest.mark.parametrize("with_run", (True, False), ids=("run", "purged"))
def test_released_by_is_ignored_for_tenant_callers(world: World, role, with_run):  # noqa: F811
    cost = world.create("cost_event", world.a, **({} if with_run else {"run_id": PURGED}))
    expect(release(world, role, world.a, cost.run_id, reason="cleanup", released_by="key:forged"), 200)
    event = world.row(GovernanceEvent, event_type="finops_token_lease_released")
    assert event.user_id == f"key:{world.a.key_ids[role]}"


def test_a_running_own_run_is_still_refused(world: World):  # noqa: F811
    run = world.create("run", world.a, status="running")
    world.create("cost_event", world.a, run_id=run.id)
    before = world.snapshot()
    expect(release(world, "operator", world.a, run.id), 409, "run_currently_running")
    assert world.diff(before) == {}


@pytest.mark.parametrize("scoped", (False, True), ids=("internal", "scoped"))
def test_the_service_filters_only_when_it_is_told_to(world: World, scoped):  # noqa: F811
    """``tenant_id`` alone names the tenant of the lease; it is no filter."""
    pair = world.both("cost_event", run_id=PURGED)
    plan_with_lease(world, world.a, PURGED)

    async def scenario():
        async with world.session_factory() as session:
            scope = {"only_tenant_id": world.b.tenant_id} if scoped else {"tenant_id": world.b.tenant_id}
            record = await release_run_budget_lease(session, None, run_id=PURGED, **scope)
            await session.commit()
            return record

    record = asyncio.run(scenario())
    assert (record.tenant_id, record.estimated_tokens) == (world.b.tenant_id, 10 if scoped else 20)
    released = {row.cost_id for row in world.rows(CostEvent) if row.metadata_payload["lease_status"] == "released"}
    assert released == ({pair.b.id} if scoped else pair.ids)
    lease = world.row(ExecutionPlan, run_id=PURGED).model_route["token_lease"]
    assert lease["status"] == ("active" if scoped else "released")


def test_every_caller_that_knows_the_run_limits_the_release_to_its_tenant():
    """The Dashboard form is for platform users, who also release leases of runs that no longer exist."""
    unlimited = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "release_run_budget_lease":
                if "only_tenant_id" not in {keyword.arg for keyword in node.keywords}:
                    unlimited.append(path.relative_to(ROOT).as_posix())
    assert unlimited == ["app/ui/routers/finops.py"]


def test_the_service_does_not_find_the_run_of_another_tenant(world: World):  # noqa: F811
    run_id = world.create("run", world.a).run_id
    before = world.snapshot()

    async def scenario():
        async with world.session_factory() as session:
            record = await release_run_budget_lease(
                session, None, run_id=run_id, record_governance_event=True, only_tenant_id=world.b.tenant_id)
            await session.commit()
            return record

    assert asyncio.run(scenario()) is None and world.diff(before) == {}


def test_an_empty_tenant_limit_is_an_error_not_every_tenant(world: World):  # noqa: F811
    world.create("cost_event", world.a, run_id=PURGED)

    async def scenario():
        async with world.session_factory() as session:
            await release_run_budget_lease(session, None, run_id=PURGED, only_tenant_id="")

    with pytest.raises(ValueError, match="only_tenant_id"):
        asyncio.run(scenario())


# --- item 11: usage by run --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("first", (SLUG_A, SLUG_B))
@pytest.mark.parametrize("role", READERS)
def test_usage_of_a_shared_run_id_is_split_by_tenant(world: World, role, first):  # noqa: F811
    tenants = (world.a, world.b) if first == SLUG_A else (world.b, world.a)
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    made = {
        tenant.slug: world.create("usage_event", tenant, run_id=PURGED, created_at=start + timedelta(minutes=index)).id
        for index, tenant in enumerate(tenants)
    }
    for tenant in tenants:
        rows = expect(world.call(role, "GET", f"/v1/usage-events/runs/{PURGED}", tenant=tenant), 200)
        assert [(row["usage_id"], row["tenant_id"]) for row in rows] == [(made[tenant.slug], tenant.tenant_id)]


def test_usage_of_a_purged_foreign_run_looks_like_an_unknown_run(world: World):  # noqa: F811
    world.create("usage_event", world.a, run_id=PURGED)
    foreign = world.call("viewer", "GET", f"/v1/usage-events/runs/{PURGED}", tenant=world.b)
    unknown = world.call("viewer", "GET", "/v1/usage-events/runs/run_never_seen", tenant=world.b)
    assert expect(foreign, 200) == expect(unknown, 200) == []


def test_usage_of_an_own_run_leaves_out_foreign_rows(world: World):  # noqa: F811
    own = world.create("usage_event", world.a)
    world.create("usage_event", world.b, run_id=own.run_id)
    rows = expect(world.call("viewer", "GET", f"/v1/usage-events/runs/{own.run_id}"), 200)
    assert [row["usage_id"] for row in rows] == [own.id]
    expect(world.call("viewer", "GET", f"/v1/usage-events/runs/{own.run_id}", tenant=world.b), 403, "tenant_mismatch")


# --- item 11: cost by run ---------------------------------------------------------------------------------------------


def add_violation(world: World, tenant: Tenant, run_id: str) -> str:  # noqa: F811
    budget_id = f"budget_{tenant.slug}"

    async def scenario():
        async with world.session_factory() as session:
            session.add(BudgetViolation(
                violation_id=f"bv_{tenant.slug}", budget_id=budget_id, tenant_id=tenant.tenant_id, run_id=run_id, scope="tenant",
                scope_id=tenant.tenant_id, violation_type="x", severity="high", threshold_type="hard", decision="fail_closed",
                recommended_action="fail_closed", action_taken="fail_closed"))
            await session.commit()

    asyncio.run(scenario())
    return budget_id


@pytest.mark.parametrize("first", (SLUG_A, SLUG_B))
@pytest.mark.parametrize("role", READERS)
def test_cost_of_a_shared_run_id_is_split_by_tenant(world: World, role, first):  # noqa: F811
    tenants = (world.a, world.b) if first == SLUG_A else (world.b, world.a)
    start = datetime.now(timezone.utc) - timedelta(hours=1)
    amounts = {SLUG_A: Decimal("0.5"), SLUG_B: Decimal("4")}
    usage, cost = {}, {}
    for index, tenant in enumerate(tenants):
        extra = {"run_id": PURGED, "created_at": start + timedelta(minutes=index)}
        usage[tenant.slug] = world.create("usage_event", tenant, **extra).id
        amount = amounts[tenant.slug]
        cost[tenant.slug] = world.create(
            "cost_event", tenant, estimated_cost=amount, net_cost=amount, base_currency_cost=amount, provider=f"p-{tenant.slug}", **extra).id
    budget_id = add_violation(world, world.a, PURGED)
    for tenant, other in ((world.a, SLUG_B), (world.b, SLUG_A)):
        response = world.call(role, "GET", f"/v1/cost/runs/{PURGED}", tenant=tenant)
        body = expect(response, 200)
        assert body["tenant_id"] == tenant.tenant_id
        assert [row["usage_id"] for row in body["usage_events"]] == [usage[tenant.slug]]
        assert [row["cost_id"] for row in body["cost_events"]] == [cost[tenant.slug]]
        assert Decimal(body["estimated_cost"]) == Decimal(body["settled_cost"]) == amounts[tenant.slug]
        assert (body["budget_status"], body["budget_policy_id"]) == (("exceeded", budget_id) if tenant is world.a else ("within_budget", ""))
        assert other not in response.text


def test_cost_of_a_purged_foreign_run_looks_like_an_unknown_run(world: World):  # noqa: F811
    world.create("cost_event", world.a, run_id=PURGED)
    world.create("usage_event", world.a, run_id=PURGED)
    foreign = world.call("viewer", "GET", f"/v1/cost/runs/{PURGED}", tenant=world.b)
    unknown = world.call("viewer", "GET", "/v1/cost/runs/run_never_seen", tenant=world.b)
    assert expect(foreign, 404, "http_error")["error"] == expect(unknown, 404, "http_error")["error"]


def test_cost_of_an_own_run_leaves_out_foreign_rows(world: World):  # noqa: F811
    own = world.create("cost_event", world.a)
    world.create("cost_event", world.b, run_id=own.run_id)
    body = expect(world.call("viewer", "GET", f"/v1/cost/runs/{own.run_id}"), 200)
    assert [row["cost_id"] for row in body["cost_events"]] == [own.id]
    assert Decimal(body["estimated_cost"]) == Decimal("0.5")
    expect(world.call("viewer", "GET", f"/v1/cost/runs/{own.run_id}", tenant=world.b), 403, "tenant_mismatch")


# --- the Dashboard ----------------------------------------------------------------------------------------------------

BOUND_ROLES = tuple(role for role in permissions.ROLES if role not in permissions.PLATFORM_ONLY_ROLES)


def test_the_run_page_shows_a_tenant_bound_user_only_the_own_costs(world: World, signed_in):  # noqa: F811
    own = world.create("cost_event", world.a, estimated_cost=Decimal("0.5"))
    world.create("cost_event", world.b, run_id=own.run_id, estimated_cost=Decimal("4"), step_id=f"step-{SLUG_B}")

    def page() -> tuple[Decimal, str]:
        response = world.client.get(f"/dashboard/runs/{own.run_id}")
        assert response.status_code == 200, response.text[:300]
        shown = re.search(r'stat-label">Estimated</div><div class="stat-value">([0-9.]+) ', response.text)
        return Decimal(shown.group(1)), response.text

    for role in BOUND_ROLES:
        signed_in(role=role, tenant_id=world.a.tenant_id)
        amount, text = page()
        assert amount == Decimal("0.5"), role
        assert SLUG_B not in text, role
    signed_in(role="admin")
    amount, text = page()
    assert amount == Decimal("4.5")
    assert f"step-{SLUG_B}" in text


def test_no_tenant_bound_user_reaches_the_dashboard_lease_release(world: World, signed_in):  # noqa: F811
    """The form needs ``finops.manage``, which only ``admin`` holds, and an ``admin`` account cannot be bound to a tenant."""
    assert permissions.PERMISSIONS["finops.manage"] == permissions.PLATFORM_ONLY_ROLES == {"admin"}
    world.create("cost_event", world.a, run_id=PURGED)
    hold_lease(world, world.a, PURGED)
    watched = ("cost_events", "execution_plans")
    leases, before = dict(world.client.state_store.token_leases), world.snapshot(*watched)
    for role in BOUND_ROLES:
        for tenant in (world.a, world.b):
            signed_in(role=role, tenant_id=tenant.tenant_id)
            for form in ({}, {"tenant_id": world.a.tenant_id}):
                refused = world.client.post(f"/dashboard/costs/leases/{PURGED}/release", data=form, follow_redirects=False)
                error = expect(refused, 403, "permission_denied")["error"]
                assert error["permission"] == "finops.manage"
    assert world.diff(before) == {}
    assert world.client.state_store.token_leases == leases
    assert world.rows(GovernanceEvent, event_type="finops_token_lease_released") == []

    with pytest.raises(users.AccessError) as created:
        signed_in(role="admin", tenant_id=world.a.tenant_id)
    assert created.value.code == "role_is_platform_only"
    bound = signed_in(role="tenant_admin", tenant_id=world.a.tenant_id).user

    async def promote():
        async with world.session_factory() as session:
            await users.change_role(session, user_id=bound.user_id, role="admin", tenant_id=world.a.tenant_id, actor="test")

    with pytest.raises(users.AccessError) as changed:
        asyncio.run(promote())
    assert changed.value.code == "role_is_platform_only"


# --- item 8: the price file of a dry run ------------------------------------------------------------------------------

DRY_RUN = "/v1/admin/finops/pricing/import/dry-run"
OTHER_FILES = (
    "config/secret.yaml", "/etc/passwd", "../app/seeds/model_pricing_seed.yaml", "", " ", "app/seeds/other.yaml",
    # Spellings of the default file: only the exact default passes, so nothing depends on how a path is resolved.
    f"./{DEFAULT_FILE}", f"{DEFAULT_FILE} ", f" {DEFAULT_FILE}", "app//seeds/model_pricing_seed.yaml",
    "app/seeds/../seeds/model_pricing_seed.yaml", "app\\seeds\\model_pricing_seed.yaml", DEFAULT_FILE.upper(),
)


@pytest.fixture
def loaded(monkeypatch) -> list[str]:
    """Paths the loader was asked for; it always answers with the default file."""
    paths: list[str] = []
    original = finops_router.load_pricing_seed

    def spy(path):
        paths.append(path)
        return original(DEFAULT_FILE)

    monkeypatch.setattr(finops_router, "load_pricing_seed", spy)
    return paths


def test_the_default_price_file_is_the_schema_default():
    assert PricingImportRequest().file_path == DEFAULT_FILE


@pytest.mark.parametrize("role", ("tenant_admin", "reviewer"))
def test_tenant_roles_may_not_name_a_price_file(world: World, loaded, role):  # noqa: F811
    before = world.snapshot()
    for path in OTHER_FILES:
        response = world.call(role, "POST", DRY_RUN, json={"file_path": path})
        expect(response, 403, "pricing_file_path_forbidden")
        assert not path.strip() or path not in response.text
    assert loaded == []
    assert world.diff(before) == {}


@pytest.mark.parametrize("body", ({}, {"file_path": DEFAULT_FILE}), ids=("omitted", "named"))
@pytest.mark.parametrize("role", ("tenant_admin", "reviewer"))
def test_tenant_roles_may_preview_the_default_price_file(world: World, loaded, role, body):  # noqa: F811
    report = expect(world.call(role, "POST", DRY_RUN, json=body), 200)
    assert report["import_mode"] == "dry_run" and report["valid_rows"] > 0
    assert loaded == [DEFAULT_FILE]


@pytest.mark.parametrize("role", ("admin", "super_admin", "finops_admin"))
def test_price_maintainers_may_name_any_file(world: World, loaded, role):  # noqa: F811
    expect(world.call(role, "POST", DRY_RUN, json={"file_path": "prices/next.yaml"}), 200)
    assert loaded == ["prices/next.yaml"]


def test_without_authentication_any_price_file_may_be_named(world: World, loaded):  # noqa: F811
    world.configure(AUTH_ENABLED="false")
    expect(world.call(None, "POST", DRY_RUN, json={"file_path": "prices/next.yaml"}), 200)
    assert loaded == ["prices/next.yaml"]


@pytest.mark.parametrize("role", ("viewer", "operator", "auditor", "end_user"))
def test_the_role_is_checked_before_the_price_file(world: World, loaded, role):  # noqa: F811
    expect(world.call(role, "POST", DRY_RUN, json={"file_path": "x.yaml"}), 403, "insufficient_role")
    assert loaded == []


# --- cost adjustments: a repeat is recognised inside one tenant only --------------------------------------------------

ADJUSTMENTS = "/v1/cost/adjustments"


def adjustment(amount: str, invoice: str, key: str | None = "shared-key", **extra) -> dict:
    values = {"amount": amount, "provider_invoice_id": invoice, "reason": "true-up", **extra}
    return values if key is None else {**values, "idempotency_key": key}


def old_cost_id(source: str) -> str:
    """The ID ``v1.6.5`` stored: a hash of the client's key alone."""
    return f"cost_adj_{hashlib.sha256(source.encode('utf-8')).hexdigest()[:32]}"


def adjust(world: World, tenant: Tenant, body: dict, role: str = "finops_admin") -> dict:  # noqa: F811
    return expect(world.call(role, "POST", ADJUSTMENTS, tenant=tenant, json={"tenant_id": tenant.tenant_id, **body}), 200)


def store(world: World, *payloads: CostAdjustmentCreateRequest) -> list[str]:  # noqa: F811
    """Call the service directly (the Dashboard uses it too), one session per call."""

    async def scenario():
        ids = []
        for payload in payloads:
            async with world.session_factory() as session:
                ids.append((await create_cost_adjustment(session, payload)).cost_id)
        return ids

    return asyncio.run(scenario())


@pytest.mark.parametrize("role", ("admin", "finops_admin"))
@pytest.mark.parametrize("first", (SLUG_A, SLUG_B))
def test_two_tenants_may_use_the_same_idempotency_key(world: World, first, role):  # noqa: F811
    one, two = (world.a, world.b) if first == SLUG_A else (world.b, world.a)
    row_one = adjust(world, one, adjustment("50.00", "INV-ONE"), role)
    before = world.snapshot("cost_events")
    row_two = adjust(world, two, adjustment("7.25", "INV-TWO"), role)

    assert (row_two["tenant_id"], row_two["provider_invoice_id"], Decimal(row_two["actual_cost"])) == (
        two.tenant_id, "INV-TWO", Decimal("7.25"))
    assert row_two["user_id"] == f"key:{two.key_ids[role]}"
    changes = world.diff(before)["cost_events"]
    assert (set(changes.added), changes.changed, changes.removed) == ({row_two["cost_id"]}, {}, {})
    stored = {(row.tenant_id, row.provider_invoice_id, row.actual_cost) for row in world.rows(CostEvent)}
    assert stored == {(one.tenant_id, "INV-ONE", Decimal("50")), (two.tenant_id, "INV-TWO", Decimal("7.25"))}

    before = world.snapshot()
    for tenant, row in ((one, row_one), (two, row_two)):
        repeat = adjust(world, tenant, adjustment("999", "INV-REPEAT"), role)
        assert (repeat["cost_id"], repeat["tenant_id"], repeat["provider_invoice_id"], Decimal(repeat["actual_cost"])) == (
            row["cost_id"], tenant.tenant_id, row["provider_invoice_id"], Decimal(row["actual_cost"]))
    assert world.diff(before) == {}


def test_a_row_with_the_old_id_is_repeated_by_its_own_tenant_only(world: World):  # noqa: F811
    old_id = old_cost_id("shared-key")
    world.create(
        "cost_event", world.a, run_id="", cost_id=old_id, cost_type="adjustment", provider_invoice_id="INV-OLD",
        actual_cost=Decimal("50"), estimated_cost=Decimal("0"), metadata_payload={})
    before = world.snapshot()
    repeat = adjust(world, world.a, adjustment("50.00", "INV-OLD"))
    assert (repeat["cost_id"], repeat["tenant_id"]) == (old_id, world.a.tenant_id)
    assert world.diff(before) == {}

    other = adjust(world, world.b, adjustment("7.25", "INV-NEW"))
    assert other["cost_id"] != old_id
    assert (other["tenant_id"], other["provider_invoice_id"]) == (world.b.tenant_id, "INV-NEW")
    changes = world.diff(before)["cost_events"]
    assert (set(changes.added), changes.changed) == ({other["cost_id"]}, {})
    assert adjust(world, world.b, adjustment("7.25", "INV-NEW"))["cost_id"] == other["cost_id"]
    assert len(world.rows(CostEvent)) == 2


def test_without_a_key_the_content_decides_about_a_repeat(world: World):  # noqa: F811
    body = adjustment("50.00", "INV-1", key=None)
    first = adjust(world, world.a, body)
    assert adjust(world, world.a, body)["cost_id"] == first["cost_id"]
    assert adjust(world, world.a, {**body, "idempotency_key": "  "})["cost_id"] == first["cost_id"]
    others = [
        adjust(world, world.a, {**body, **change})["cost_id"]
        for change in ({"amount": "50.01"}, {"provider_invoice_id": "INV-2"}, {"currency": "TWD"}, {"reason": "another reason"})
    ]
    others.append(adjust(world, world.b, body)["cost_id"])
    assert len({first["cost_id"], *others}) == 6 == len(world.rows(CostEvent))


def test_an_old_row_without_a_key_is_still_repeated(world: World):  # noqa: F811
    amount = _decimal_json(_money(Decimal("50.00")))
    old_id = old_cost_id(f"{world.a.tenant_id}|INV-1|{amount}|USD|true-up")
    world.create("cost_event", world.a, run_id="", cost_id=old_id, cost_type="adjustment", metadata_payload={})
    before = world.snapshot()
    assert adjust(world, world.a, adjustment("50.00", "INV-1", key=None))["cost_id"] == old_id
    assert world.diff(before) == {}


@pytest.mark.parametrize(
    "pairs", ((("ab", "c"), ("a", "bc")), (("a|b", "c"), ("a", "b|c")), (('a","b', "c"), ("a", 'b","c')), (("a:b", "c"), ("a", "b:c"))),
    ids=("plain", "pipe", "quote", "colon"))
def test_tenant_and_key_cannot_be_shifted_into_each_other(world: World, pairs):  # noqa: F811
    payloads = [CostAdjustmentCreateRequest(tenant_id=tenant, **adjustment("5", f"INV-{index}", key)) for index, (tenant, key) in enumerate(pairs)]
    ids = store(world, *payloads)
    assert len(set(ids)) == 2
    assert {(row.cost_id, row.tenant_id, row.provider_invoice_id) for row in world.rows(CostEvent)} == {
        (ids[0], pairs[0][0], "INV-0"), (ids[1], pairs[1][0], "INV-1")}


def test_a_new_id_fits_the_column_and_never_has_the_old_shape(world: World):  # noqa: F811
    """``cost_id`` is unique over all tenants: a different length means a new ID cannot meet an old one, whatever the key."""
    cost_id = adjust(world, world.a, adjustment("5", "INV-1", "k" * 500))["cost_id"]
    assert cost_id.startswith("cost_adj_")
    assert len(old_cost_id("x")) < len(cost_id) <= CostEvent.__table__.c.cost_id.type.length == 64
