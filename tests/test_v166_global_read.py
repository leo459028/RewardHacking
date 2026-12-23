"""v1.6.6 D5b: ``global_read`` endpoints hold nothing of another tenant, and tenant prices stay with their tenant.

The scan fills the database with rows of tenant A, reads every ``global_read`` row of the scope table with keys of tenant B
and looks for A's strings in the full response. Every ID, tenant name and key ID of A contains A's slug (tests/v166_fixtures).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, NamedTuple

import pytest
from sqlalchemy import select

from app.models.access import DashboardUser
from app.models.base import Base
from app.models.finops import (
    BudgetPolicy,
    BudgetViolation,
    CostEvent,
    PricingCatalog,
    PricingChangeLog,
    PricingImportBatch,
    UsageEvent,
)
from app.models.checkpoint import ReplayAttempt
from app.models.judge import JudgeProfileConfig
from app.models.sandbox import SandboxJob, VerificationRun, VerificationSuite
from app.services.auth import API_KEY_ROLES, PLATFORM_ROLES, TENANT_DELEGABLE_ROLES
from app.services.finops.core import DEFAULT_PRICING
from app.services.pricing_import import PricingImportReport
from tests.scope_table_v166 import ANONYMOUS, ROWS, Row
from tests.v166_fixtures import BUILDERS, LONG_AGO, SLUG_A, SLUG_B, Tenant, World, world  # noqa: F401

Key = tuple[str, str]
CATALOG, ADMIN_CATALOG = "/v1/pricing", "/v1/admin/finops/pricing"
CHANGES = f"{ADMIN_CATALOG}/changes"
PRICE_LISTS = (CATALOG, ADMIN_CATALOG)
LIST_READERS = {
    CATALOG: ("viewer", "operator", "reviewer", "tenant_admin", "auditor"),
    ADMIN_CATALOG: ("reviewer", "tenant_admin"),
}
CATALOG_KEEPERS = (*PLATFORM_ROLES, "finops_admin")  # they may change every price row, so they see every price row


def expect(response, status: int = 200):
    assert response.status_code == status, response.text
    return response.json()


# --- the scan -----------------------------------------------------------------------------------------------------------


class Scan(NamedTuple):
    """One request. ``shows`` must be in the answer: an empty or refused answer proves nothing."""

    path: str  # may name an ID of ``fill``
    shows: str
    body: dict[str, Any] | None = None


class Allowed(NamedTuple):
    strings: frozenset[str]  # exactly the strings of tenant A that the answer still holds
    reason: str


SCANS: dict[Key, Scan] = {
    ("GET", "/v1/healthz"): Scan("/v1/healthz", '"ok"'),
    ("GET", "/v1/readyz"): Scan("/v1/readyz", '"ready"'),
    ("GET", "/v1/control-plane/workflows"): Scan("/v1/control-plane/workflows", "shared-workflow"),
    ("GET", "/v1/control-plane/tools"): Scan("/v1/control-plane/tools", "shared_tool"),
    ("GET", "/v1/control-plane/mcp-servers"): Scan("/v1/control-plane/mcp-servers", "shared-server"),
    ("POST", "/v1/control-plane/tools/{tool_name}/validate-arguments"): Scan(
        "/v1/control-plane/tools/shared_tool/validate-arguments", '"tool_name":"shared_tool"', {"arguments": {}}),
    ("GET", "/v1/control-plane/breakers"): Scan("/v1/control-plane/breakers", "shared_tool"),
    ("GET", CATALOG): Scan(CATALOG, "price_shared"),
    ("GET", ADMIN_CATALOG): Scan(ADMIN_CATALOG, "price_shared"),
    ("GET", ADMIN_CATALOG + "/{pricing_id}"): Scan(f"{ADMIN_CATALOG}/price_shared", "price_shared"),
    ("POST", ADMIN_CATALOG + "/import/dry-run"): Scan(f"{ADMIN_CATALOG}/import/dry-run", '"import_mode":"dry_run"', {}),
    ("GET", ADMIN_CATALOG + "/imports"): Scan(f"{ADMIN_CATALOG}/imports", "{import_batch_id}"),
    ("GET", ADMIN_CATALOG + "/imports/{import_batch_id}"): Scan(ADMIN_CATALOG + "/imports/{import_batch_id}", "{import_batch_id}"),
    ("GET", ADMIN_CATALOG + "/sources"): Scan(f"{ADMIN_CATALOG}/sources", '"source_id":"src_'),
    ("GET", CHANGES): Scan(CHANGES, "price_shared"),
    ("GET", "/v1/evaluations/judge/profiles"): Scan("/v1/evaluations/judge/profiles", "shared-judge"),
    ("GET", "/v1/evaluations/judge/templates"): Scan("/v1/evaluations/judge/templates", '"templates":[{{'),
    ("GET", "/v1/honeypots"): Scan("/v1/honeypots", "{probe_id}"),
    ("GET", "/v1/honeypots/{probe_id}/package"): Scan("/v1/honeypots/{probe_id}/package", '"task_type"'),
    ("GET", "/v1/operations/readiness"): Scan("/v1/operations/readiness", '"check_key":"tenant_api_keys"'),
    ("GET", "/v1/operations/evidence"): Scan("/v1/operations/evidence", "shared drill"),
    ("GET", "/v1/operations/release-gates"): Scan("/v1/operations/release-gates", "{gate_id}"),
    ("GET", "/v1/operations/release-gates/{gate_id}"): Scan("/v1/operations/release-gates/{gate_id}", "{gate_id}"),
    ("GET", "/v1/observability/summary"): Scan("/v1/observability/summary", '"dlq":1'),
    ("GET", "/v1/observability/tracing"): Scan("/v1/observability/tracing", '"'),
    ("GET", "/v1/retention/policy"): Scan("/v1/retention/policy", '"purge_mode"'),
    ("GET", "/v1/retention/plans/{purge_id}"): Scan("/v1/retention/plans/{purge_id}", '"status":"planned"'),
    ("GET", "/v1/retention/purges"): Scan("/v1/retention/purges", '"status":"planned"'),
    ("GET", "/v1/retention/finops-ledger-report"): Scan("/v1/retention/finops-ledger-report", '"expired_count":1'),
    ("GET", "/v1/sandbox/status"): Scan("/v1/sandbox/status", "shared-runner"),
}

PLATFORM_KEY = f"key:key_{SLUG_A}_admin"  # tenant A's platform key writes every shared entity of ``fill``
UNTIL_P4 = "names the platform key that wrote the row; projected in P4 (D17)"
ACTORS = Allowed(frozenset({PLATFORM_KEY}), UNTIL_P4)
KEY_CHECKS = Allowed(
    frozenset({f"{SLUG_A}-v166", *(f"key_{SLUG_A}_{name}" for name in (*API_KEY_ROLES, "spare"))}),
    "the checks of API keys name keys and tenants; masked in P4 (D15)")
STORED_CHECKS = Allowed(KEY_CHECKS.strings | {PLATFORM_KEY}, KEY_CHECKS.reason)

# What stays, with the reason (D5b). Nothing else is ever added here without a decision in the plan.
EXCEPTIONS: dict[Key, Allowed] = {
    ("GET", "/v1/control-plane/mcp-servers"): Allowed(
        frozenset({f"{SLUG_A}-v166"}), "allowed_tenants names tenants; changing it needs the control-plane router move first"),
    ("GET", "/v1/evaluations/judge/profiles"): Allowed(
        frozenset({f"https://judge.{SLUG_A}.example/v1", f"judge.{SLUG_A}.example", f"{SLUG_A}_judge_api_key"}),
        "host and key variable of the platform's judge: platform settings, not data of a tenant"),
}
# Rows with an open P4 gap. A row that closes the gap must leave this table (``test_the_exceptions_match_the_scope_table``).
OPEN_UNTIL_P4: dict[Key, Allowed] = {
    ("GET", CATALOG): ACTORS,
    ("GET", ADMIN_CATALOG): ACTORS,
    ("GET", ADMIN_CATALOG + "/{pricing_id}"): ACTORS,
    ("GET", ADMIN_CATALOG + "/imports"): ACTORS,
    ("GET", ADMIN_CATALOG + "/imports/{import_batch_id}"): ACTORS,
    ("GET", CHANGES): ACTORS,
    ("GET", "/v1/operations/readiness"): KEY_CHECKS,
    ("GET", "/v1/operations/evidence"): ACTORS,
    ("GET", "/v1/operations/release-gates"): STORED_CHECKS,
    ("GET", "/v1/operations/release-gates/{gate_id}"): STORED_CHECKS,
    ("GET", "/v1/sandbox/status"): Allowed(frozenset({f"sbj_{SLUG_A}_running"}), "the job a runner works on; hidden in P4 (D5a+)"),
}


def global_rows() -> list[Row]:
    return [row for row in ROWS if row.scope == "global_read"]


def unscanned(rows: list[Row]) -> list[Key]:
    return [row.key for row in rows if row.key not in SCANS]


def strings_of(slug: str, text: str) -> set[str]:
    """Every string in ``text`` that contains the slug: IDs, tenant names, key IDs, users, hosts."""
    return set(re.findall(rf"[\w.:/-]*{slug}[\w.:/-]*", text.lower()))


def add_rows(world: World, *rows: Any) -> None:  # noqa: F811
    async def scenario() -> None:
        async with world.session_factory() as session:
            session.add_all(rows)
            await session.commit()

    asyncio.run(scenario())


def add_price(world: World, pricing_id: str, **columns: Any) -> str:  # noqa: F811
    values = {
        "pricing_id": pricing_id, "provider": "openai", "resource_type": "model", "model_name": "m-1", "token_type": "input",
        "price_unit": "per_1m_tokens", "unit_price": Decimal("1"), "scope_type": "system_default",
        "effective_from": datetime(2000, 1, 1, tzinfo=timezone.utc),
    }
    add_rows(world, PricingCatalog(**{**values, **columns}))
    return pricing_id


def import_summary(slug: str) -> dict[str, Any]:
    """The report an import stores when it held a contract row of the tenant ``slug`` with an old source."""
    row = {"row": 0, "provider": "openai", "model_name": f"{slug}-private-model", "source_url": f"contract://{slug}/2024"}
    report = PricingImportReport(valid_rows=3, new_rows=2, warnings=[row], stale_sources=[row], invalid_rows=[row],
                                 missing_optional_fields=[row], duplicate_keys=[row], unsupported_enum_values=[row])
    return report.to_dict()


def fill(world: World, tenant: Tenant) -> dict[str, str]:  # noqa: F811
    """Rows of ``tenant`` in every table that has a tenant, and shared entities written with its platform key."""
    slug, tenant_id, new_id = tenant.slug, tenant.tenant_id, lambda prefix: world.new_id(prefix, tenant)
    # A purge belongs to the platform, so its own ID names no tenant; the runs inside it are the tenant's.
    overrides = {
        "retention_purge": {"purge_id": "purge_shared", "plan_digest": "0" * 64},
        "api_key": dict.fromkeys(("key_id", "name", "key_hash"), f"key_{slug}_spare"),
    }
    made = {entity: world.create(entity, tenant, **overrides.get(entity, {})) for entity in BUILDERS}
    world.create("usage_event", tenant, created_at=LONG_AGO)
    run_id = made["run"].id
    job_id = f"sbj_{slug}_running"
    add_rows(
        world,
        BudgetPolicy(budget_id=new_id("budget_"), tenant_id=tenant_id, policy_name=f"budget-{slug}", limit_amount=Decimal("1")),
        BudgetViolation(violation_id=new_id("bv_"), tenant_id=tenant_id, run_id=run_id, violation_type="hard_limit", severity="critical"),
        DashboardUser(user_id=new_id("usr_"), username=f"user-{slug}", role="viewer", tenant_id=tenant_id),
        ReplayAttempt(replay_id=new_id("replay_"), source_run_id=run_id, tenant_id=tenant_id),
        SandboxJob(job_id=job_id, kind="verification", tenant_id=tenant_id, run_id=run_id, status="running"),
        VerificationSuite(suite_id=new_id("vsu_"), tenant_id=tenant_id, name=f"suite-{slug}", artifact_digest="0" * 64),
        VerificationRun(verification_id=new_id("vrf_"), run_id=run_id, tenant_id=tenant_id, suite_id="vsu"),
        PricingChangeLog(change_id=new_id("pcl_"), pricing_id_old="", pricing_id_new=f"price_{slug}_contract", change_type="create"),
        JudgeProfileConfig(name="shared-judge", config={
            "provider": "openai_compatible", "base_url": f"https://judge.{slug}.example/v1", "model": "shared-model",
            "api_key_env": f"{slug.upper()}_JUDGE_API_KEY"}),
    )
    for scope_type in ("tenant_override", "contract", "manual"):
        add_price(world, f"price_{slug}_{scope_type}", scope_type=scope_type, scope_id=tenant_id)
    add_price(world, "price_shared")

    def write(method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return expect(world.call("admin", method, path, tenant=tenant, json=body))

    write("PATCH", f"{ADMIN_CATALOG}/price_shared", {"unit_price": "2"})
    write("POST", f"{ADMIN_CATALOG}/import/apply", {"created_by": ""})
    add_rows(world, PricingImportBatch(
        import_batch_id="pib_shared", source_file_name="prices.yaml", source_file_hash="0" * 64, import_mode="apply", status="applied",
        created_by=f"key:key_{slug}_admin", summary={**import_summary(slug), "import_batch_id": "pib_shared"},
        error_details={"row": f"{slug}-private-model"}))
    write("POST", "/v1/control-plane/workflows", {
        "workflow_id": "shared-workflow", "version": "1", "task_type": "analysis", "display_name": "Shared"})
    write("POST", "/v1/control-plane/tools", {"tool_name": "shared_tool", "display_name": "Shared", "task_types": ["analysis"]})
    write("POST", "/v1/control-plane/mcp-servers", {"mcp_server_id": "shared-server", "allowed_tenants": [tenant_id]})
    write("POST", "/v1/control-plane/tools/shared_tool/breaker/open", {"reason": "maintenance"})
    write("POST", "/v1/operations/evidence", {"evidence_type": "backup_restore_drill", "status": "pass", "summary": "shared drill"})
    gate = write("POST", "/v1/operations/release-gates", {"release_version": "1.0", "created_by": PLATFORM_KEY})
    probes = expect(world.call("admin", "GET", "/v1/honeypots", tenant=tenant))["probes"]
    now = datetime.now(timezone.utc)
    world.client.state_store.sandbox_runners["shared-runner"] = (
        now + timedelta(minutes=5), {"runner_id": "shared-runner", "at": now.isoformat(), "current_job_id": job_id})
    return {
        "import_batch_id": "pib_shared", "gate_id": gate["gate_id"], "probe_id": probes[0]["probe_id"],
        "purge_id": "purge_shared",
    }


def test_fill_reaches_every_table_that_has_a_tenant(world: World):  # noqa: F811
    """A new tenant table without a row here would not be covered by the scan."""
    fill(world, world.a)
    with_tenant = [table for table in Base.metadata.sorted_tables if "tenant_id" in table.columns]
    stored = world.snapshot(*(table.name for table in with_tenant))
    assert [t.name for t in with_tenant if not any(row["tenant_id"] == world.a.tenant_id for row in stored[t.name].values())] == []


def test_every_global_read_row_has_a_scan():
    rows = global_rows()
    assert rows and unscanned(rows) == []
    assert SCANS.keys() - {row.key for row in rows} == set()
    assert unscanned([*rows, replace(rows[0], path="/v1/new-catalog")]) == [("GET", "/v1/new-catalog")]


def test_the_exceptions_match_the_scope_table():
    """Two lasting exceptions; the others go with the P4 gap of their row."""
    assert len(EXCEPTIONS) == 2 and EXCEPTIONS.keys() <= SCANS.keys()
    assert OPEN_UNTIL_P4.keys() == {row.key for row in global_rows() if any(gap.phase == "P4" for gap in row.gaps)}
    assert all(entry.reason and entry.strings for entry in (*EXCEPTIONS.values(), *OPEN_UNTIL_P4.values()))


def scan_roles(row: Row) -> list[str | None]:
    """Every role a tenant administrator may hand out, and no key where the endpoint needs none."""
    roles = [role for role in TENANT_DELEGABLE_ROLES if role in row.roles_target]
    return [*roles, None] if ANONYMOUS in row.roles_target else roles


class Answer(NamedTuple):
    status: int
    shows: bool
    strings: set[str]


Answers = dict[tuple[Key, str | None], Answer]
_ANSWERS: Answers = {}  # one filled database serves every row: the scan only reads


@pytest.fixture
def answers(request) -> Answers:
    if not _ANSWERS:
        world = request.getfixturevalue("world")
        ids = fill(world, world.a)
        found: Answers = {}
        for row in global_rows():
            scan = SCANS[row.key]
            for role in scan_roles(row):
                response = world.call(role, row.method, scan.path.format(**ids), tenant=world.b, json=scan.body)
                shows = scan.shows.format(**ids) in response.text
                found[row.key, role] = Answer(response.status_code, shows, strings_of(SLUG_A, response.text))
        _ANSWERS.update(found)
    return _ANSWERS


@pytest.mark.parametrize("row", global_rows(), ids=lambda row: f"{row.method} {row.path}")
def test_a_global_read_answer_holds_nothing_of_another_tenant(answers: Answers, row: Row):
    # Equality with what is allowed: a string that no longer appears must leave the exception too.
    allowed = {**EXCEPTIONS, **OPEN_UNTIL_P4}.get(row.key, Allowed(frozenset(), "")).strings
    roles = scan_roles(row)
    assert roles
    for role in roles:
        assert answers[row.key, role] == Answer(200, True, set(allowed)), role


# --- the price catalog --------------------------------------------------------------------------------------------------

SHARED_PRICES = {"price_default", "price_manual"}


def prices(world: World) -> dict[str, set[str]]:  # noqa: F811
    """Every kind of row for both tenants; returns the IDs each side may read."""
    add_price(world, "price_default")
    add_price(world, "price_manual", scope_type="manual")
    own: dict[str, set[str]] = {}
    for tenant in (world.a, world.b):
        kinds = {
            "override": {"scope_type": "tenant_override"}, "contract": {"scope_type": "contract"},
            "flagged": {"scope_type": "manual", "is_tenant_override": True}, "labelled": {"scope_type": "manual"},
        }
        own[tenant.slug] = {
            add_price(world, f"price_{tenant.slug}_{kind}", scope_id=tenant.tenant_id, **columns) for kind, columns in kinds.items()
        }
    # Tenant prices that name no tenant: nobody can tell whose they are, so only the keepers of the catalog see them.
    own["nobody"] = {
        add_price(world, "price_unscoped_override", scope_type="tenant_override"),
        add_price(world, "price_unscoped_contract", scope_type="contract"),
        add_price(world, "price_unscoped_flag", scope_type="manual", is_tenant_override=True),
        add_price(world, "price_other_case", scope_type="contract", scope_id=world.a.tenant_id.upper()),  # not tenant A
    }
    return own


def listed(response) -> set[str]:
    rows = expect(response)
    found = {row["pricing_id"] for row in rows}
    assert len(found) == len(rows)
    return found


@pytest.mark.parametrize("path", PRICE_LISTS)
def test_a_price_list_holds_shared_rows_and_own_rows(world: World, path):  # noqa: F811
    own = prices(world)
    for role in LIST_READERS[path]:
        for tenant in (world.a, world.b):
            assert listed(world.call(role, "GET", path, tenant=tenant)) == SHARED_PRICES | own[tenant.slug], role


def test_the_filters_of_the_list_do_not_widen_it(world: World):  # noqa: F811
    prices(world)
    for scope_type, kind in (("contract", "contract"), ("tenant_override", "override")):
        response = world.call("reviewer", "GET", f"{ADMIN_CATALOG}?scope_type={scope_type}")
        assert listed(response) == {f"price_{SLUG_A}_{kind}"}


@pytest.mark.parametrize("path", PRICE_LISTS)
def test_the_keepers_of_the_catalog_see_every_price(world: World, path):  # noqa: F811
    everything = SHARED_PRICES.union(*prices(world).values())
    for role in CATALOG_KEEPERS:
        assert listed(world.call(role, "GET", path)) == everything, role
    world.configure(AUTH_ENABLED="false")
    assert listed(world.call(None, "GET", path)) == everything


def test_another_tenants_price_answers_like_an_unknown_one(world: World):  # noqa: F811
    own = prices(world)
    for role in LIST_READERS[ADMIN_CATALOG]:
        unknown = world.call(role, "GET", f"{ADMIN_CATALOG}/price_unknown")
        assert unknown.status_code == 404
        for pricing_id in own[SLUG_B] | own["nobody"]:
            response = world.call(role, "GET", f"{ADMIN_CATALOG}/{pricing_id}")
            assert (response.status_code, response.json()) == (404, unknown.json()), (role, pricing_id)
        for pricing_id in SHARED_PRICES | own[SLUG_A]:
            assert expect(world.call(role, "GET", f"{ADMIN_CATALOG}/{pricing_id}"))["pricing_id"] == pricing_id, role


def test_the_keepers_read_a_single_price_of_any_tenant(world: World):  # noqa: F811
    for pricing_id in set().union(*prices(world).values()):
        for role in CATALOG_KEEPERS:
            assert expect(world.call(role, "GET", f"{ADMIN_CATALOG}/{pricing_id}"))["pricing_id"] == pricing_id


def test_the_change_log_follows_the_price_it_is_about(world: World):  # noqa: F811
    prices(world)
    changes = {
        "shared": ("price_default", "price_manual"), "a": ("", f"price_{SLUG_A}_contract"), "b": ("", f"price_{SLUG_B}_contract"),
        "b_to_shared": (f"price_{SLUG_B}_override", "price_default"), "shared_to_b": ("price_default", f"price_{SLUG_B}_override"),
        "nobody": ("price_unscoped_contract", "price_unscoped_contract"),
    }
    add_rows(world, *(
        PricingChangeLog(change_id=name, pricing_id_old=old, pricing_id_new=new, change_type="update")
        for name, (old, new) in changes.items()
    ))

    def seen(role: str, tenant: Tenant) -> list[str]:
        return sorted(row["change_id"] for row in expect(world.call(role, "GET", CHANGES, tenant=tenant)))

    for role in LIST_READERS[ADMIN_CATALOG]:
        assert seen(role, world.a) == ["a", "shared"]
        assert seen(role, world.b) == ["b", "b_to_shared", "shared", "shared_to_b"]
    for role in CATALOG_KEEPERS:
        assert seen(role, world.a) == sorted(changes)


def shown_prices(response) -> set[tuple[str, str, str]]:
    """Provider, model and price of every row in the price table of the Costs page."""
    assert response.status_code == 200, response.text[:2000]
    table = response.text.split("<h2>Pricing Catalog</h2>")[1].split("</table>")[0]
    rows = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in table.split("<tr>")[1:]]
    return {(cells[0], cells[2], cells[4].split()[0]) for cells in rows if len(cells) == 6}


@pytest.fixture
def cost_page_prices(world: World) -> dict[str, tuple[str, str, str]]:  # noqa: F811
    """One price per owner, each with its own provider, model and amount; returns the row the page shows for it."""
    owners = {
        "shared": ("openai", "3", {}), "a": ("anthropic", "4.25", {"scope_type": "contract", "scope_id": world.a.tenant_id}),
        "b": ("google", "5.5", {"scope_type": "tenant_override", "scope_id": world.b.tenant_id}),
    }
    for owner, (provider, amount, columns) in owners.items():
        add_price(world, f"price_{owner}", provider=provider, model_name=f"model-{owner}", unit_price=Decimal(amount), **columns)
    return {owner: (provider, f"model-{owner}", amount) for owner, (provider, amount, _) in owners.items()}


@pytest.mark.parametrize("role", ["tenant_admin", "reviewer", "operator", "auditor"])
def test_the_costs_page_shows_a_bound_account_shared_and_own_prices(world: World, signed_in, cost_page_prices, role):  # noqa: F811
    signed_in(role=role, tenant_id=world.b.tenant_id)
    page = world.client.get("/dashboard/costs")
    assert shown_prices(page) == {cost_page_prices["shared"], cost_page_prices["b"]}
    for text in cost_page_prices["a"]:
        assert text not in page.text


def test_the_costs_page_says_when_a_bound_account_has_no_prices(world: World, signed_in):  # noqa: F811
    add_price(world, "price_a", scope_type="contract", scope_id=world.a.tenant_id)
    signed_in(role="tenant_admin", tenant_id=world.b.tenant_id)
    page = world.client.get("/dashboard/costs")
    assert shown_prices(page) == set() and "No pricing records." in page.text


def test_the_costs_page_shows_platform_accounts_every_price(world: World, signed_in, cost_page_prices):  # noqa: F811
    """Whichever tenant is selected: the filter of the page is about costs, not about the catalog."""
    for role in ("admin", "auditor"):
        signed_in(role=role)
        for path in ("/dashboard/costs", f"/dashboard/costs?tenant_id={world.b.tenant_id}"):
            assert shown_prices(world.client.get(path)) == set(cost_page_prices.values()), (role, path)


def test_the_costs_page_without_sign_in_shows_every_price(world: World, cost_page_prices):  # noqa: F811
    assert shown_prices(world.client.get("/dashboard/costs")) == set(cost_page_prices.values())


# --- stored units are readable ------------------------------------------------------------------------------------------

STORED_UNITS = sorted(str(item["price_unit"]) for item in DEFAULT_PRICING)
RUN = {
    "user_id": "u1", "task_type": "analysis", "prompt": "Analyze the dataset.", "goal": "Summarize the causes",
    "allowed_tools": ["read_data"],
}


def test_the_catalog_is_readable_after_a_run(world: World):  # noqa: F811
    """The first run stores the built-in prices, whose units are not all in the list that create and update accept."""
    expect(world.call("operator", "POST", "/v1/agent/submit", json={**RUN, "tenant_id": world.a.tenant_id}))
    stored = world.snapshot("pricing_catalog")
    for path in PRICE_LISTS:
        rows = expect(world.call("reviewer", "GET", path))
        assert sorted(row["price_unit"] for row in rows) == STORED_UNITS, path
        for row in rows:
            assert expect(world.call("reviewer", "GET", f"{ADMIN_CATALOG}/{row['pricing_id']}")) == row
    assert world.diff(stored) == {}


def test_create_and_update_accept_the_same_units_as_before(world: World):  # noqa: F811
    add_price(world, "price_default")
    before = world.snapshot()
    body = {"provider": "openai", "resource_type": "model", "unit_price": "1"}
    for unit in ("tool_call", "per_furlong", ""):
        assert world.call("admin", "POST", CATALOG, json={**body, "price_unit": unit}).status_code == 422, unit
        for path in PRICE_LISTS:
            assert world.call("admin", "PATCH", f"{path}/price_default", json={"price_unit": unit}).status_code == 422, unit
    assert world.diff(before) == {}
    assert expect(world.call("admin", "POST", CATALOG, json={**body, "price_unit": "per_call"}))["price_unit"] == "per_call"


def test_tenant_readers_get_the_counts_of_an_import_without_its_rows(world: World):  # noqa: F811
    summary = import_summary(SLUG_A)
    add_rows(world, PricingImportBatch(
        import_batch_id="pib_1", source_file_name="prices.yaml", source_file_hash="0" * 64, import_mode="apply", status="applied",
        summary=summary, error_details={"row": SLUG_A}))
    counts = {name: value for name, value in summary.items() if not isinstance(value, list)}
    assert counts["valid_rows"] == 3 and len(summary) - len(counts) == 6
    for role in ("admin", "super_admin", "finops_admin", "reviewer", "tenant_admin"):
        single = expect(world.call(role, "GET", f"{ADMIN_CATALOG}/imports/pib_1", tenant=world.b))
        assert expect(world.call(role, "GET", f"{ADMIN_CATALOG}/imports", tenant=world.b)) == [single], role
        if role in ("reviewer", "tenant_admin"):
            assert single["summary"] == {name: counts.get(name, []) for name in summary} and single["error_details"] == {}
            assert strings_of(SLUG_A, str(single)) == set()
        else:
            assert (single["summary"], single["error_details"]) == (summary, {"row": SLUG_A}), role


def test_an_import_summary_of_another_shape_shows_no_rows(world: World):  # noqa: F811
    summary = {"valid_rows": 1, "status": {"rows": [SLUG_A]}, "summary": [SLUG_A], "note": SLUG_A, "created_by": "someone"}
    add_rows(world, PricingImportBatch(
        import_batch_id="pib_1", source_file_name="prices.yaml", source_file_hash="0" * 64, import_mode="apply", status="applied",
        summary=summary, error_details={}))
    seen = expect(world.call("reviewer", "GET", f"{ADMIN_CATALOG}/imports/pib_1", tenant=world.b))["summary"]
    assert seen == {"valid_rows": 1, "status": [], "summary": [], "note": [], "created_by": "someone"}


def test_savings_are_measured_against_the_prices_of_the_own_tenant(world: World):  # noqa: F811
    """A saving is the standard price minus the paid one, so it must not follow the price of another tenant."""
    add_price(world, "price_default", unit_price=Decimal("3"))
    for tenant in (world.a, world.b):
        world.create(
            "cost_event", tenant, provider="openai", model_name="m-1", unit_price=Decimal("1"), quantity=Decimal("1"),
            pricing_snapshot={"token_type": "cached_input"})

    def saving(tenant: Tenant) -> Decimal:
        return Decimal(expect(world.call("viewer", "GET", f"/v1/cost/tenants/{tenant.tenant_id}", tenant=tenant))["cache_savings"])

    assert (saving(world.a), saving(world.b)) == (2, 2)
    newer = datetime.now(timezone.utc) + timedelta(days=1)  # the newest row counts
    add_price(world, f"price_{SLUG_A}_contract", unit_price=Decimal("2.5"), scope_type="contract", scope_id=world.a.tenant_id,
              created_at=newer)
    assert (saving(world.a), saving(world.b)) == (Decimal("1.5"), 2)

    # a run ID used by both tenants: a platform read measures each cost against the prices of its own tenant
    for tenant in (world.a, world.b):
        world.create(
            "cost_event", tenant, run_id="run_shared", provider="openai", model_name="m-1", unit_price=Decimal("1"),
            quantity=Decimal("1"), pricing_snapshot={"token_type": "cached_input"})
    shared = expect(world.call("admin", "GET", "/v1/cost/runs/run_shared"))
    assert Decimal(shared["cache_savings"]) == Decimal("3.5")


# --- which price an explicit pricing_id may name ------------------------------------------------------------------------

USAGE = {"provider": "openai", "resource_type": "model", "model_name": "m-1", "usage_unit": "input_tokens", "quantity": "1000000",
         "input_tokens": 1000000}
OWN_COLUMNS = {"id", "usage_id", "cost_id", "usage_event_id", "violation_id", "pricing_id", "created_at"}  # differ per event


def record(world: World, tenant: Tenant, pricing_id: str, **fields: Any) -> dict[str, dict[str, Any]]:  # noqa: F811
    """Record one usage event; every row it stored, by table, without the columns that differ between two equal events."""
    before = world.snapshot()
    body = {**USAGE, "tenant_id": tenant.tenant_id, "pricing_id": pricing_id, **fields}
    answer = expect(world.call("operator", "POST", "/v1/usage-events", tenant=tenant, json=body))
    if pricing_id:
        assert answer["pricing_id"] == pricing_id  # stored as sent, whether or not it was used
    result = {}
    for table, change in world.diff(before).items():
        assert change.kinds == "+" and len(change.added) == 1, table
        result[table] = {name: value for name, value in next(iter(change.added.values())).items() if name not in OWN_COLUMNS}
    return result


@pytest.mark.parametrize("fallback", [True, False], ids=["with a shared price", "without a price"])
def test_another_tenants_price_is_not_applied(world: World, fallback):  # noqa: F811
    prices(world)
    # The rows of ``prices`` are for model m-1; the usage is for another one, so only ``fallback`` can match it.
    if fallback:
        add_price(world, "price_other_model", model_name="m-2", unit_price=Decimal("3"))
    unknown = record(world, world.a, "price_unknown", model_name="m-2")
    cost = unknown[CostEvent.__tablename__]
    assert (cost["pricing_catalog_id"], cost["actual_cost"]) == (("price_other_model", 3) if fallback else ("", 0))
    assert (BudgetViolation.__tablename__ in unknown) is not fallback
    for kind in ("override", "contract", "flagged", "labelled"):
        assert record(world, world.a, f"price_{SLUG_B}_{kind}", model_name="m-2") == unknown, kind


APPLIED_BY_ID = (
    f"price_{SLUG_A}_override", f"price_{SLUG_A}_contract", f"price_{SLUG_A}_flagged", f"price_{SLUG_A}_labelled",
    "price_default", "price_manual", "price_unscoped_override", "price_unscoped_contract",
)


def test_an_own_or_shared_price_is_applied_as_before(world: World):  # noqa: F811
    """Also for a model the row does not name: an explicit ID is not matched against the usage."""
    prices(world)
    amounts = {pricing_id: number for number, pricing_id in enumerate(APPLIED_BY_ID, start=2)}

    async def reprice() -> None:
        async with world.session_factory() as session:
            for row in (await session.scalars(select(PricingCatalog).where(PricingCatalog.pricing_id.in_(amounts)))).all():
                row.unit_price = Decimal(amounts[row.pricing_id])
            await session.commit()

    asyncio.run(reprice())
    for pricing_id, amount in amounts.items():
        for model_name in ("m-1", "m-2"):
            cost = record(world, world.a, pricing_id, model_name=model_name)[CostEvent.__tablename__]
            assert (cost["pricing_catalog_id"], cost["unit_price"], cost["actual_cost"]) == (pricing_id, amount, amount)


def test_a_lookup_without_an_explicit_price_is_unchanged(world: World):  # noqa: F811
    """Most specific first: the tenant's override, then its contract, then the shared price."""
    order = (("price_default", 1, {}), (f"price_{SLUG_A}_contract", 2, {"scope_type": "contract", "scope_id": world.a.tenant_id}),
             (f"price_{SLUG_A}_override", 3, {"scope_type": "tenant_override", "scope_id": world.a.tenant_id}))
    add_price(world, f"price_{SLUG_B}_override", unit_price=Decimal("9"), scope_type="tenant_override", scope_id=world.b.tenant_id)
    for pricing_id, price, columns in order:
        add_price(world, pricing_id, unit_price=Decimal(price), **columns)
        cost = record(world, world.a, "")[CostEvent.__tablename__]
        assert (cost["pricing_catalog_id"], cost["actual_cost"]) == (pricing_id, price)
        assert world.rows(UsageEvent)[-1].pricing_id == pricing_id


def test_an_organisation_contract_is_found_by_the_lookup_not_by_its_id(world: World):  # noqa: F811
    """``org_id`` is a label of the usage event, so an explicit ID is not accepted on its word; the lookup is unchanged."""
    add_price(world, "price_org", unit_price=Decimal("5"), scope_type="contract", scope_id="org-1")
    matching = record(world, world.a, "price_org", org_id="org-1")[CostEvent.__tablename__]
    assert (matching["pricing_catalog_id"], matching["actual_cost"]) == ("price_org", 5)
    other_model = record(world, world.a, "price_org", org_id="org-1", model_name="m-2")[CostEvent.__tablename__]
    assert (other_model["pricing_catalog_id"], other_model["actual_cost"]) == ("", 0)
