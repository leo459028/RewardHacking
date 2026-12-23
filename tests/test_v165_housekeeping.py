"""v1.6.5 P1 housekeeping (plan D4-D8).

D4 FinOps JSON decimals go through ``format_decimal_plain`` (no trailing zeros, never ``0E-8``); D5 the tenants,
API key, incident and governance endpoints moved out of the frozen ``app/api/routes.py`` with the same OpenAPI
shape; D6 Stage 1 runs the secret scan before pytest; D7 the ledger's 8-place unit price rounding is pinned; D8 the
read-only ``audit-scope`` CLI and the ``platform_api_keys`` Operations check.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.decimals import format_decimal_plain
from app.jobs import api_keys as api_keys_cli
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.schemas.finops import PricingCatalogRecord, SerializedDecimal
from app.services import api_key_provenance as provenance
from app.services import operations
from app.services.auth import hash_api_key
from app.services.finops.core import _money, _quantity
from tests.openapi_contract import route_owners

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import phase_check  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# D4 decimals
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("1234.567890120000"), "1234.56789012"),
        (Decimal("0E-8"), "0"),
        (Decimal("0.000000000000"), "0"),
        (Decimal("-0.00"), "0"),
        (Decimal("100.0"), "100"),
        (Decimal("10"), "10"),
        (Decimal("1E+3"), "1000"),
        (Decimal("0.000000000375"), "0.000000000375"),
        ("2.50", "2.5"),
        (None, ""),
    ],
)
def test_format_decimal_plain(value, expected):
    assert format_decimal_plain(value) == expected


def test_finops_core_re_exports_the_shared_formatter():
    from app.services import finops
    from app.services.finops import core

    assert core.format_decimal_plain is format_decimal_plain
    assert finops.format_decimal_plain is format_decimal_plain


def test_serialized_decimal_drops_trailing_zeros_and_keeps_the_value():
    class Model(BaseModel):
        amount: SerializedDecimal

    for raw in ("1234.567890120000", "0E-8", "0.000000010000", "12"):
        dumped = Model(amount=Decimal(raw)).model_dump(mode="json")["amount"]
        assert isinstance(dumped, str) and "E" not in dumped
        assert Decimal(dumped) == Decimal(raw)
        assert dumped == format_decimal_plain(Decimal(raw))
    # python mode keeps the Decimal itself
    assert Model(amount=Decimal("1.50")).model_dump()["amount"] == Decimal("1.50")


def test_pricing_record_json_has_no_trailing_zeros():
    fields = {
        "provider": "internal",
        "resource_type": "model",
        "price_unit": "per_1m_tokens",
        "unit_price": Decimal("1234.567890120000"),
        "discount_rate": Decimal("0E-12"),
        "multiplier": Decimal("1.000000000000"),
        "pricing_id": "price_x",
    }
    known = {name: value for name, value in fields.items() if name in PricingCatalogRecord.model_fields}
    record = PricingCatalogRecord.model_construct(**known)
    dumped = json.loads(record.model_dump_json())
    assert dumped["unit_price"] == "1234.56789012"
    assert dumped["discount_rate"] == "0"
    assert dumped["multiplier"] == "1"


def test_pricing_api_returns_plain_decimals(client):
    payload = {"provider": "internal", "resource_type": "model", "model_name": "v165-plain", "token_type": "input",
               "price_unit": "per_1m_tokens", "unit_price": "1234.56789012", "currency": "USD",
               "scope_type": "system_default"}
    created = client.post("/v1/pricing", json=payload)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["unit_price"] == "1234.56789012"
    assert body["discount_rate"] == "0" and body["multiplier"] == "1"
    listed = {item["pricing_id"]: item for item in client.get("/v1/pricing").json()}
    assert listed[body["pricing_id"]]["unit_price"] == "1234.56789012"
    assert "0E-" not in json.dumps(listed[body["pricing_id"]])


# ---------------------------------------------------------------------------
# D5 router split
# ---------------------------------------------------------------------------

MOVED = {
    ("/v1/tenants", "GET"): "app.api.routers.tenants",
    ("/v1/tenants", "POST"): "app.api.routers.tenants",
    ("/v1/tenants/{tenant_id}", "PATCH"): "app.api.routers.tenants",
    ("/v1/tenants/{tenant_id}/api-keys", "GET"): "app.api.routers.tenants",
    ("/v1/tenants/{tenant_id}/api-keys", "POST"): "app.api.routers.tenants",
    ("/v1/tenants/{tenant_id}/api-keys/{key_id}/revoke", "POST"): "app.api.routers.tenants",
    ("/v1/incidents", "GET"): "app.api.routers.incidents",
    ("/v1/runs/{run_id}/incidents", "GET"): "app.api.routers.incidents",
    ("/v1/governance/events", "GET"): "app.api.routers.governance",
    ("/v1/governance/summary", "GET"): "app.api.routers.governance",
    # v1.6.6 D4a
    ("/v1/approvals", "GET"): "app.api.routers.approvals",
    ("/v1/approvals/{run_id}/decision", "POST"): "app.api.routers.approvals",
    ("/v1/approvals/expire-stale", "POST"): "app.api.routers.approvals",
    ("/v1/worker/dlq", "GET"): "app.api.routers.worker",
    ("/v1/worker/dlq/{run_id}/requeue", "POST"): "app.api.routers.worker",
    ("/v1/worker/dlq/{run_id}/resolve", "POST"): "app.api.routers.worker",
    ("/v1/runs", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/execution-plan", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/trace", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/replay-bundle", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/checkpoints", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/resume", "POST"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/worker-attempts", "GET"): "app.api.routers.runs",
    ("/v1/runs/{run_id}/tool-executions", "GET"): "app.api.routers.runs",
    ("/v1/metrics", "GET"): "app.api.routers.monitoring",
    ("/v1/dashboard/summary", "GET"): "app.api.routers.monitoring",
}


def test_moved_endpoints_are_served_by_their_domain_routers():
    from app.main import app

    owners = route_owners(app)
    assert {key: owners.get(key) for key in MOVED} == MOVED


def test_frozen_routes_module_no_longer_declares_the_moved_paths():
    source = (ROOT / "app/api/routes.py").read_text(encoding="utf-8")
    for path in ('"/tenants', '"/incidents"', '"/runs/{run_id}/incidents"', '"/governance/'):
        assert f"@router.get({path}" not in source and f"@router.post({path}" not in source
        assert f"@router.patch({path}" not in source
    assert len(source.splitlines()) < 1400  # was 1615 before v1.6.5; routes.py only shrinks


def test_moved_endpoints_keep_the_agent_tag_and_their_role_checks():
    from app.main import app

    spec = app.openapi()
    for (path, method), _module in MOVED.items():
        operation = spec["paths"][path[len(""):]][method.lower()]
        assert operation["tags"] == ["agent"], (path, method)
    for name in ("tenants", "incidents", "governance"):
        source = (ROOT / f"app/api/routers/{name}.py").read_text(encoding="utf-8")
        assert source.count("@router.") == source.count("require_role(auth_context")


def test_moved_endpoints_still_answer(client):
    created = client.post("/v1/tenants", json={"tenant_id": "v165-split", "display_name": "split"})
    assert created.status_code == 200, created.text
    assert any(item["tenant_id"] == "v165-split" for item in client.get("/v1/tenants").json())
    key = client.post("/v1/tenants/v165-split/api-keys", json={"name": "k", "role": "viewer"})
    assert key.status_code == 200 and key.json()["plaintext_key"]
    assert client.get("/v1/tenants/v165-split/api-keys").status_code == 200
    assert client.get("/v1/incidents").status_code == 200
    assert client.get("/v1/governance/events", params={"tenant_id": "v165-split"}).status_code == 200
    assert client.get("/v1/governance/summary", params={"tenant_id": "v165-split"}).status_code == 200


# ---------------------------------------------------------------------------
# D6 secret scan in Stage 1
# ---------------------------------------------------------------------------


def test_stage1_runs_the_secret_scan_after_diff_check_and_before_pytest():
    steps = [" ".join(step) for step in phase_check.check_steps(["tests/test_x.py"], full=False)]
    diff = steps.index("git diff --check")
    scan = next(i for i, step in enumerate(steps) if step.endswith("scripts/security_check.py"))
    pytest_index = next(i for i, step in enumerate(steps) if " -m pytest " in step)
    assert diff < scan < pytest_index
    assert phase_check.check_steps([], full=True)[scan][-1] == "scripts/security_check.py"


def test_stage1_stops_before_pytest_when_the_secret_scan_fails(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd):
        calls.append(cmd)
        return 1 if cmd[-1] == "scripts/security_check.py" else 0

    monkeypatch.setattr(phase_check, "_run", fake_run)
    assert phase_check.run_checks(["tests/test_x.py"], full=False) == 1
    assert calls[-1][-1] == "scripts/security_check.py"
    assert not any("pytest" in " ".join(cmd) for cmd in calls)


def test_stage1_has_no_flag_to_skip_the_secret_scan():
    source = (ROOT / "scripts/phase_check.py").read_text(encoding="utf-8")
    assert "--skip" not in source and "--no-secret" not in source and "--no-scan" not in source


def test_agents_md_and_skill_describe_the_secret_scan():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    stage1 = next(line for line in agents.splitlines() if line.startswith("**Stage 1"))
    assert "the secret scan" in stage1
    skill = (ROOT / ".claude/skills/rh-phase-commit/SKILL.md").read_text(encoding="utf-8")
    assert "scripts/security_check.py" in skill


# ---------------------------------------------------------------------------
# D7 ledger unit price precision (pinned, not changed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unit_price", "charged"),
    [
        ("0.0000112444", "0.00001124"),
        ("0.000000004", "0"),
        ("0.000000005", "0"),  # ROUND_HALF_EVEN
        ("0.000000006", "0.00000001"),
        ("0.000000015", "0.00000002"),
        ("0.123456789012", "0.12345679"),
    ],
)
def test_ledger_rounds_unit_prices_to_8_places(unit_price, charged):
    assert _money(unit_price) == Decimal(charged)


def test_ledger_cost_uses_the_rounded_unit_price():
    quantity = _quantity(1_000_000)
    assert _money(quantity * _money("0.0000112444")) == Decimal("11.24")
    assert _money(quantity * _money("0.000000004")) == Decimal("0")
    # the stored 12-place price would have charged more: the difference is the documented boundary
    assert Decimal("0.0000112444") * quantity - Decimal("11.24") == Decimal("0.0044")


def test_ledger_precision_is_documented():
    text = (ROOT / "docs/finops_core.md").read_text(encoding="utf-8")
    assert "Calculation Precision and JSON Decimals" in text
    assert "0.0000112444" in text and "0.00001124" in text and "0.000000005" in text


# ---------------------------------------------------------------------------
# D8 audit-scope and platform_api_keys
# ---------------------------------------------------------------------------


def _seed(session_factory, keys=(), events=()):
    async def scenario():
        async with session_factory() as session:
            tenants = {k["tenant_id"] for k in keys} | {e["tenant_id"] for e in events} | {"default"}
            for tenant_id in sorted(tenants):
                session.add(Tenant(tenant_id=tenant_id, display_name=tenant_id, status="active"))
            for item in keys:
                session.add(
                    TenantApiKey(
                        key_id=item["key_id"],
                        tenant_id=item["tenant_id"],
                        name=f"name {item['key_id']}",
                        key_prefix="rg_v165ab",
                        key_hash=hash_api_key("plain-" + item["key_id"]),
                        role=item.get("role", "admin"),
                        status=item.get("status", "active"),
                        revoked=item.get("status", "active") != "active",
                        # v1.6.6 D15: a platform key without an expiry is listed too; these tests are about the tenant.
                        expires_at=datetime.now(timezone.utc) + timedelta(days=30),
                    )
                )
            for item in events:
                session.add(
                    GovernanceEvent(
                        tenant_id=item["tenant_id"],
                        user_id=item.get("user_id", ""),
                        event_type=item.get("event_type", "tenant.updated"),
                        decision="updated",
                        reason="v165",
                        details=item.get("details", {}),
                    )
                )
            await session.commit()

    _run(scenario())


def _counts(session_factory):
    async def scenario():
        async with session_factory() as session:
            keys = await session.scalar(select(func.count()).select_from(TenantApiKey))
            events = await session.scalar(select(func.count()).select_from(GovernanceEvent))
            tenants = await session.scalar(select(func.count()).select_from(Tenant))
            return keys, events, tenants

    return _run(scenario())


def _cli(capsys, session_factory, monkeypatch, api_keys: str = "", app_env: str = "test"):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("API_KEYS", api_keys)
    get_settings.cache_clear()
    try:
        code = api_keys_cli.main(["audit-scope"], settings=get_settings(), session_factory=session_factory)
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.strip()]
    assert len(lines) == 1
    return code, json.loads(lines[0]), out


def _platform_check(session_factory) -> operations.OperationsCheck:
    async def scenario():
        async with session_factory() as session:
            return await operations._platform_api_keys_check(session)

    return _run(scenario())


def test_audit_scope_lists_platform_keys_and_writes_nothing(capsys, session_factory, monkeypatch):
    _seed(
        session_factory,
        keys=[
            {"key_id": "key_defadmin", "tenant_id": "default"},
            {"key_id": "key_t1admin", "tenant_id": "t1"},
            {"key_id": "key_t1super", "tenant_id": "t1", "role": "super_admin"},
            {"key_id": "key_t1viewer", "tenant_id": "t1", "role": "viewer"},
            {"key_id": "key_t1tadmin", "tenant_id": "t1", "role": "tenant_admin"},
            {"key_id": "key_revoked", "tenant_id": "t2", "status": "revoked"},
        ],
    )
    before = _counts(session_factory)
    code, payload, out = _cli(capsys, session_factory, monkeypatch)
    assert code == 0 and payload["action"] == "audit-scope"
    listed = {item["key_id"]: item for item in payload["database_keys"]["keys"]}
    assert sorted(listed) == ["key_defadmin", "key_t1admin", "key_t1super"]
    assert listed["key_defadmin"]["outside_default_tenant"] is False
    assert listed["key_t1admin"]["outside_default_tenant"] is True
    assert payload["database_keys"]["count"] == 3
    assert _counts(session_factory) == before
    assert "plain-" not in out and "key_hash" not in out


def test_audit_scope_environment_entries_never_show_the_value(capsys, session_factory, monkeypatch):
    _seed(session_factory)
    raw = "envsecret-aaa:default,envsecret-bbb:t1:viewer,envsecret-ccc:t2:super_admin,broken,envsecret-ddd:t3:admin"
    code, payload, out = _cli(capsys, session_factory, monkeypatch, api_keys=raw)
    assert code == 0
    assert "envsecret" not in out
    env = payload["environment_keys"]
    assert env["accepted"] is True  # APP_ENV=test accepts environment keys
    assert env["entries"] == [
        {"entry": 1, "tenant_id": "default", "role": "admin", "role_omitted": True},
        {"entry": 3, "tenant_id": "t2", "role": "super_admin", "role_omitted": False},
        {"entry": 4, "tenant_id": "t3", "role": "admin", "role_omitted": False},
    ]


def test_env_platform_entries_skip_malformed_items():
    assert provenance.env_platform_key_entries("") == []
    assert provenance.env_platform_key_entries("nokey,:t1:admin,k:") == []
    assert provenance.env_platform_key_entries(" k : t9 ") == [
        {"entry": 1, "tenant_id": "t9", "role": "admin", "role_omitted": True}
    ]


def test_audit_scope_reports_cross_tenant_activity(capsys, session_factory, monkeypatch):
    _seed(
        session_factory,
        keys=[{"key_id": "key_t1admin", "tenant_id": "t1"}, {"key_id": "key_defadmin", "tenant_id": "default"}],
        events=[
            {"tenant_id": "t2", "user_id": "key:key_t1admin", "details": {"actor_key_id": "key_t1admin"}},
            {"tenant_id": "t3", "user_id": "key:key_t1admin", "event_type": "api_key.created"},
            {"tenant_id": "t1", "user_id": "key:key_t1admin", "details": {"actor_key_id": "key_t1admin"}},
            {"tenant_id": "default", "user_id": "key:key_defadmin"},
            {"tenant_id": "t2", "user_id": "key:legacy", "details": {"actor_key_id": "legacy"}},
            {"tenant_id": "t2", "user_id": "user:alice"},
            {"tenant_id": "t2", "user_id": "key:key_unknown"},
        ],
    )
    _code, payload, _out = _cli(capsys, session_factory, monkeypatch)
    activity = payload["cross_tenant_activity"]
    assert activity["count"] == 1
    row = activity["keys"][0]
    assert row["actor_key_id"] == "key_t1admin" and row["actor_tenant_id"] == "t1"
    assert row["event_tenant_ids"] == ["t2", "t3"] and row["event_count"] == 2
    assert row["event_types"] == ["api_key.created", "tenant.updated"]


def test_audit_scope_on_an_empty_database(capsys, session_factory, monkeypatch):
    code, payload, _ = _cli(capsys, session_factory, monkeypatch, app_env="prod")
    assert code == 0
    assert payload["database_keys"]["count"] == 0 and payload["cross_tenant_activity"]["count"] == 0
    assert payload["environment_keys"]["accepted"] is False
    assert "Read-only" in payload["notice"]


def test_audit_scope_has_no_write_arguments():
    parser = api_keys_cli.build_parser()
    args = parser.parse_args(["audit-scope"])
    assert args.command == "audit-scope"
    with pytest.raises(SystemExit):
        parser.parse_args(["audit-scope", "--revoke"])


def test_platform_api_keys_check_warns_outside_default(session_factory):
    _seed(
        session_factory,
        keys=[
            {"key_id": "key_defadmin", "tenant_id": "default"},
            {"key_id": "key_t1admin", "tenant_id": "t1"},
            {"key_id": "key_t2super", "tenant_id": "t2", "role": "super_admin"},
            {"key_id": "key_t1viewer", "tenant_id": "t1", "role": "viewer"},
        ],
    )
    check = _platform_check(session_factory)
    assert check.check_key == "platform_api_keys" and check.status == "warn"
    assert check.metadata["key_ids"] == ["key_t1admin", "key_t2super"]
    assert check.metadata["tenants"] == ["t1", "t2"] and check.metadata["roles"] == ["admin", "super_admin"]
    assert "key_t1admin" in check.detail and "audit-scope" in check.detail


@pytest.mark.parametrize(
    "keys",
    [
        [],
        [{"key_id": "key_defadmin", "tenant_id": "default"}],
        [{"key_id": "key_t1tadmin", "tenant_id": "t1", "role": "tenant_admin"}],
        [{"key_id": "key_t1revoked", "tenant_id": "t1", "status": "revoked"}],
    ],
)
def test_platform_api_keys_check_passes_without_such_keys(session_factory, keys):
    _seed(session_factory, keys=keys)
    check = _platform_check(session_factory)
    assert check.status == "pass" and check.metadata["count"] == 0


def test_platform_api_keys_check_caps_metadata(session_factory):
    _seed(session_factory, keys=[{"key_id": f"key_t{i:03d}", "tenant_id": "t1"} for i in range(55)])
    check = _platform_check(session_factory)
    assert check.metadata["count"] == 55 and len(check.metadata["key_ids"]) == 50
    assert check.metadata["truncated"] is True and "and 45 more" in check.detail


def test_platform_api_keys_check_is_part_of_the_operations_report():
    source = (ROOT / "app/services/operations.py").read_text(encoding="utf-8")
    assert "checks.append(await _platform_api_keys_check(session))" in source


def test_runbook_and_security_describe_audit_scope():
    runbook = (ROOT / "docs/runbook.md").read_text(encoding="utf-8")
    security = (ROOT / "docs/security.md").read_text(encoding="utf-8")
    assert "### 20. Platform-Role API Keys and `audit-scope`" in runbook
    assert "audit-scope" in security and "platform_api_keys" in security
