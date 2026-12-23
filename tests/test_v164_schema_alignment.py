"""v1.6.4 P1: the models and the migrations describe the same schema (D1-D6).

SQLite part (always runs): every model module is loaded by ``migrations/env.py``; the migration's downgrade guards
cover every column it widens; amounts and unit prices the columns cannot hold are refused with 422 by the API, the
Dashboard forms and the pricing import (D5).

Postgres part (``@pytest.mark.postgres``, needs RH_TEST_POSTGRES_DSN, see tests/postgres_helpers.py): ``alembic check``
is clean after ``upgrade head``; boundary values are stored and read back exactly; re-importing a 9-12 decimal price
changes nothing; a 25 billion JPY budget is enforced; downgrade refuses rows that the old types cannot hold.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import pkgutil
import re
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select

import app.models
from app.models.base import Base
from app.models.finops import BudgetPolicy, PricingCatalog, PricingChangeLog
from app.services.finops.core import (
    NUMERIC_INTEGER_DIGITS,
    NUMERIC_SCALE,
    FinOpsValueOutOfRange,
    check_amount,
    check_unit_price,
    unit_price_in_range,
)
from app.services.pricing_import import PricingSeed, apply_pricing_seed, load_pricing_seed, validate_pricing_seed
from tests import postgres_helpers as pg

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "versions" / "202612050001_align_finops_schema_with_models.py"
SEED = "app/seeds/model_pricing_seed.yaml"


# --- D1: env.py loads every model ---------------------------------------------------------------------------------


def _declared_tables() -> set[str]:
    tables: set[str] = set()
    for path in (ROOT / "app" / "models").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Assign) and any(getattr(t, "id", "") == "__tablename__" for t in node.targets):
                tables.add(node.value.value)
    return tables


def test_env_py_imports_every_model_module_instead_of_a_hand_written_list():
    source = (ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    assert "pkgutil.iter_modules(app.models.__path__)" in source
    hand_written = re.findall(r"^from app\.models\.(\w+) import", source, flags=re.MULTILINE)
    assert hand_written == ["base"], f"env.py imports model modules by hand again: {hand_written}"


def test_loading_every_model_module_registers_every_declared_table():
    for module in pkgutil.iter_modules(app.models.__path__):
        importlib.import_module(f"app.models.{module.name}")
    declared = _declared_tables()
    assert "governance_events" in declared  # the table the old list missed
    assert declared <= set(Base.metadata.tables), declared - set(Base.metadata.tables)


# --- D2-D4: the migration -----------------------------------------------------------------------------------------


def _migration_module():
    spec = importlib.util.spec_from_file_location("v164_align_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_widens_to_the_model_types_and_guards_every_widened_table():
    module = _migration_module()
    assert module.down_revision == "202611180002"
    assert set(module._DOWNGRADE_GUARDS) == set(module._CHANGES)
    for table, changes in module._CHANGES.items():
        model_table = Base.metadata.tables[table]
        for column, _old, new in changes:
            assert column in module._DOWNGRADE_GUARDS[table], (table, column)
            compiled = str(model_table.c[column].type).replace(" ", "")
            assert compiled == new.replace(" ", ""), (table, column, compiled, new)


def test_only_the_used_finops_index_is_declared_beyond_the_existing_ones():
    """D3: of the 47 indexes the models declared but Postgres lacked, only resolution_status is kept."""
    violations = Base.metadata.tables["budget_violations"]
    indexed = {column.name for column in violations.columns if column.index}
    assert "resolution_status" in indexed
    for table, column in (("usage_events", "environment"), ("cost_events", "user_id"), ("budget_policies", "provider")):
        assert not Base.metadata.tables[table].c[column].index, (table, column)



def _ci_job(name: str) -> dict:
    import yaml

    return yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"][name]


def test_ci_runs_alembic_check_after_both_upgrades_in_the_migrations_job():
    runs = [step.get("run", "") for step in _ci_job("migrations")["steps"]]
    upgrades = [index for index, run in enumerate(runs) if run == "alembic upgrade head"]
    assert len(upgrades) == 2
    for index in upgrades:
        assert runs[index + 1] == "alembic check", runs


def test_ci_runs_the_postgres_tests_and_fails_when_they_are_skipped():
    job = _ci_job("test")
    assert job["services"]["postgres"]["image"].startswith("postgres:16")
    step = next(step for step in job["steps"] if step.get("name") == "Postgres tests")
    assert step["run"].startswith("pytest -m postgres")
    assert step["env"]["RH_REQUIRE_POSTGRES_TESTS"] == "1"
    assert step["env"]["RH_TEST_POSTGRES_DSN"].startswith("postgresql+asyncpg://")
    assert "POSTGRES_DSN" not in job.get("env", {}), "the other tests must not read the CI database"


def test_release_gate_runs_alembic_check_after_the_migration():
    from scripts import release_gate

    keys = [step.key for step in release_gate.STEPS]
    assert keys.index("alembic_check") == keys.index("alembic_current") + 1
    step = {item.key: item for item in release_gate.STEPS}["alembic_check"]
    assert step.group == "docker" and step.cmd[-2:] == ("alembic", "check")
    assert release_gate.extract_facts(step, "INFO ...\nNo new upgrade operations detected.\n") == {"result": "clean"}
    assert release_gate.extract_facts(step, "FAILED: New upgrade operations detected") == {"result": "differences"}


def test_postgres_marker_is_skipped_without_a_dsn_and_required_in_ci(monkeypatch):
    monkeypatch.delenv(pg.DSN_ENV, raising=False)
    monkeypatch.delenv(pg.REQUIRE_ENV, raising=False)
    assert pg.postgres_dsn() == "" and not pg.postgres_required()
    monkeypatch.setenv(pg.REQUIRE_ENV, "1")
    assert pg.postgres_required()

# --- D5: range checks ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, fits",
    [
        ("0.0000000375", True),
        ("0." + "0" * 11 + "1", True),  # 12 decimal places
        ("0." + "0" * 12 + "1", False),  # 13 decimal places
        ("1.5000000000000000", True),  # trailing zeros do not count
        ("999999999999.5", True),
        ("1000000000000", False),
        ("-1000000000000", False),
        ("NaN", False),
    ],
)
def test_unit_price_range_matches_numeric_24_12(value, fits):
    assert (NUMERIC_INTEGER_DIGITS, NUMERIC_SCALE) == (12, 12)
    assert unit_price_in_range(value) is fits


def test_check_helpers_raise_the_documented_codes():
    with pytest.raises(FinOpsValueOutOfRange) as price:
        check_unit_price("0.0000000000001")
    assert (price.value.code, price.value.field) == ("unit_price_out_of_range", "unit_price")
    with pytest.raises(FinOpsValueOutOfRange) as amount:
        check_amount(Decimal("1e12"), "hard_limit_amount")
    assert (amount.value.code, amount.value.field) == ("amount_out_of_range", "hard_limit_amount")
    check_amount("25000000000.123456789", "limit_amount")  # rounded to 8 places on write, so only digits count
    check_amount(None, "soft_limit_amount")



@pytest.mark.parametrize("value", ["999999999999.999999995", "999999999999.999999999", "-999999999999.999999999"])
def test_an_amount_that_rounds_to_thirteen_integer_digits_is_refused(value):
    """Code review finding 3: the writer rounds to 8 places, so the rounded value must fit too."""
    with pytest.raises(FinOpsValueOutOfRange):
        check_amount(value, "hard_limit_amount")
    check_amount("999999999999.99999999", "hard_limit_amount")  # already 8 places: the largest amount that fits


def _budget(**amounts):
    return {"name": "Large JPY budget", "tenant_id": "default", "scope_type": "tenant", "scope_id": "default",
            "period": "monthly", "currency": "JPY", **amounts}


def _count(session_factory, model) -> int:
    async def run():
        async with session_factory() as session:
            return await session.scalar(select(func.count()).select_from(model))

    return asyncio.run(run())


def test_api_refuses_budget_amounts_with_more_than_12_integer_digits(client, session_factory):
    ok = client.post("/v1/budgets", json=_budget(hard_limit_amount="25000000000"))
    assert ok.status_code == 200, ok.text
    assert Decimal(ok.json()["hard_limit_amount"]) == Decimal("25000000000")
    before = _count(session_factory, BudgetPolicy)
    for field in ("hard_limit_amount", "soft_limit_amount", "limit_amount"):
        refused = client.post("/v1/budgets", json=_budget(**{field: "1000000000000"}))
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == "amount_out_of_range"
        assert refused.json()["error"]["details"] == {"field": field}
    budget_id = ok.json()["budget_id"]
    patched = client.patch(f"/v1/budgets/{budget_id}", json={"hard_limit_amount": "1000000000000"})
    assert patched.status_code == 422 and patched.json()["error"]["code"] == "amount_out_of_range"
    assert _count(session_factory, BudgetPolicy) == before
    assert Decimal(client.get(f"/v1/budgets/{budget_id}").json()["hard_limit_amount"]) == Decimal("25000000000")


def _price(unit_price: str, **extra):
    return {"provider": "internal", "resource_type": "model", "model_name": "v164-range", "token_type": "input",
            "price_unit": "per_1m_tokens", "unit_price": unit_price, "currency": "USD", "scope_type": "system_default",
            **extra}


def test_api_refuses_unit_prices_beyond_12_decimal_places(client, session_factory):
    ok = client.post("/v1/pricing", json=_price("0.000000000375"))
    assert ok.status_code == 200, ok.text
    assert Decimal(ok.json()["unit_price"]) == Decimal("0.000000000375")
    before = _count(session_factory, PricingCatalog)
    refused = client.post("/v1/pricing", json=_price("0.0000000000001"))
    assert refused.status_code == 422
    assert refused.json()["error"] == {
        "code": "unit_price_out_of_range",
        "message": "unit_price must have at most 12 integer digits and 12 decimal places.",
        "details": {"field": "unit_price"},
    }
    cache = client.post("/v1/pricing", json=_price("1", cache_storage_unit_price="1000000000000"))
    assert cache.status_code == 422 and cache.json()["error"]["details"] == {"field": "cache_storage_unit_price"}
    patched = client.patch(f"/v1/pricing/{ok.json()['pricing_id']}", json={"unit_price": "0.0000000000001"})
    assert patched.status_code == 422 and patched.json()["error"]["code"] == "unit_price_out_of_range"
    assert _count(session_factory, PricingCatalog) == before


def test_dashboard_budget_form_shows_the_range_error_and_creates_nothing(client, session_factory):
    form = {"name": "Too large", "tenant_id": "default", "hard_limit_amount": "1000000000000", "currency": "JPY"}
    response = client.post("/dashboard/admin/finops/budgets", data=form, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard/admin/finops/budgets?error=amount_out_of_range"
    assert _count(session_factory, BudgetPolicy) == 0
    page = client.get(response.headers["location"])
    assert 'data-testid="budget-form-error"' in page.text and "amount_out_of_range" in page.text
    # Only known codes are echoed back.
    other = client.get("/dashboard/admin/finops/budgets?error=<script>alert(1)</script>")
    assert 'data-testid="budget-form-error"' not in other.text and "alert(1)" not in other.text


def test_dashboard_pricing_edit_shows_the_range_error_and_keeps_the_price(client):
    created = client.post("/v1/pricing", json=_price("0.5")).json()
    pricing_id = created["pricing_id"]
    response = client.post(
        f"/dashboard/admin/finops/pricing/{pricing_id}/edit",
        data={"unit_price": "0.0000000000001", "currency": "USD", "is_active": "on"},
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/dashboard/admin/finops/pricing/{pricing_id}?error=unit_price_out_of_range"
    page = client.get(response.headers["location"])
    assert 'data-testid="pricing-form-error"' in page.text
    prices = {item["pricing_id"]: item for item in client.get("/v1/pricing").json()}
    assert Decimal(prices[pricing_id]["unit_price"]) == Decimal("0.5") and prices[pricing_id]["is_active"]


def _seed_with_prices(*prices: str) -> PricingSeed:
    seed = load_pricing_seed(SEED)
    template = dict(seed.pricing_items[0])
    items = [{**template, "model_name": f"v164-model-{index}", "unit_price": price} for index, price in enumerate(prices)]
    return PricingSeed(
        schema_version=seed.schema_version, checked_at=seed.checked_at, base_currency=seed.base_currency,
        import_policy=dict(seed.import_policy), source_documents=list(seed.source_documents), pricing_items=items,
        source_file_name="v164.yaml", source_file_hash="v164",
    )


def test_pricing_import_reports_each_out_of_range_row_and_writes_nothing(session_factory):
    seed = _seed_with_prices("0.000000000375", "0.0000000000001", "1000000000000")
    report = validate_pricing_seed(seed)
    out_of_range = [row for row in report.invalid_rows if row["reason"] == "unit_price_out_of_range"]
    assert [(row["row"], row["field"]) for row in out_of_range] == [(1, "unit_price"), (2, "unit_price")]

    async def apply():
        async with session_factory() as session:
            return await apply_pricing_seed(session, seed, created_by="pytest")

    assert asyncio.run(apply()).status == "failed"
    assert _count(session_factory, PricingCatalog) == 0


# --- Postgres (D6) ------------------------------------------------------------------------------------------------

BOUNDARY = {
    ("budget_policies", "limit_amount"): Decimal("25000000000.5"),
    ("budget_violations", "actual_amount"): Decimal("25000000000.5"),
    ("pricing_catalog", "unit_price"): Decimal("0.0000000375"),
    ("usage_events", "quantity"): Decimal("123456789012.12345678"),
}


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v164_schema") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        yield dsn


def _pg_session(dsn):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(dsn)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.postgres
def test_postgres_alembic_check_is_clean_after_upgrade(migrated_dsn):
    pg.alembic(migrated_dsn, "check")  # raises AutogenerateDiffsDetected on any difference


@pytest.mark.postgres
def test_postgres_column_types_hold_the_boundary_values(migrated_dsn):
    for (table, column), value in BOUNDARY.items():
        stored = pg.run_async(lambda t=table, c=column, v=value: pg.scalar(migrated_dsn, f"SELECT $1::{_pg_type(t, c)}", v))
        assert stored == value, (table, column, stored)


def _pg_type(table: str, column: str) -> str:
    async def query():
        return await pg.scalar(
            pg_dsn_holder["dsn"],
            "SELECT format_type(atttypid, atttypmod) FROM pg_attribute WHERE attrelid = $1::regclass AND attname = $2",
            table, column,
        )

    return pg.run_async(query)


pg_dsn_holder: dict[str, str] = {}


@pytest.fixture(autouse=True)
def _remember_dsn(request):
    if "migrated_dsn" in request.fixturenames:
        pg_dsn_holder["dsn"] = request.getfixturevalue("migrated_dsn")
    yield


@pytest.mark.postgres
def test_postgres_reimporting_a_twelve_decimal_price_changes_nothing(migrated_dsn):
    seed = _seed_with_prices("0.0000000375", "0.000000000123")

    async def scenario():
        engine, factory = _pg_session(migrated_dsn)
        try:
            async with factory() as session:
                first = await apply_pricing_seed(session, seed, created_by="pytest")
            async with factory() as session:
                logs = await session.scalar(select(func.count()).select_from(PricingChangeLog))
                second = await apply_pricing_seed(session, seed, created_by="pytest")
            async with factory() as session:
                logs_after = await session.scalar(select(func.count()).select_from(PricingChangeLog))
                stored = await session.scalar(select(PricingCatalog.unit_price).where(PricingCatalog.model_name == "v164-model-1"))
            return first, second, logs, logs_after, stored
        finally:
            await engine.dispose()

    first, second, logs, logs_after, stored = pg.run_async(scenario)
    assert first.status == second.status == "applied"
    assert logs_after == logs, "the second import of the same prices wrote change logs"
    assert stored == Decimal("0.000000000123")


@pytest.mark.postgres
def test_postgres_enforces_a_25_billion_jpy_budget(migrated_dsn, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("FINOPS_BASE_CURRENCY", "JPY")  # no FX conversion: the limit itself is 25 billion
    monkeypatch.setenv("FINOPS_FX_RATES", '{"JPY": "1", "USD": "150"}')
    get_settings.cache_clear()
    from app.models.agent_run import AgentRun
    from app.models.finops import BudgetViolation, CostEvent
    from app.schemas.finops import BudgetPolicyCreateRequest
    from app.services.finops import create_budget_policy
    from app.services.finops.budget_enforcement import evaluate_budget_policies

    async def scenario():
        engine, factory = _pg_session(migrated_dsn)
        try:
            async with factory() as session:
                await create_budget_policy(session, BudgetPolicyCreateRequest(
                    name="25B JPY", tenant_id="t-jpy", scope_type="tenant", scope_id="t-jpy", period="monthly",
                    hard_limit_amount="25000000000", currency="JPY", base_currency="JPY",
                    actions_on_hard_limit=["record_violation"], include_dev_environment=True,
                ))
                run = AgentRun(run_id="run_v164_jpy", tenant_id="t-jpy", user_id="u", task_type="analysis", prompt="p",
                               goal="g", status="completed", decision_reason="", request_payload={})
                session.add(run)
                session.add(CostEvent(cost_id="cost_v164_jpy", usage_event_id="usage_v164_jpy", tenant_id="t-jpy",
                                      run_id=run.run_id, resource_type="model", cost_type="actual", currency="JPY",
                                      base_currency="JPY", estimated_cost=Decimal("30000000000.5"),
                                      actual_cost=Decimal("30000000000.5"), base_currency_cost=Decimal("30000000000.5"),
                                      net_cost=Decimal("30000000000.5"), gross_cost=Decimal("30000000000.5")))
                await session.commit()
                await evaluate_budget_policies(session, run=run)
                await session.commit()
            async with factory() as session:
                return list((await session.scalars(select(BudgetViolation).where(BudgetViolation.tenant_id == "t-jpy"))).all())
        finally:
            await engine.dispose()

    violations = pg.run_async(scenario)
    get_settings.cache_clear()
    assert violations, "no violation was recorded for a cost above the 25 billion JPY limit"
    assert violations[0].limit_amount == Decimal("25000000000")
    assert violations[0].actual_amount >= Decimal("30000000000.5")  # stored above 10^10 without overflow


@pytest.mark.postgres
def test_postgres_downgrade_refuses_rows_the_old_types_cannot_hold():
    with pg.scratch_database("rh_v164_downgrade") as dsn:
        pg.alembic(dsn, "upgrade", "202612050001")  # not head: v1.6.6 adds a revision
        async def insert():
            engine, factory = _pg_session(dsn)
            try:
                async with factory() as session:
                    session.add(BudgetPolicy(budget_id="budget_v164_big", policy_name="big", currency="JPY",
                                             limit_amount=Decimal("25000000000.5")))
                    await session.commit()
            finally:
                await engine.dispose()

        pg.run_async(insert)
        with pytest.raises(RuntimeError, match="downgrade_refused: 1 row"):
            pg.alembic(dsn, "downgrade", "-1")
        assert pg.run_async(lambda: pg.scalar(dsn, "SELECT version_num FROM alembic_version")) == "202612050001"
        pg.run_async(lambda: pg.execute(dsn, "DELETE FROM budget_policies"))
        pg.alembic(dsn, "downgrade", "-1")
        assert pg.run_async(lambda: pg.scalar(dsn, "SELECT version_num FROM alembic_version")) == "202611180002"
        pg.alembic(dsn, "upgrade", "head")
        pg.alembic(dsn, "check")


@pytest.mark.postgres
def test_postgres_downgrade_refuses_an_amount_it_would_round():
    """Code review finding 7: a value with more decimal places than the old type would be rounded; downgrade refuses."""
    with pg.scratch_database("rh_v164_downgrade_scale") as dsn:
        pg.alembic(dsn, "upgrade", "202612050001")  # not head: v1.6.6 adds a revision

        async def insert():
            engine, factory = _pg_session(dsn)
            try:
                async with factory() as session:
                    session.add(BudgetPolicy(budget_id="budget_v164_scale", policy_name="scale", currency="USD",
                                             limit_amount=Decimal("1.123456789")))
                    await session.commit()
            finally:
                await engine.dispose()

        pg.run_async(insert)
        with pytest.raises(RuntimeError, match="downgrade_refused: 1 row"):
            pg.alembic(dsn, "downgrade", "-1")
        assert pg.run_async(lambda: pg.scalar(dsn, "SELECT version_num FROM alembic_version")) == "202612050001"


def test_budget_patch_from_another_tenant_is_refused_before_anything_is_written(client, session_factory, monkeypatch):
    """Found during P1: PATCH /v1/budgets/{id} committed the change and only then answered 403 for another tenant."""
    from app.core.config import get_settings
    from tests.auth_helpers import seed_db_api_key

    budget = client.post("/v1/budgets", json={**_budget(hard_limit_amount="100"), "tenant_id": "t-owner"}).json()
    seed_db_api_key(session_factory, "rh-v164-other-finops", tenant_id="t-other", role="finops_admin")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    refused = client.patch(f"/v1/budgets/{budget['budget_id']}", json={"hard_limit_amount": "1"},
                           headers={"X-API-Key": "rh-v164-other-finops"})
    assert refused.status_code == 403, refused.text
    monkeypatch.setenv("AUTH_ENABLED", "false")
    get_settings.cache_clear()
    assert Decimal(client.get(f"/v1/budgets/{budget['budget_id']}").json()["hard_limit_amount"]) == Decimal("100")
