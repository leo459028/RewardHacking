"""v1.6.4 P3a: flaky tests (D21) and the suite's isolation from a developer's .env (D19)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.models.finops import PricingCatalog, UsageEvent
from app.services.finops import pricing

# --- D21 ------------------------------------------------------------------------------------------------------------


def _usage(created_at: datetime) -> UsageEvent:
    return UsageEvent(
        usage_id="usage_v164_first",
        tenant_id="default",
        run_id="run_v164",
        provider="internal",
        billing_platform="direct_api",
        resource_type="model",
        model_name="deterministic-control-plane",
        usage_unit="input_tokens",
        quantity=Decimal("100"),
        created_at=created_at,
    )


def test_default_prices_apply_to_the_usage_that_seeds_them(session_factory):
    """The first internal usage seeds the built-in prices. They took effect at seeding time, after that usage, whenever
    the seeding crossed a second boundary: tests/test_v153_finops_governance.py (two tests), test_v156 burn rate and
    test_v1511 zero-cost rows then saw an extra missing_pricing_rule violation, about one run in 40."""

    async def scenario():
        async with session_factory() as session:
            usage = _usage(datetime.now(timezone.utc) - timedelta(seconds=5))
            session.add(usage)
            await session.flush()
            found = await pricing._lookup_pricing(session, usage)
            seeded = (await session.scalars(select(PricingCatalog).where(PricingCatalog.is_system_default.is_(True)))).all()
            return found, seeded

    found, seeded = asyncio.run(scenario())
    assert found is not None and found.model_name == "deterministic-control-plane"
    assert seeded and all(row.effective_from.replace(tzinfo=timezone.utc) == pricing.DEFAULT_PRICING_EFFECTIVE_FROM for row in seeded)


def test_mcp_quota_window_clock_can_be_pinned():
    """test_v157_per_mcp_server_fixed_window_quota pins this clock: a minute boundary between its two calls reset the
    fixed window and the second call was allowed."""
    from app.services import mcp_gateway

    assert mcp_gateway._utc_now().tzinfo is timezone.utc
    source = __import__("inspect").getsource(mcp_gateway.check_mcp_server_quotas)
    assert "_utc_now()" in source and "datetime.now" not in source


def test_request_quota_windows_stay_the_same_with_the_pinned_clock(pinned_quota_clock):
    """The tests that expect a refusal within one minute use this fixture; without it each bucket follows the real clock."""
    from pathlib import Path

    from app.services import quota

    assert quota._minute_bucket() == "requests:202612051200" and quota._hour_bucket() == "high_risk:2026120512"
    assert quota._user_minute_bucket("u") == "user:u:requests:202612051200" and quota._tool_minute_bucket("t") == "tool:t:calls:202612051200"
    users = {
        "test_v06_governance.py": "test_request_quota_returns_429_and_records_governance_event",
        "test_v07_governance_center.py": "test_tenant_quota_settings_override_global_limits",
        "test_v156_burn_rate_broker_quotas_portals.py": "test_v156_user_request_quota_and_tool_call_quota_enforcement",
    }
    for file, name in users.items():
        source = (Path(__file__).with_name(file)).read_text(encoding="utf-8")
        assert f'@pytest.mark.usefixtures("pinned_quota_clock")\ndef {name}(' in source, file


# --- D19 ------------------------------------------------------------------------------------------------------------


def test_the_suite_never_reads_a_local_env_file():
    """The application reads .env; the suite does not, so CI (no .env) and a developer's machine see the same values."""
    from app.core.config import Settings
    from tests import conftest

    assert conftest.PRODUCT_ENV_FILE == ".env"
    assert Settings.model_config.get("env_file") is None


def test_every_environment_override_in_conftest_says_why():
    from pathlib import Path

    lines = (Path(__file__).resolve().parent / "conftest.py").read_text(encoding="utf-8").splitlines()
    overrides = [n for n, line in enumerate(lines) if line.startswith("os.environ")]
    assert overrides
    for n in overrides:
        block = lines[max(0, n - 12):n]
        comments = [line for line in block if line.startswith("#")]
        assert any("[default]" in line or "[isolation]" in line for line in comments), lines[n]
