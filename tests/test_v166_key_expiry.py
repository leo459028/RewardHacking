"""v1.6.6 P3a.1: API key expiry, the TTL rules, the one definition of "the key itself is valid" and the migration that
adds ``expires_at`` and ``issued_by_key_id`` (plan D9, D10).

The Postgres part (``@pytest.mark.postgres``) upgrades a database that already holds a key, goes back and up again.
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.jobs import api_keys as api_keys_cli
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_provenance, auth, operations, startup_guard
from app.services.governance_audit import add_governance_event
from tests import postgres_helpers as pg
from tests.auth_helpers import seed_db_api_key

ROOT = Path(__file__).resolve().parents[1]
PREVIOUS_HEAD = "202612050001"
REVISION = "202612230001"
MIGRATION = ROOT / "migrations" / "versions" / f"{REVISION}_api_key_expiry_and_issuer.py"

NOW = datetime(2027, 1, 15, 12, 0, tzinfo=timezone.utc)
SECOND = timedelta(seconds=1)
DAY = timedelta(days=1)
PLATFORM = ["admin", "super_admin"]
NOT_PLATFORM = [role for role in auth.API_KEY_ROLES if role not in PLATFORM]


def _settings(**overrides) -> Settings:
    return Settings(_env_file=None, **overrides)


def _key(key_id: str = "key_t", *, plaintext: str | None = None, tenant_id: str = "default", role: str = "viewer",
         status: str = "active", revoked: bool = False, expires_at: datetime | None = None) -> TenantApiKey:
    plaintext = plaintext or f"rg_{key_id}"
    return TenantApiKey(key_id=key_id, tenant_id=tenant_id, name=key_id, key_prefix=plaintext[:8],
                        key_hash=auth.hash_api_key(plaintext), role=role, status=status, revoked=revoked,
                        expires_at=expires_at)


def _in_session(session_factory, work):
    async def scenario():
        async with session_factory() as session:
            return await work(session)

    return asyncio.run(scenario())


def _add(session_factory, *rows) -> None:
    async def work(session):
        session.add_all(rows)
        await session.commit()

    _in_session(session_factory, work)


def _tenant(tenant_id: str = "default", status: str = "active") -> Tenant:
    return Tenant(tenant_id=tenant_id, display_name=tenant_id, status=status)


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


# --- D10: the key itself is valid (one key) -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("expires_at", "problem"),
    [
        (None, None),
        (NOW + timedelta(microseconds=1), None),
        (NOW, "api_key_expired"),  # expires_at <= now
        (NOW - timedelta(microseconds=1), "api_key_expired"),
        ((NOW + SECOND).replace(tzinfo=None), None),  # no time zone (SQLite): read as UTC
        (NOW.replace(tzinfo=None), "api_key_expired"),
        ((NOW + SECOND).astimezone(timezone(timedelta(hours=8))), None),
        (NOW.astimezone(timezone(timedelta(hours=8))), "api_key_expired"),
    ],
)
def test_expiry_boundary_and_time_zones(expires_at, problem):
    key = _key(expires_at=expires_at)
    assert auth.api_key_problem(key, now=NOW) == problem
    assert auth.is_key_valid(key, now=NOW) is (problem is None)


@pytest.mark.parametrize("expires_at", [None, NOW - DAY, NOW + DAY])
@pytest.mark.parametrize(("status", "revoked"), [("revoked", True), ("active", True), ("revoked", False), ("disabled", False)])
def test_revoked_and_inactive_come_before_expired(status, revoked, expires_at):
    key = _key(status=status, revoked=revoked, expires_at=expires_at)
    assert auth.api_key_problem(key, now=NOW) == "invalid_api_key"
    assert auth.is_key_valid(key, now=NOW) is False


def test_the_check_uses_the_current_time_by_default():
    current = datetime.now(timezone.utc)
    assert auth.is_key_valid(_key(expires_at=current + timedelta(minutes=5))) is True
    assert auth.is_key_valid(_key(expires_at=current - SECOND)) is False


def test_sql_condition_and_instance_check_select_the_same_keys(session_factory):
    ends = {"never": None, "past": NOW - SECOND, "now": NOW, "future": NOW + SECOND}
    keys = [
        _key(f"key_{status}_{revoked}_{label}", status=status, revoked=revoked, expires_at=end)
        for status in ("active", "revoked", "disabled")
        for revoked in (False, True)
        for label, end in ends.items()
    ]
    _add(session_factory, *keys)

    async def work(session):
        by_sql = set(await session.scalars(select(TenantApiKey.key_id).where(auth.valid_api_key_condition(now=NOW))))
        rows = (await session.scalars(select(TenantApiKey))).all()
        shifted = NOW.astimezone(timezone(timedelta(hours=-7)))
        by_sql_shifted = set(
            await session.scalars(select(TenantApiKey.key_id).where(auth.valid_api_key_condition(now=shifted)))
        )
        return by_sql, by_sql_shifted, {row.key_id for row in rows if auth.is_key_valid(row, now=NOW)}

    by_sql, by_sql_shifted, by_instance = _in_session(session_factory, work)
    assert by_sql == by_sql_shifted == by_instance == {"key_active_False_never", "key_active_False_future"}


# --- D10: authentication --------------------------------------------------------------------------------------------


def _get_tenants(client, plaintext: str) -> tuple[int, str | None]:
    response = client.get("/v1/tenants", headers={"X-API-Key": plaintext})
    return response.status_code, (response.json()["error"]["code"] if response.status_code != 200 else None)


def test_authentication_order_revoked_then_expired_then_tenant(client, session_factory, auth_on):
    past, future = datetime.now(timezone.utc) - SECOND, datetime.now(timezone.utc) + DAY
    _add(
        session_factory, _tenant(), _tenant("t-off", "suspended"),
        _key("none", role="admin"),
        _key("future", role="admin", expires_at=future),
        _key("expired", role="admin", expires_at=past),
        _key("revoked", role="admin", status="revoked", revoked=True, expires_at=past),
        _key("disabled", role="admin", status="disabled", expires_at=past),
        _key("off_expired", role="admin", tenant_id="t-off", expires_at=past),
        _key("off_valid", role="admin", tenant_id="t-off", expires_at=future),
    )
    answers = {name: _get_tenants(client, f"rg_{name}")
               for name in ("none", "future", "expired", "revoked", "disabled", "off_expired", "off_valid", "unknown")}
    assert answers == {
        "none": (200, None),
        "future": (200, None),
        "expired": (401, "api_key_expired"),
        "revoked": (401, "invalid_api_key"),
        "disabled": (401, "invalid_api_key"),
        "off_expired": (401, "api_key_expired"),
        "off_valid": (403, "tenant_inactive"),
        "unknown": (401, "invalid_api_key"),
    }


def test_an_expired_key_writes_nothing(client, session_factory, auth_on):
    _add(session_factory, _tenant(), _key("expired", role="admin", expires_at=datetime.now(timezone.utc) - SECOND))
    response = client.post("/v1/tenants", json={"tenant_id": "t-new", "display_name": "new"},
                           headers={"X-API-Key": "rg_expired"})
    assert (response.status_code, response.json()["error"]["code"]) == (401, "api_key_expired")

    async def work(session):
        return set(await session.scalars(select(Tenant.tenant_id)))

    assert _in_session(session_factory, work) == {"default"}


def test_environment_keys_have_no_expiry(client, session_factory, monkeypatch):
    plaintext = "env-" + "expiry-v166"
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", f"{plaintext}:default:admin")
    get_settings.cache_clear()
    # The same value as an expired database key: the environment entry is used first and does not expire.
    _add(session_factory, _tenant(), _key("same", plaintext=plaintext, expires_at=datetime.now(timezone.utc) - DAY))
    assert _get_tenants(client, plaintext) == (200, None)


def test_key_responses_carry_expiry_and_issuer(client, session_factory, auth_on):
    seed_db_api_key(session_factory, "rg_reader", key_id="key_reader")
    child = _key("key_child", expires_at=datetime.now(timezone.utc) + DAY)
    child.issued_by_key_id = "key_reader"
    _add(session_factory, child)
    response = client.get("/v1/tenants/default/api-keys", headers={"X-API-Key": "rg_reader"})
    assert response.status_code == 200, response.text
    rows = {row["key_id"]: row for row in response.json()}
    assert set(rows) == {"key_reader", "key_child"}
    assert rows["key_child"]["issued_by_key_id"] == "key_reader" and rows["key_child"]["expires_at"] is not None
    assert rows["key_reader"]["issued_by_key_id"] is None and rows["key_reader"]["expires_at"] is None


# --- D10: the other three places ------------------------------------------------------------------------------------


def _notices(session_factory) -> list[str]:
    settings = _settings(app_env="prod", auth_enabled=True, api_keys="")
    return asyncio.run(startup_guard.report_api_key_status(settings, session_factory, check_database=True))


def _tenant_api_keys_check(session_factory) -> tuple[str, dict]:
    async def work(session):
        readiness = await operations.compute_operations_readiness(session, settings=_settings())
        check = next(item for item in readiness.checks if item.check_key == "tenant_api_keys")
        return check.status, check.metadata

    return _in_session(session_factory, work)


def test_only_expired_keys_count_as_no_usable_key(session_factory):
    current = datetime.now(timezone.utc)
    _add(session_factory, _tenant(), _key("a", expires_at=current - SECOND), _key("b", expires_at=current - 30 * DAY))
    notices = _notices(session_factory)
    assert len(notices) == 1 and notices[0].startswith("No API key is available")
    assert _tenant_api_keys_check(session_factory) == ("warn", {"active_keys": 0})

    _add(session_factory, _key("c", expires_at=current + DAY), _key("d"), _key("e", status="revoked", revoked=True))
    assert _notices(session_factory) == []
    assert _tenant_api_keys_check(session_factory) == ("pass", {"active_keys": 2})


def test_provenance_lists_leave_out_expired_keys(session_factory):
    current = datetime.now(timezone.utc)

    async def seed(session):
        session.add(_tenant())
        for name, end in (("live", current + DAY), ("dead", current - SECOND), ("open", None)):
            session.add_all([_key(f"env_{name}", role="admin", expires_at=end), _key(f"unk_{name}", expires_at=end)])
            add_governance_event(
                session, tenant_id="default", user_id="key:legacy", event_type="api_key.created", decision="created",
                reason=f"API key env_{name} created.", details={"key_id": f"env_{name}", "actor_key_id": "legacy"},
            )
        await session.commit()

    _in_session(session_factory, seed)

    async def work(session):
        listed = await api_key_provenance.list_keys_with_creators(session, active_only=True)
        everything = await api_key_provenance.list_keys_with_creators(session)
        return (
            {key.key_id for key, _ in listed},
            {key.key_id for key, _ in everything},
            [key.key_id for key in await api_key_provenance.active_env_created_keys(session)],
            [key.key_id for key, _ in await api_key_provenance.active_unattributed_keys(session)],
            [key.key_id for key in await api_key_provenance.active_platform_role_keys(session)],
        )

    listed, everything, env_created, unattributed, platform = _in_session(session_factory, work)
    assert listed == {"env_live", "env_open", "unk_live", "unk_open"}
    assert everything == listed | {"env_dead", "unk_dead"}
    assert env_created == ["env_live", "env_open"]
    assert unattributed == ["unk_live", "unk_open"]
    assert platform == ["env_live", "env_open"]


def test_cli_list_shows_expired_keys_only_on_request(session_factory, capsys):
    current = datetime.now(timezone.utc)
    _add(session_factory, _tenant(), _key("live", expires_at=current + DAY), _key("dead", expires_at=current - SECOND))
    listed = {}
    for flags in ((), ("--include-revoked",)):
        assert api_keys_cli.main(["list", *flags], settings=_settings(), session_factory=session_factory) == 0
        listed[flags] = {row["key_id"] for row in json.loads(capsys.readouterr().out)["api_keys"]}
    assert listed == {(): {"live"}, ("--include-revoked",): {"live", "dead"}}


# --- D10: TTL rules -------------------------------------------------------------------------------------------------


def _expiry(role: str, days, *, issuer: datetime | None = None, **settings) -> datetime | None:
    return auth.resolve_api_key_expiry(role, days, settings=_settings(**settings), issuer_expires_at=issuer, now=NOW)


def _refused(role: str, days, **kwargs) -> tuple[str, int]:
    with pytest.raises(auth.ApiKeyExpiryError) as caught:
        _expiry(role, days, **kwargs)
    assert str(caught.value) == caught.value.message != ""
    return caught.value.code, caught.value.status


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_keys_always_expire(role):
    assert _expiry(role, None) == NOW + 30 * DAY
    assert _expiry(role, 1) == NOW + DAY
    assert _expiry(role, 90) == NOW + 90 * DAY
    for days in (91, 120, 365, 10**12):
        assert _refused(role, days) == ("expires_too_far", 422)


@pytest.mark.parametrize("role", NOT_PLATFORM)
def test_other_keys_may_have_no_expiry_and_ignore_the_issuer(role):
    assert _expiry(role, None) is None
    assert _expiry(role, None, issuer=NOW + DAY) is None
    assert _expiry(role, 1) == NOW + DAY
    assert _expiry(role, 365, issuer=NOW + DAY) == NOW + 365 * DAY
    for days in (366, 400, 10**12):
        assert _refused(role, days) == ("expires_too_far", 422)


@pytest.mark.parametrize("days", [0, -1, -(10**12), True, False, 1.0, 1.5, "30", float("nan")])
@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_a_ttl_is_a_positive_whole_number_of_days(role, days):
    assert _refused(role, days) == ("invalid_expires_in_days", 422)


def test_a_platform_key_never_outlives_its_issuer():
    assert _expiry("admin", 10, issuer=NOW + 10 * DAY) == NOW + 10 * DAY
    assert _refused("admin", 10, issuer=NOW + 10 * DAY - SECOND) == ("expires_too_far", 422)
    assert _expiry("admin", 10, issuer=(NOW + 10 * DAY).replace(tzinfo=None)) == NOW + 10 * DAY
    # Without a requested TTL the default is shortened: otherwise a key with the default TTL could never issue one.
    assert _expiry("admin", None, issuer=NOW + 10 * DAY) == NOW + 10 * DAY
    assert _expiry("admin", None, issuer=NOW + 60 * DAY) == NOW + 30 * DAY
    for issuer in (NOW, NOW - DAY):
        assert _refused("admin", None, issuer=issuer) == ("expires_too_far", 422)


def test_ttl_limits_come_from_the_settings():
    limits = {"platform_api_key_default_ttl_days": 5, "platform_api_key_max_ttl_days": 7, "api_key_max_ttl_days": 9}
    assert _expiry("admin", None, **limits) == NOW + 5 * DAY
    assert _expiry("admin", 7, **limits) == NOW + 7 * DAY
    assert _refused("admin", 8, **limits) == ("expires_too_far", 422)
    assert _expiry("viewer", 9, **limits) == NOW + 9 * DAY
    assert _refused("viewer", 10, **limits) == ("expires_too_far", 422)


def test_expiry_is_utc_and_measured_from_the_current_time_by_default():
    before = datetime.now(timezone.utc)
    result = auth.resolve_api_key_expiry("admin", 1, settings=_settings())
    assert before + DAY <= result <= datetime.now(timezone.utc) + DAY
    assert result.utcoffset() == timedelta(0)
    local = auth.resolve_api_key_expiry("admin", 1, settings=_settings(), now=NOW.astimezone(timezone(timedelta(hours=8))))
    assert local == NOW + DAY and local.utcoffset() == timedelta(0)


def test_ttl_setting_defaults():
    settings = _settings()
    assert (settings.platform_api_key_default_ttl_days, settings.platform_api_key_max_ttl_days,
            settings.api_key_max_ttl_days) == (30, 90, 365)


@pytest.mark.parametrize(
    ("values", "named"),
    [
        ({"PLATFORM_API_KEY_DEFAULT_TTL_DAYS": "0"}, "PLATFORM_API_KEY_DEFAULT_TTL_DAYS"),
        ({"PLATFORM_API_KEY_DEFAULT_TTL_DAYS": "-5"}, "PLATFORM_API_KEY_DEFAULT_TTL_DAYS"),
        ({"PLATFORM_API_KEY_DEFAULT_TTL_DAYS": "91"}, "PLATFORM_API_KEY_MAX_TTL_DAYS"),
        ({"PLATFORM_API_KEY_MAX_TTL_DAYS": "29"}, "PLATFORM_API_KEY_MAX_TTL_DAYS"),
        ({"API_KEY_MAX_TTL_DAYS": "0"}, "API_KEY_MAX_TTL_DAYS"),
    ],
)
def test_startup_refuses_ttl_settings_that_contradict_each_other(monkeypatch, values, named):
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError, match=named):
        _settings()


def test_startup_accepts_the_edges_of_the_ttl_settings():
    assert _settings(platform_api_key_default_ttl_days=1, platform_api_key_max_ttl_days=1, api_key_max_ttl_days=1)
    assert _settings(platform_api_key_default_ttl_days=90)


TTL_SETTINGS = ["platform_api_key_default_ttl_days", "platform_api_key_max_ttl_days", "api_key_max_ttl_days"]


@pytest.mark.parametrize("name", TTL_SETTINGS)
def test_ttl_settings_have_an_upper_bound(name):
    """Without one, a huge maximum passed startup and issuing a key then failed with OverflowError."""
    edge = {"platform_api_key_max_ttl_days": 3650, name: 3650}
    assert getattr(_settings(**edge), name) == 3650
    for days in (3651, 3_000_000):
        with pytest.raises(ValidationError, match=rf"\b{name.upper()} must be <= 3650\."):
            _settings(**{**edge, name: days})


def test_the_longest_allowed_ttl_can_be_issued():
    limits = {"platform_api_key_max_ttl_days": 3650, "api_key_max_ttl_days": 3650}
    for role in ("admin", "viewer"):
        assert _expiry(role, 3650, **limits) == NOW + 3650 * DAY
        assert _refused(role, 3651, **limits) == ("expires_too_far", 422)


# --- D10: no second definition (AST contract) -----------------------------------------------------------------------

STATUS, ACTIVE, REVOKED, EXPIRY = "status", "active", "revoked", "expiry"
COPIES = ({STATUS, REVOKED}, {ACTIVE, EXPIRY}, {REVOKED, EXPIRY})
DEFINITION = "app/services/auth.py"


def _names_active(node: ast.AST) -> bool:
    return any(isinstance(item, ast.Constant) and item.value == "active" for item in ast.walk(node))


def _owners(node: ast.AST, attribute: str) -> set[str]:
    return {ast.unparse(item.value) for item in ast.walk(node)
            if isinstance(item, ast.Attribute) and item.attr == attribute and isinstance(item.ctx, ast.Load)}


def find_validity_copies(source: str) -> list[tuple[str, str]]:
    """``(function, object)`` wherever a function tests two of the three parts of "valid" (status, revoked, expiry) on
    one object, or filters ``TenantApiKey`` by an active status in SQL. Next to ``.revoked`` every comparison of
    ``.status`` counts, whatever the value (``!= "revoked"`` is a copy too); next to an expiry only "active" does,
    because approvals and requests also have a status and an expiry.

    One part alone is not a copy: a revocation skips keys that are already revoked, and a report looks for keys that
    expire soon."""
    parts: dict[tuple[str, str], set[str]] = {}

    def add(place: str, owner: str, part: str) -> None:
        parts.setdefault((place, owner), set()).add(part)

    def visit(node: ast.AST, where: tuple[str, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            where = (*where, node.name)
        place = ".".join(where) or "<module>"
        if isinstance(node, ast.Attribute) and node.attr == "revoked" and isinstance(node.ctx, ast.Load):
            add(place, ast.unparse(node.value), REVOKED)
        elif isinstance(node, ast.Compare):
            for owner in _owners(node, "status"):
                add(place, owner, STATUS)
                if _names_active(node):
                    add(place, owner, ACTIVE)
            if any(isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)) for op in node.ops):
                for owner in _owners(node, "expires_at"):
                    add(place, owner, EXPIRY)
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", "")
            if name in {"in_", "not_in", "notin_", "is_", "is_not", "isnot"}:
                for owner in _owners(node.func, "status"):
                    add(place, owner, STATUS)
                    if any(_names_active(arg) for arg in node.args):
                        add(place, owner, ACTIVE)
            if name == "filter_by" and {keyword.arg for keyword in node.keywords} >= {"status", "revoked"}:
                add(place, "filter_by", STATUS)
                add(place, "filter_by", REVOKED)
        for child in ast.iter_child_nodes(node):
            visit(child, where)

    visit(ast.parse(source), ())
    return sorted(key for key, found in parts.items()
                  if any(copy <= found for copy in COPIES) or (ACTIVE in found and key[1].endswith("TenantApiKey")))


def test_the_validity_of_a_key_is_defined_once():
    found = {}
    for path in sorted((ROOT / "app").rglob("*.py")):
        copies = find_validity_copies(path.read_text(encoding="utf-8"))
        if copies:
            found[path.relative_to(ROOT).as_posix()] = copies
    assert found == {DEFINITION: [("api_key_problem", "key"), ("valid_api_key_condition", "TenantApiKey")]}, (
        "use api_key_problem() / is_key_valid() / valid_api_key_condition() of app.services.auth")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('def f(key):\n    return key.status == "active" and not key.revoked', [("f", "key")]),
        ('def f(k):\n    if k is None or k.revoked or k.status != "active":\n        raise E', [("f", "k")]),
        ('async def f(s):\n    q.where(TenantApiKey.status == "active", TenantApiKey.revoked.is_(False))', [("f", "TenantApiKey")]),
        ('def f():\n    return q.where(TenantApiKey.status == "active")', [("f", "TenantApiKey")]),
        ('def f():\n    return q.where(tenant.TenantApiKey.status.in_(["active"]))', [("f", "tenant.TenantApiKey")]),
        ('def f(key, now):\n    return not key.revoked and as_utc(key.expires_at) > now', [("f", "key")]),
        ('def f(key, now):\n    if key.expires_at <= now:\n        return 1\n    return key.status in ("active",)', [("f", "key")]),
        ('def f(q):\n    return q.filter_by(status="active", revoked=False)', [("f", "filter_by")]),
        ('def f(key):\n    return key.status != "revoked" and not key.revoked', [("f", "key")]),
        ('def f(key):\n    return not key.revoked and key.status not in ("revoked", "disabled")', [("f", "key")]),
        ('def f(key):\n    return not key.revoked and key.status == ACTIVE', [("f", "key")]),
        ('def f(q):\n    return q.where(TenantApiKey.status != "revoked", TenantApiKey.revoked.is_(False))', [("f", "TenantApiKey")]),
        ('def f(q):\n    return q.where(TenantApiKey.status.not_in(["revoked"]), ~TenantApiKey.revoked)', [("f", "TenantApiKey")]),
        ('class A:\n    def f(self):\n        return self.key.revoked or self.key.status != "active"', [("A.f", "self.key")]),
    ],
)
def test_the_validity_checker_finds(source, expected):
    assert find_validity_copies(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "def f(key):\n    if key.revoked:\n        return []",
        'def f(key):\n    key.status = "revoked"\n    key.revoked = True',
        "def f(soon):\n    return q.where(valid_api_key_condition(), TenantApiKey.expires_at <= soon)",
        'def f(key, tenant):\n    return is_key_valid(key) and tenant.status == "active"',
        'def f(key, tenant):\n    return key.revoked or tenant.status != "active"',
        'def f(key, tenant):\n    return key.revoked or tenant.status != "suspended"',
        'def f(key, run):\n    return not key.revoked and run.status in {"completed", "failed"}',
        'def f(key):\n    return key.revoked',
        'def f(key):\n    return {"status": key.status, "revoked": key.revoked}',
        'def f(approval, now):\n    return approval.status == "pending" and approval.expires_at < now',
        'def f(session, now):\n    return session.revoked_at is None and session.expires_at > now',
        'def f():\n    return TenantApiKey(status="active", revoked=False)',
        "def f(q):\n    return q.where(TenantApiKey.revoked.is_(False))",
    ],
)
def test_the_validity_checker_leaves_alone(source):
    assert find_validity_copies(source) == []


# --- D9: the migration ----------------------------------------------------------------------------------------------


def _load_migration():
    spec = importlib.util.spec_from_file_location("v166_key_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_adds_two_nullable_columns_and_one_index_and_takes_them_away():
    module = _load_migration()
    assert (module.revision, module.down_revision) == (REVISION, PREVIOUS_HEAD)
    assert "Create Date: 2026-12-23" in module.__doc__
    table = TenantApiKey.__table__
    added = {"expires_at", "issued_by_key_id"}
    old = sa.Table(table.name, sa.MetaData(), *[
        sa.Column(column.name, column.type, primary_key=column.primary_key, nullable=column.nullable)
        for column in table.columns if column.name not in added
    ])
    engine = sa.create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        old.create(connection)
        before = {column["name"] for column in sa.inspect(connection).get_columns(table.name)}
        connection.execute(old.insert().values(
            key_id="key_old", tenant_id="default", name="old", key_prefix="rg_old", key_hash="h", role="admin",
            status="active", revoked=False, created_at=NOW))
        with Operations.context(MigrationContext.configure(connection)):
            module.upgrade()
            columns = {column["name"]: column for column in sa.inspect(connection).get_columns(table.name)}
            assert set(columns) == before | added == set(table.columns.keys())
            assert columns["expires_at"]["nullable"] and columns["issued_by_key_id"]["nullable"]
            assert columns["issued_by_key_id"]["type"].length == table.c.issued_by_key_id.type.length == 128
            assert [(index["name"], index["column_names"], index["unique"]) for index in sa.inspect(connection).get_indexes(table.name)] == [
                ("ix_tenant_api_keys_issued_by_key_id", ["issued_by_key_id"], 0)]
            row = connection.execute(sa.text("SELECT key_id, expires_at, issued_by_key_id FROM tenant_api_keys")).one()
            assert tuple(row) == ("key_old", None, None)
            module.downgrade()
        assert {column["name"] for column in sa.inspect(connection).get_columns(table.name)} == before
        assert sa.inspect(connection).get_indexes(table.name) == []
        assert connection.execute(sa.text("SELECT key_id FROM tenant_api_keys")).scalars().all() == ["key_old"]
    engine.dispose()


def _stored_key(dsn: str) -> dict:
    text = pg.run_async(lambda: pg.scalar(dsn, "SELECT row_to_json(k)::text FROM tenant_api_keys k WHERE key_id = 'key_old'"))
    return json.loads(text)


def _authenticate(dsn: str, plaintext: str) -> tuple[auth.AuthContext | None, str | None, int]:
    """``(context, error code, number of valid keys)`` against the database at ``dsn``."""

    async def scenario():
        engine = create_async_engine(dsn)
        try:
            async with async_sessionmaker(engine, expire_on_commit=False)() as session:
                count = await session.scalar(
                    select(sa.func.count()).select_from(TenantApiKey).where(auth.valid_api_key_condition()))
                try:
                    return await auth.get_auth_context(x_api_key=plaintext, session=session), None, count
                except HTTPException as error:
                    return None, error.detail["code"], count
        finally:
            await engine.dispose()

    return pg.run_async(scenario)


@pytest.mark.postgres
def test_postgres_existing_key_survives_upgrade_downgrade_and_upgrade(auth_on):
    plaintext = "rg_" + "issued-before-v166"
    with pg.scratch_database("rh_v166_key_expiry") as dsn:
        pg.alembic(dsn, "upgrade", PREVIOUS_HEAD)
        pg.run_async(lambda: pg.execute(
            dsn, "INSERT INTO tenants (tenant_id, display_name, status, request_limit_per_minute, high_risk_limit_per_hour) "
            "VALUES ('t-old', 'old', 'active', 60, 10)"))
        pg.run_async(lambda: pg.execute(
            dsn, "INSERT INTO tenant_api_keys (key_id, tenant_id, name, key_prefix, key_hash, role, status, revoked) "
            "VALUES ('key_old', 't-old', 'old', 'rg_issue', $1, 'admin', 'active', false)", auth.hash_api_key(plaintext)))
        before = _stored_key(dsn)
        assert not {"expires_at", "issued_by_key_id"} & set(before)

        for _ in range(2):  # the upgrade, then the downgrade and the upgrade again
            pg.alembic(dsn, "upgrade", "head")
            pg.alembic(dsn, "check")
            assert _stored_key(dsn) == {**before, "expires_at": None, "issued_by_key_id": None}
            context, error, valid = _authenticate(dsn, plaintext)
            assert (error, valid) == (None, 1)
            assert (context.key_id, context.tenant_id, context.role, context.source) == ("key_old", "t-old", "admin", "db")
            pg.alembic(dsn, "downgrade", PREVIOUS_HEAD)
            assert _stored_key(dsn) == before

        pg.alembic(dsn, "upgrade", "head")
        assert _stored_key(dsn) == {**before, "expires_at": None, "issued_by_key_id": None}
        pg.run_async(lambda: pg.execute(dsn, "UPDATE tenant_api_keys SET expires_at = now() - interval '1 second'"))
        assert _authenticate(dsn, plaintext) == (None, "api_key_expired", 0)
        pg.run_async(lambda: pg.execute(dsn, "UPDATE tenant_api_keys SET expires_at = now() + interval '1 hour'"))
        context, error, valid = _authenticate(dsn, plaintext)
        assert (context.key_id, error, valid) == ("key_old", None, 1)
