"""v1.6.6 P3b.1: a platform API key needs a change request that a second person approves (plan D12, D13, Gap 13).

Service level: the HTTP answers and the forms have their own files. Except for the pages, every session is a new
connection to a database file, so what a test reads is what was really committed. A lost commit is simulated on the
session: ``before`` it reaches the database, or ``after`` (the database has it, the caller sees an error).
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import AsyncAdaptedQueuePool, NullPool

from app.core.config import Settings, get_settings
from app.infra import postgres
from app.jobs import api_keys as api_keys_cli
from app.models.access import ChangeRequest, DashboardUser
from app.models.base import Base
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin, api_key_provenance, audit_chain, auth, operations
from app.services import change_requests as crs
from app.services.access import permissions
from app.services.access.principal import LOCAL_ADMIN, Principal
from app.services.api_key_admin import ApiKeyActor, ApiKeyAdminError
from app.services.auth import AuthContext

ACTION = "api_key.issue_platform"
HOME = "t-home"  # where the requesting key lives
TARGET = "t-target"  # where the requested key will live
ISSUER = "key_issuer"
DAY = timedelta(days=1)
PUBLIC = {"key_id", "key_prefix", "name", "role", "tenant_id", "expires_at", "issued_by"}
TEN_MINUTES = timedelta(minutes=10)
SECOND = timedelta(seconds=1)


# --- world -------------------------------------------------------------------------------------------------------------


def _sessions(path) -> async_sessionmaker:
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}", poolclass=NullPool)
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest.fixture(scope="module")
def empty_database(tmp_path_factory):
    """The tables and the first rows, built once; every test works on a copy of the file."""
    path = tmp_path_factory.mktemp("d6") / "template.db"
    factory = _sessions(path)

    async def create():
        async with factory.kw["bind"].begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(create())
    seed(factory)
    return path


@pytest.fixture
def db(empty_database, tmp_path):
    return _sessions(shutil.copy(empty_database, tmp_path / "d6.db"))


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def work(factory, step):
    """``step(session)`` in a new session."""

    async def scenario():
        async with factory() as session:
            return await step(session)

    return asyncio.run(scenario())


def add(factory, *rows) -> None:
    async def step(session):
        session.add_all(rows)
        await session.commit()

    work(factory, step)


def change(factory, model, column, value, **values) -> None:
    async def step(session):
        await session.execute(update(model).where(column == value).values(**values))
        await session.commit()

    work(factory, step)


def key_row(key_id: str, *, tenant_id: str = HOME, role: str = "admin", **columns) -> TenantApiKey:
    return TenantApiKey(**{"key_id": key_id, "tenant_id": tenant_id, "name": key_id, "key_prefix": "rg_abcde", "status": "active",
                           "key_hash": auth.hash_api_key(key_id), "role": role, "revoked": False, **columns})


def user_row(name: str, role: str = "admin", tenant_id: str | None = None) -> DashboardUser:
    return DashboardUser(user_id=f"usr_{name}", username=name, role=role, tenant_id=tenant_id, status="active")


def seed(factory) -> None:
    add(factory, *(Tenant(tenant_id=name, display_name=name, status="active") for name in (HOME, TARGET)),
        key_row(ISSUER), user_row("alice"), user_row("bob"))


def principal(name: str = "bob", role: str = "admin", tenant_id: str | None = None, **changes) -> Principal:
    values = {"user_id": f"usr_{name}", "username": name, "role": role, "tenant_id": tenant_id, "session_id": f"ses_{name}",
              "auth_method": "local_password", "reauth_at": datetime.now(timezone.utc), **changes}
    return Principal(**values)




def by_key(key_id: str = ISSUER, role: str = "admin", tenant_id: str = HOME):
    ctx = AuthContext(enabled=True, tenant_id=tenant_id, role=role, key_id=key_id, source="db")
    return ApiKeyActor.from_auth(ctx), crs.Requester.from_api(actor=f"key:{key_id}", role=auth.service_role(ctx), tenant_id=tenant_id)


def by_user(name: str = "alice", role: str = "admin", tenant_id: str | None = None):
    who = principal(name, role, tenant_id)
    return ApiKeyActor.from_principal(who, who.actor), crs.Requester.from_principal(who, who.actor)


def by_environment():
    ctx = AuthContext(enabled=True, tenant_id=HOME, role="admin", key_id="legacy", source="env")
    return ApiKeyActor.from_auth(ctx), crs.Requester.from_api(actor="key:legacy", role="admin", tenant_id=HOME)


def by_nobody():
    return ApiKeyActor.from_auth(AuthContext(enabled=False)), crs.Requester.from_api(actor="dashboard", role="admin", tenant_id=None)


def settings(**values) -> Settings:
    return Settings(_env_file=None, **{"app_env": "test", **values})


DEFAULT = settings()


def ask(factory, who=None, config: Settings = DEFAULT, **params) -> crs.Outcome:
    actor, requester = who or by_key()
    params = {"actor": actor, "tenant_id": TARGET, "name": "deploy", "role": "admin", **params}
    return work(factory, lambda s: crs.execute_or_request(s, config, ACTION, params, requester))


def approve(factory, change_id: str, approver: Principal | None = None, config: Settings = DEFAULT) -> ChangeRequest:
    return work(factory, lambda s: crs.approve(s, config, change_id, approver or principal()))


def stored(factory, change_id: str) -> ChangeRequest:
    return work(factory, lambda s: crs.get_change_request(s, change_id))


def new_keys(factory) -> list[TenantApiKey]:
    async def step(session):
        return list((await session.scalars(select(TenantApiKey).where(TenantApiKey.tenant_id == TARGET))).all())

    return work(factory, step)


def events(factory, prefix: str = "") -> list[GovernanceEvent]:
    async def step(session):
        stmt = select(GovernanceEvent).where(GovernanceEvent.event_type.like(prefix + "%")).order_by(GovernanceEvent.id)
        return list((await session.scalars(stmt)).all())

    return work(factory, step)


def sweep(factory, after: timedelta = timedelta(0)) -> int:
    return work(factory, lambda s: crs.expire_stale(s, DEFAULT, now=datetime.now(timezone.utc) + after))


def assert_failed(factory, change_id: str, code: str) -> ChangeRequest:
    """The stored request ended ``failed`` with ``code``, without a key and without a creation event."""
    row = stored(factory, change_id)
    assert (row.status, row.error_code, row.executed_at) == ("failed", code, None)
    assert row.result["error"]["code"] == code and row.result["requester"]
    assert new_keys(factory) == [] and events(factory, "api_key.created") == []
    assert [event.event_type for event in events(factory, "change_request.")][-1] == "change_request.failed"
    return row


def dump(factory, *, skip: set[tuple[str, str]] = frozenset()) -> str:
    """Every value in the database as text, without the given (table, column) pairs."""

    async def step(session):
        parts = []
        for table in Base.metadata.sorted_tables:
            columns = [column for column in table.columns if (table.name, column.name) not in skip]
            parts += [str(tuple(row)) for row in await session.execute(select(*columns))]
        return "\n".join(parts)

    return work(factory, step)


# --- always on, and who may approve (D12) ------------------------------------------------------------------------------


@pytest.mark.parametrize("configured", ["", "retention.apply", "api_key.issue_platform"])
def test_the_second_person_does_not_depend_on_the_configuration(db, configured):
    config = settings(dual_control_actions=configured)
    assert crs.is_enabled(config, ACTION) is True
    assert crs.is_enabled(config, crs.JUDGE_ACTIVATE) is False
    assert crs.configured_actions(config)[1] == []
    outcome = ask(db, config=config)
    assert outcome.pending and outcome.result is None and outcome.change_request.status == "pending"
    assert new_keys(db) == []


def test_only_a_platform_admin_holds_the_permission():
    assert ACTION in crs.ACTIONS and crs.ALWAYS_DUAL_CONTROL == {ACTION} and crs.ACTION_LABELS[ACTION]
    assert crs.ACTION_PERMISSIONS[ACTION] == "api_keys.issue_platform"
    assert permissions.PERMISSIONS["api_keys.issue_platform"] == {"admin"}
    assert permissions.requires_step_up("api_keys.issue_platform")
    assert "api_keys.issue_platform" not in permissions.READ_PERMISSIONS


REFUSED_APPROVERS = {
    "nobody": (None, "change_request_sign_in_required"),
    "sign-in off": (LOCAL_ADMIN, "change_request_sign_in_required"),
    "the requester": (principal("alice"), "change_request_self_approval_forbidden"),
    "the requester, renamed": (principal("alice", username="alice2"), "change_request_self_approval_forbidden"),
    "tenant_admin of the target": (principal("eve", "tenant_admin", TARGET), "change_request_forbidden"),
    "auditor": (principal("eve", "auditor"), "change_request_forbidden"),
    "operator": (principal("eve", "operator"), "change_request_forbidden"),
    "reviewer": (principal("eve", "reviewer"), "change_request_forbidden"),
    "not re-authenticated": (principal("bob", reauth_at=datetime.now(timezone.utc) - DAY), "change_request_reauth_required"),
}


@pytest.mark.parametrize(("approver", "code"), REFUSED_APPROVERS.values(), ids=REFUSED_APPROVERS.keys())
@pytest.mark.parametrize("decide", [crs.approve, crs.reject])
def test_who_may_not_decide(db, approver, code, decide):
    change_id = ask(db, by_user("alice")).change_request.change_id
    with pytest.raises(crs.ChangeRequestError) as refused:
        work(db, lambda s: decide(s, DEFAULT, change_id, approver))
    assert (refused.value.code, refused.value.status_code) == (code, 403)
    assert stored(db, change_id).status == "pending" and new_keys(db) == []


# --- the request (D13) -------------------------------------------------------------------------------------------------


def test_a_request_stores_the_hash_only_and_returns_the_key_once(db):
    before = datetime.now(timezone.utc)
    outcome = ask(db, by_user("alice"), expires_in_days=10)
    plaintext, key_hash = outcome.one_time_secret, auth.hash_api_key(outcome.one_time_secret)
    row = stored(db, outcome.change_request.change_id)
    assert plaintext.startswith("rg_") and plaintext not in repr(outcome)
    assert set(row.payload) == PUBLIC | {"key_hash"}
    assert row.payload["key_hash"] == key_hash and row.payload["key_prefix"] == plaintext[:8]
    assert (row.payload["name"], row.payload["role"], row.payload["tenant_id"], row.payload["issued_by"]) == (
        "deploy", "admin", TARGET, "dashboard:usr_alice")
    assert row.payload_digest == crs.sha256_hex(row.payload)
    assert (row.status, row.tenant_id, row.target_ref) == ("pending", None, f"api_key:{row.payload['key_id']}")
    expires_at = datetime.fromisoformat(row.payload["expires_at"])
    assert expires_at.utcoffset() == timedelta(0)
    assert before + 10 * DAY <= expires_at <= datetime.now(timezone.utc) + 10 * DAY
    assert new_keys(db) == [] and [event.event_type for event in events(db)] == ["change_request.created"]
    everything = dump(db)
    assert plaintext not in everything and everything.count(key_hash) == 1
    assert key_hash not in dump(db, skip={("change_requests", "payload")})


def test_the_default_lifetime_is_shortened_to_the_issuer(db):
    issuer_expiry = datetime.now(timezone.utc) + 3 * DAY
    change(db, TenantApiKey, TenantApiKey.key_id, ISSUER, expires_at=issuer_expiry)
    assert datetime.fromisoformat(ask(db).change_request.payload["expires_at"]) == issuer_expiry
    default = datetime.fromisoformat(ask(db, by_user()).change_request.payload["expires_at"])
    assert abs(default - datetime.now(timezone.utc) - 30 * DAY) < timedelta(minutes=1)


NOT_PLATFORM = [role for role in auth.API_KEY_ROLES if role not in ("admin", "super_admin")]
REFUSED_REQUESTS = {
    **{f"asked by a {role} key": (by_key(role=role), {}, "platform_role_requires_platform_key", 403) for role in NOT_PLATFORM},
    "asked by a tenant_admin account": (
        by_user("eve", "tenant_admin", TARGET), {}, "platform_role_requires_platform_key", 403),
    "asked by an auditor account": (by_user("eve", "auditor"), {}, "platform_role_requires_platform_key", 403),
    **{f"for the role {role}": (None, {"role": role}, "invalid_role", 422) for role in (*NOT_PLATFORM, "root")},
    "for no tenant": (None, {"tenant_id": "t-none"}, "tenant_not_found", 404),
    "for an inactive tenant": (None, {"tenant_id": "t-closed"}, "tenant_inactive", 409),
    "for 91 days": (None, {"expires_in_days": 91}, "expires_too_far", 422),
    "for longer than the issuer": (by_key("key_short"), {"expires_in_days": 6}, "expires_too_far", 422),
    "for 0 days": (None, {"expires_in_days": 0}, "invalid_expires_in_days", 422),
    "with a blank name": (None, {"name": "  "}, "invalid_name", 422),
    "with a name longer than the column": (None, {"name": "n" * 129}, "invalid_name", 422),
    "with a NUL in the name": (None, {"name": "a\x00b"}, "invalid_name", 422),
    "with half a character in the name": (None, {"name": "a\ud800"}, "invalid_name", 422),
}


@pytest.mark.parametrize(("who", "params", "code", "status"), REFUSED_REQUESTS.values(), ids=REFUSED_REQUESTS.keys())
def test_a_refused_request_stores_nothing(db, who, params, code, status):
    add(db, Tenant(tenant_id="t-closed", display_name="closed", status="disabled"),
        key_row("key_short", expires_at=datetime.now(timezone.utc) + 5 * DAY))
    with pytest.raises(ApiKeyAdminError) as refused:
        ask(db, who, **params)
    assert (refused.value.code, refused.value.status) == (code, status)
    assert work(db, lambda s: s.scalar(select(func.count()).select_from(ChangeRequest))) == 0
    assert new_keys(db) == [] and events(db) == []


def test_five_open_requests_per_requester(db):
    outcomes = [ask(db) for _ in range(5)]
    with pytest.raises(crs.ChangeRequestError) as refused:
        ask(db)
    assert (refused.value.code, refused.value.status_code) == ("too_many_pending_key_requests", 409)
    assert work(db, lambda s: s.scalar(select(func.count()).select_from(ChangeRequest))) == 5
    for other in (by_user("alice"), by_user("bob"), by_environment(), by_nobody()):  # each one counts alone
        assert ask(db, other).pending
    first, second = (outcome.change_request.change_id for outcome in outcomes[:2])
    work(db, lambda s: crs.cancel(s, DEFAULT, first, by_key()[1]))
    assert ask(db).pending
    approve(db, second)
    assert ask(db).pending
    with pytest.raises(crs.ChangeRequestError):
        ask(db)


def test_a_renamed_account_keeps_its_count(db):
    for _ in range(5):
        ask(db, by_user("alice"))
    who = principal("alice", username="alice2")
    with pytest.raises(crs.ChangeRequestError) as refused:
        ask(db, (ApiKeyActor.from_principal(who, who.actor), crs.Requester.from_principal(who, who.actor)))
    assert refused.value.code == "too_many_pending_key_requests"


# --- approval ----------------------------------------------------------------------------------------------------------

REQUESTERS = {
    "database key": (by_key, ISSUER, f"key:{ISSUER}", ("key", f"key:{ISSUER}"), {}),
    "Dashboard account": (by_user, "dashboard:usr_alice", "user:alice", ("user", "user:alice"), {}),
    "environment key": (by_environment, "env", "key:legacy", ("env", api_key_provenance.ENV_LABEL), {}),
    "authentication off": (by_nobody, "auth_disabled", "dashboard", ("unknown", "unknown"), {"auth_enabled": False}),
}


@pytest.mark.parametrize(
    ("who", "issued_by", "requested_by", "creator", "config"), REQUESTERS.values(), ids=REQUESTERS.keys())
def test_an_approved_request_creates_the_key(db, monkeypatch, who, issued_by, requested_by, creator, config):
    config = settings(**config)
    outcome = ask(db, who(), config, role="super_admin")
    view = crs.to_dict(outcome.change_request)
    result = approve(db, view["change_id"], config=config)
    row, [key] = stored(db, view["change_id"]), new_keys(db)
    assert result.status == row.status == "executed" and row.executed_at is not None and row.error_code == ""
    assert (key.key_id, key.key_prefix, key.role, key.name) == (
        view["payload"]["key_id"], view["payload"]["key_prefix"], "super_admin", "deploy")
    assert auth._as_utc(key.expires_at).isoformat() == view["payload"]["expires_at"]
    assert (key.issued_by_key_id, key.status, key.revoked) == (issued_by, "active", False)
    assert row.result["execution"] == view["payload"]
    [created] = events(db, "api_key.created")
    assert (created.user_id, created.tenant_id) == ("user:bob", TARGET)
    assert (created.details["requested_by"], created.details["key_id"]) == (requested_by, key.key_id)
    assert [event.event_type for event in events(db, "change_request.")] == [
        "change_request.created", "change_request.approved", "change_request.executed"]
    creators = work(db, lambda s: api_key_provenance.creators_for_keys(s, [key]))
    assert (creators[key.key_id].kind, creators[key.key_id].label) == creator
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    ctx = work(db, lambda s: auth.get_auth_context(x_api_key=outcome.one_time_secret, session=s))
    assert (ctx.key_id, ctx.role, ctx.tenant_id) == (key.key_id, "super_admin", TARGET)
    report = work(db, lambda s: audit_chain.verify(s, settings()))
    assert (report["status"], report["issues"]) == (audit_chain.OK, {})


async def _reject(session, change_id):
    await crs.reject(session, DEFAULT, change_id, principal())


async def _cancel(session, change_id):
    await crs.cancel(session, DEFAULT, change_id, by_key()[1])


async def _expire(session, change_id):
    assert await crs.expire_stale(session, DEFAULT, now=datetime.now(timezone.utc) + 2 * DAY) == 1


@pytest.mark.parametrize(("end", "status"), [(_reject, "rejected"), (_cancel, "cancelled"), (_expire, "expired")])
def test_a_request_that_is_not_approved_never_creates_the_key(db, end, status):
    change_id = ask(db).change_request.change_id
    work(db, lambda s: end(s, change_id))
    assert stored(db, change_id).status == status
    with pytest.raises(crs.ChangeRequestError) as refused:
        approve(db, change_id)
    assert refused.value.code == ("change_request_expired" if status == "expired" else "change_request_not_pending")
    assert new_keys(db) == [] and events(db, "api_key.created") == []


NOW = datetime.now(timezone.utc)
STALE = {
    "key revoked": (by_key, (TenantApiKey, TenantApiKey.key_id, ISSUER, {"revoked": True, "status": "revoked"})),
    "key expired": (by_key, (TenantApiKey, TenantApiKey.key_id, ISSUER, {"expires_at": NOW - SECOND})),
    "key is no platform key": (by_key, (TenantApiKey, TenantApiKey.key_id, ISSUER, {"role": "operator"})),
    "tenant of the key disabled": (by_key, (Tenant, Tenant.tenant_id, HOME, {"status": "disabled"})),
    "account disabled": (by_user, (DashboardUser, DashboardUser.user_id, "usr_alice", {"status": "disabled"})),
    "account demoted": (by_user, (DashboardUser, DashboardUser.user_id, "usr_alice", {"role": "auditor"})),
    "target disabled, asked by a key": (by_key, (Tenant, Tenant.tenant_id, TARGET, {"status": "disabled"})),
    "target disabled, asked by an account": (by_user, (Tenant, Tenant.tenant_id, TARGET, {"status": "disabled"})),
}


@pytest.mark.parametrize(("who", "changed"), STALE.values(), ids=STALE.keys())
def test_what_the_request_relied_on_is_checked_again(db, who, changed):
    change_id = ask(db, who()).change_request.change_id
    *target, values = changed
    change(db, *target, **values)
    assert approve(db, change_id).error_code == "change_request_stale"
    assert_failed(db, change_id, "change_request_stale")


@pytest.mark.parametrize(("who", "before", "after"), [
    (by_environment, {}, {"app_env": "production", "api_keys": ""}),
    (by_nobody, {"auth_enabled": False}, {"auth_enabled": True}),
    (by_nobody, {"auth_enabled": False}, {"app_env": "production"}),
], ids=["environment key", "authentication off", "authentication off in production"])
def test_an_environment_that_no_longer_allows_the_requester(db, who, before, after):
    change_id = ask(db, who(), settings(**before)).change_request.change_id
    # Only the values the check reads: a production Settings object needs secrets that do not matter here.
    later = settings(**before).model_copy(update=after)
    assert approve(db, change_id, config=later).error_code == "change_request_stale"
    assert_failed(db, change_id, "change_request_stale")


def test_the_issuer_is_read_again_from_the_database(db):
    """An object the session already holds is not believed: the key is revoked by another session after it was read."""
    change_id = ask(db).change_request.change_id

    async def step(session):
        held = await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == ISSUER))
        async with db() as other:
            await other.execute(update(TenantApiKey).where(TenantApiKey.key_id == ISSUER).values(revoked=True, status="revoked"))
            await other.commit()
        assert held.revoked is False
        return await crs.approve(session, DEFAULT, change_id, principal())

    assert work(db, step).error_code == "change_request_stale"


@pytest.mark.parametrize("decide", [crs.approve, crs.reject])
@pytest.mark.parametrize("generations", [1, 3])
def test_nobody_decides_a_request_made_with_a_key_they_issued(db, decide, generations):
    """Directly, or through keys that were issued with such a key; also when a key in between was revoked."""
    issuers = ["dashboard:usr_alice", *(f"key_{n}" for n in range(1, generations))]
    add(db, *(key_row(f"key_{n}", issued_by_key_id=issuer) for n, issuer in enumerate(issuers, start=1)))
    if generations > 1:
        change(db, TenantApiKey, TenantApiKey.key_id, "key_1", revoked=True, status="revoked")
    change_id = ask(db, by_key(f"key_{generations}")).change_request.change_id
    with pytest.raises(crs.ChangeRequestError) as refused:
        work(db, lambda s: decide(s, DEFAULT, change_id, principal("alice")))
    assert (refused.value.code, refused.value.status_code) == ("change_request_self_approval_forbidden", 403)
    assert stored(db, change_id).status == "pending" and new_keys(db) == []
    assert work(db, lambda s: decide(s, DEFAULT, change_id, principal())).status == ("executed" if decide is crs.approve else "rejected")


def created_by(key_id: str, user_id: str = "", actor_key_id: str = "") -> GovernanceEvent:
    """The creation event as v1.6.5 wrote it."""
    return GovernanceEvent(event_type="api_key.created", tenant_id=HOME, user_id=user_id, decision="created", reason=f"API key {key_id} created.",
                           details={"key_id": key_id, "actor_key_id": actor_key_id})


@pytest.mark.parametrize("through_a_key", [False, True])
def test_the_creator_of_a_key_without_an_issuer_is_read_from_its_event(db, through_a_key):
    """Keys from before v1.6.6: the column is empty, the creation event names the account or the key."""
    add(db, key_row("key_old"), created_by("key_old", user_id="user:alice"))
    if through_a_key:
        add(db, key_row("key_older"), created_by("key_older", actor_key_id="key_old"))
    change_id = ask(db, by_key("key_older" if through_a_key else "key_old")).change_request.change_id
    with pytest.raises(crs.ChangeRequestError) as refused:
        approve(db, change_id, principal("alice"))
    assert refused.value.code == "change_request_self_approval_forbidden" and new_keys(db) == []
    assert approve(db, change_id).status == "executed"


@pytest.mark.parametrize("issuer", [None, "cli", "dashboard:usr_alicette", "key_gone", "key_loop"])
def test_a_key_of_somebody_else_can_be_decided(db, issuer):
    add(db, key_row("key_loop", issued_by_key_id="key_asking"), key_row("key_asking", issued_by_key_id=issuer))
    change_id = ask(db, by_key("key_asking")).change_request.change_id
    assert approve(db, change_id, principal("alice")).status == "executed"


def test_a_request_from_a_dashboard_without_sign_in_cannot_be_approved_later(db):
    who = (ApiKeyActor.from_principal(LOCAL_ADMIN, "dashboard-admin"), crs.Requester.from_principal(LOCAL_ADMIN, "dashboard-admin"))
    change_id = ask(db, who).change_request.change_id
    approve(db, change_id)
    assert_failed(db, change_id, "change_request_stale")


# --- the two deadlines -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("ttl_hours", [24, 72])
def test_the_request_never_outlives_the_key(db, monkeypatch, ttl_hours):
    config = settings(dual_control_request_ttl_hours=ttl_hours)
    row = ask(db, by_user(), config, expires_in_days=1).change_request
    deadline = datetime.fromisoformat(row.payload["expires_at"])
    assert row.expires_at == deadline
    monkeypatch.setattr(crs, "_now", lambda: deadline)  # both end at this instant: the request ends first
    with pytest.raises(crs.ChangeRequestError) as refused:
        approve(db, row.change_id, principal(reauth_at=deadline), config)
    assert (refused.value.code, refused.value.status_code) == ("change_request_expired", 409)
    assert stored(db, row.change_id).status == "expired" and new_keys(db) == []


@pytest.mark.parametrize(("offset", "status"), [(-SECOND, "executed"), (SECOND, "expired")])
def test_one_second_before_and_after_the_deadline(db, monkeypatch, offset, status):
    row = ask(db, by_user(), expires_in_days=1).change_request
    monkeypatch.setattr(crs, "_now", lambda: datetime.fromisoformat(row.payload["expires_at"]) + offset)
    try:
        approve(db, row.change_id)
    except crs.ChangeRequestError as exc:
        assert exc.code == "change_request_expired"
    assert stored(db, row.change_id).status == status
    assert len(new_keys(db)) == (status == "executed")


def test_a_key_that_expires_while_it_is_approved_is_stale(db, monkeypatch):
    row = ask(db, by_user(), expires_in_days=1).change_request
    deadline = datetime.fromisoformat(row.payload["expires_at"])
    real = crs.lock_issuer

    async def slow_lock(session, issued_by):
        monkeypatch.setattr(crs, "_now", lambda: deadline)
        await real(session, issued_by)

    monkeypatch.setattr(crs, "lock_issuer", slow_lock)
    approve(db, row.change_id)
    assert_failed(db, row.change_id, "change_request_stale")


# --- the hash and the key leave the service nowhere --------------------------------------------------------------------


def test_every_view_shows_the_listed_fields_only(db):
    outcome = ask(db)
    key_hash = outcome.change_request.payload["key_hash"]
    body = crs.pending_response(outcome)
    assert set(body["change_request"]["payload"]) == PUBLIC
    cancelled = ask(db).change_request
    rows = [outcome.change_request, approve(db, outcome.change_request.change_id),
            work(db, lambda s: crs.cancel(s, DEFAULT, cancelled.change_id, by_key()[1]))]
    for row in (*rows, *work(db, crs.list_change_requests)):
        view = crs.to_dict(row)
        assert set(view["payload"]) == PUBLIC and "key_hash" not in json.dumps(view)
    shown = json.dumps([body, *(crs.to_dict(row) for row in rows)])
    assert key_hash not in shown and outcome.one_time_secret not in shown
    everything = dump(db, skip={("change_requests", "payload"), ("tenant_api_keys", "key_hash")})
    assert key_hash not in everything and outcome.one_time_secret not in everything


def test_the_other_actions_still_show_their_payload():
    payload = {"purge_id": "purge_1", "plan_digest": "d", "confirm": True}
    row = ChangeRequest(change_id="chg_1", action=crs.RETENTION_APPLY, target_ref="purge:purge_1", payload=payload, status="pending")
    assert crs.to_dict(row)["payload"] == payload
    row.action = "an.unknown.action"
    assert crs.to_dict(row)["payload"] == {}


def test_the_engine_never_quotes_parameters(monkeypatch):
    monkeypatch.setattr(postgres, "engine", None)
    monkeypatch.setattr(postgres, "SessionLocal", None)
    engine = postgres.init_engine(SimpleNamespace(postgres_dsn="sqlite+aiosqlite:///:memory:"))

    async def failing():
        async with engine.connect() as connection:
            await connection.execute(text("SELECT :value FROM missing_table"), {"value": "stored-value"})

    with pytest.raises(OperationalError) as failed:
        asyncio.run(failing())
    assert "stored-value" not in str(failed.value) and "hide_parameters" in str(failed.value)


# --- failures ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("same", ["key_id", "key_hash"])
def test_a_key_that_exists_already_is_a_conflict(db, monkeypatch, same):
    row = ask(db).change_request
    monkeypatch.setattr(crs, "issue_api_key", None)  # found before anything is written
    add(db, key_row(**{"key_id": "key_taken", same: row.payload[same]}))
    approve(db, row.change_id)
    failed = assert_failed(db, row.change_id, "api_key_conflict")
    assert failed.result["error"]["message"] == "A key with the same identity already exists."


def test_a_conflict_found_by_the_database_is_the_same_error(db, monkeypatch, caplog):
    row = ask(db).change_request
    real = crs.issue_api_key

    async def after_another_writer(session, **options):
        session.add(key_row("key_taken", key_hash=row.payload["key_hash"]))
        await session.flush()
        return await real(session, **options)

    monkeypatch.setattr(crs, "issue_api_key", after_another_writer)
    with caplog.at_level(logging.DEBUG, logger="app"):
        approve(db, row.change_id)
    failed = assert_failed(db, row.change_id, "api_key_conflict")
    assert failed.result["error"]["message"] == "A key with the same identity already exists."
    assert row.payload["key_hash"] not in caplog.text + json.dumps(crs.to_dict(failed))


def refuse_event(factory, event_type: str) -> None:
    async def step(session):
        await session.execute(text(
            f"CREATE TRIGGER refuse BEFORE INSERT ON governance_events WHEN NEW.event_type = '{event_type}' "
            "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"))
        await session.commit()

    work(factory, step)


@pytest.mark.parametrize("event_type", ["api_key.created", "change_request.executed"])
def test_no_key_without_its_events(db, event_type):
    change_id = ask(db).change_request.change_id
    refuse_event(db, event_type)
    approve(db, change_id)
    assert_failed(db, change_id, crs.EXECUTION_ERROR)


LOST = OperationalError("COMMIT", {}, Exception("connection lost, values: unique-text-of-the-database"))


def lose_commit(session, number: int, when: str) -> None:
    """The ``number``-th commit of ``session`` raises ``before`` or ``after`` the database has it."""
    real, seen = session.commit, []

    async def commit():
        seen.append(1)
        if len(seen) != number:
            return await real()
        if when == "after":
            await real()
        raise LOST

    session.commit = commit


def approve_with_lost_commit(factory, change_id: str, when: str, number: int = 2) -> ChangeRequest:
    async def step(session):
        lose_commit(session, number, when)
        return await crs.approve(session, DEFAULT, change_id, principal())

    return work(factory, step)


def test_a_commit_that_never_arrived_is_a_failure(db, caplog):
    row = ask(db).change_request
    result = approve_with_lost_commit(db, row.change_id, "before")
    assert (result.status, result.error_code) == ("failed", crs.EXECUTION_ERROR)
    failed = assert_failed(db, row.change_id, crs.EXECUTION_ERROR)
    assert failed.result["error"]["message"] == crs.EXECUTION_ERROR_MESSAGE
    assert "OperationalError" in caplog.text
    assert "unique-text" not in caplog.text and row.payload["key_hash"] not in caplog.text


def test_a_failure_inside_the_commit_is_a_failure(db, monkeypatch):
    """The audit chain writes in ``before_commit``: the transaction ends before COMMIT is sent."""
    change_id = ask(db).change_request.change_id
    real = audit_chain._append_all

    def refuse(session, pending):
        if any(getattr(row, "event_type", "") == "change_request.executed" for _, row in pending):
            raise LOST
        return real(session, pending)

    monkeypatch.setattr(audit_chain, "_append_all", refuse)
    approve(db, change_id)
    assert_failed(db, change_id, crs.EXECUTION_ERROR)


def test_a_commit_that_arrived_is_a_success(db):
    outcome = ask(db)
    change_id = outcome.change_request.change_id
    result = approve_with_lost_commit(db, change_id, "after")
    row, [key] = stored(db, change_id), new_keys(db)
    assert result.status == row.status == "executed" and row.error_code == "" and "error" not in row.result
    assert key.key_hash == auth.hash_api_key(outcome.one_time_secret)
    assert [event.event_type for event in events(db, "change_request.")] == [
        "change_request.created", "change_request.approved", "change_request.executed"]


@pytest.mark.parametrize("key_exists", [True, False])
def test_the_request_and_the_key_are_both_looked_up(db, key_exists):
    """Neither row alone is believed: a key with an open request is recorded, a finished request without key is not."""
    row = ask(db).change_request

    async def step(session):
        real, seen = session.commit, []

        async def commit():
            seen.append(1)
            if len(seen) == 1:
                return await real()
            async with db() as other:
                if key_exists:
                    await session.rollback()
                    other.add(key_row(row.payload["key_id"], tenant_id=TARGET, key_hash=row.payload["key_hash"]))
                else:
                    await real()
                    await other.execute(delete(TenantApiKey).where(TenantApiKey.key_id == row.payload["key_id"]))
                await other.commit()
            raise LOST

        session.commit = commit
        return await crs.approve(session, DEFAULT, row.change_id, principal())

    if key_exists:
        assert work(db, step).status == stored(db, row.change_id).status == "executed"
        return
    with pytest.raises(crs.ChangeRequestError) as unknown:
        work(db, step)
    assert unknown.value.code == "change_request_outcome_unknown"


class NoDatabase:
    def __init__(self, *args, **kwargs) -> None:
        raise LOST


@pytest.mark.parametrize(("when", "status", "keys"), [("before", "approved", 0), ("after", "executed", 1)])
def test_no_conclusion_while_the_database_cannot_be_asked(db, monkeypatch, when, status, keys):
    change_id = ask(db).change_request.change_id
    with monkeypatch.context() as patch:
        patch.setattr(crs, "AsyncSession", NoDatabase)
        with pytest.raises(crs.ChangeRequestError) as unknown:
            approve_with_lost_commit(db, change_id, when)
    assert (unknown.value.code, unknown.value.status_code) == ("change_request_outcome_unknown", 503)
    assert "unique-text" not in unknown.value.message
    assert (stored(db, change_id).status, len(new_keys(db))) == (status, keys)
    assert not events(db, "change_request.failed")
    sweep(db, after=timedelta(minutes=11))
    if when == "before":
        assert_failed(db, change_id, "change_request_interrupted")
    else:
        assert stored(db, change_id).status == "executed" and len(new_keys(db)) == 1


def test_a_failure_that_cannot_be_recorded_is_closed_later(db, monkeypatch):
    change_id = ask(db).change_request.change_id
    change(db, Tenant, Tenant.tenant_id, TARGET, status="disabled")
    with monkeypatch.context() as patch:
        patch.setattr(crs, "AsyncSession", NoDatabase)
        with pytest.raises(crs.ChangeRequestError) as unknown:
            approve(db, change_id)
    assert unknown.value.code == "change_request_outcome_unknown"
    assert stored(db, change_id).status == "approved" and new_keys(db) == []


# --- the sweep ---------------------------------------------------------------------------------------------------------


def interrupted(factory) -> ChangeRequest:
    """A request whose process stopped right after the approval was committed."""

    class Stopped(BaseException):
        pass

    row = ask(factory).change_request

    async def step(session):
        real = session.commit

        async def commit():
            await real()
            raise Stopped

        session.commit = commit
        await crs.approve(session, DEFAULT, row.change_id, principal())

    with pytest.raises(Stopped):
        work(factory, step)
    assert stored(factory, row.change_id).status == "approved"
    return row


def set_decided(factory, change_id: str, moment: datetime) -> None:
    change(factory, ChangeRequest, ChangeRequest.change_id, change_id, decided_at=moment)


def test_an_interrupted_request_is_closed_after_ten_minutes(db):
    row = interrupted(db)
    moment = datetime.now(timezone.utc)
    for age, status in ((TEN_MINUTES - SECOND, "approved"), (TEN_MINUTES, "approved"), (TEN_MINUTES + SECOND, "failed")):
        set_decided(db, row.change_id, moment - age)
        assert work(db, lambda s: crs.expire_stale(s, DEFAULT, now=moment)) == 0  # counts expired requests only
        assert stored(db, row.change_id).status == status, age
    assert_failed(db, row.change_id, "change_request_interrupted")
    [failed] = events(db, "change_request.failed")
    assert (failed.user_id, failed.details["error_code"]) == ("system:change_requests", "change_request_interrupted")
    sweep(db, after=timedelta(minutes=30))
    assert len(events(db, "change_request.failed")) == 1
    assert approve(db, ask(db).change_request.change_id).status == "executed"  # it can be requested again


def test_the_sweep_never_calls_a_request_with_a_key_interrupted(db):
    row = interrupted(db)
    add(db, key_row(row.payload["key_id"], tenant_id=TARGET, key_hash=row.payload["key_hash"]))
    sweep(db, after=timedelta(minutes=11))
    closed = stored(db, row.change_id)
    assert (closed.status, closed.error_code) == ("executed", "") and closed.executed_at is not None
    assert closed.result["execution"] == crs.to_dict(closed)["payload"]
    assert events(db, "change_request.failed") == [] and len(events(db, "change_request.executed")) == 1


def test_the_sweep_concludes_nothing_when_the_key_cannot_be_looked_up(db, monkeypatch):
    row = interrupted(db)

    async def lost(session, payload):
        raise LOST

    with monkeypatch.context() as patch:
        patch.setitem(crs.SPECS, ACTION, replace(crs.SPECS[ACTION], applied=lost))
        sweep(db, after=timedelta(minutes=11))
    assert stored(db, row.change_id).status == "approved" and events(db, "change_request.failed") == []
    sweep(db, after=timedelta(minutes=11))
    assert_failed(db, row.change_id, "change_request_interrupted")


@pytest.mark.parametrize("payload", [{}, {"key_id": "key_x"}, ["key_id"]], ids=str)
def test_a_damaged_request_does_not_keep_the_others_open(db, payload, caplog):
    damaged, sound = interrupted(db), interrupted(db)
    due = ask(db).change_request
    change(db, ChangeRequest, ChangeRequest.change_id, damaged.change_id, payload=payload)
    with caplog.at_level(logging.ERROR, logger="app"):
        assert sweep(db, after=timedelta(days=60)) == 1
    assert damaged.change_id in caplog.text and sound.change_id not in caplog.text
    assert [stored(db, row.change_id).status for row in (damaged, sound, due)] == ["approved", "failed", "expired"]
    assert approve(db, ask(db).change_request.change_id).status == "executed"  # new requests sweep as well
    views = [crs.to_dict(row) for row in work(db, lambda s: crs.list_change_requests(s))]
    assert len(views) == 4 and all(set(view["payload"]) <= PUBLIC for view in views)


def test_the_sweep_needs_no_second_connection(db):
    """With one connection in the pool: the caller gives its own back before each request gets a session."""
    rows = [interrupted(db), interrupted(db)]

    async def scenario():
        engine = create_async_engine(db.kw["bind"].url, poolclass=AsyncAdaptedQueuePool, pool_size=1, max_overflow=0, pool_timeout=1)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await crs.expire_stale(session, DEFAULT, now=datetime.now(timezone.utc) + timedelta(minutes=11))
        await engine.dispose()

    asyncio.run(scenario())
    assert [stored(db, row.change_id).status for row in rows] == ["failed", "failed"]


DAMAGED_RESULTS = [["requester"], "text", {"requester": ["user"]}, {"requester": "alice", "error": "text", "execution": [1]}]


@pytest.mark.parametrize("result", DAMAGED_RESULTS, ids=str)
@pytest.mark.parametrize("status", ["pending", "approved"])
def test_a_damaged_result_blocks_nobody(site, status, result):
    db = site.db
    row = ask(db).change_request
    change(db, ChangeRequest, ChangeRequest.change_id, row.change_id, result=result, status=status, decided_at=datetime.now(timezone.utc))
    view = crs.to_dict(stored(db, row.change_id))
    assert (view["execution"], view["error"]) == ({}, {}) and crs.requester_user_id(stored(db, row.change_id)) == ""
    assert approve(db, ask(db).change_request.change_id).status == "executed"
    site.sign_in(role="admin", username="bob")
    for page in (PAGE, "/dashboard/governance"):
        assert site.client.get(page).status_code == 200


@pytest.mark.parametrize("payload", [{}, ["key_id"], "text"], ids=str)
def test_approving_a_damaged_request_ends_it_without_a_key(db, payload):
    change_id = ask(db).change_request.change_id
    change(db, ChangeRequest, ChangeRequest.change_id, change_id, payload=payload)
    assert approve(db, change_id).status == "failed"
    assert stored(db, change_id).status == "failed" and new_keys(db) == []


@pytest.mark.parametrize("column", ["key_id", "key_hash"])
def test_only_the_requested_key_itself_counts_as_executed(db, column):
    row = interrupted(db)
    values = {"key_id": row.payload["key_id"], "key_hash": row.payload["key_hash"], column: "another"}
    add(db, key_row(**values))
    sweep(db, after=timedelta(minutes=11))
    assert_failed(db, row.change_id, "change_request_interrupted")


def test_a_request_closed_during_its_execution_creates_no_key(db, monkeypatch):
    change_id = ask(db).change_request.change_id
    real = crs.issue_api_key

    async def after_a_long_wait(session, **options):
        async with db() as other:
            await crs.expire_stale(other, DEFAULT, now=datetime.now(timezone.utc) + timedelta(minutes=11))
        return await real(session, **options)

    monkeypatch.setattr(crs, "issue_api_key", after_a_long_wait)
    assert approve(db, change_id).error_code == "change_request_interrupted"
    assert_failed(db, change_id, "change_request_interrupted")
    assert len(events(db, "change_request.failed")) == 1


# --- the five actions that commit themselves ---------------------------------------------------------------------------

OTHER_ACTIONS = [action for action in crs.ACTIONS if action != ACTION]


def pending_row(factory, action: str) -> str:
    now = datetime.now(timezone.utc)
    row = ChangeRequest(
        change_id=f"chg_{action}", action=action, target_ref="x:1", tenant_id=None, payload={}, payload_digest="d", status="pending",
        requested_by="user:alice", requested_reason="", requested_at=now, expires_at=now + DAY, error_code="",
        result={"requester": by_user()[1].as_dict()})
    add(factory, row)
    return row.change_id


async def _nothing(*args):
    return None


@pytest.mark.parametrize("action", OTHER_ACTIONS)
def test_an_unexpected_error_is_stored_as_a_fixed_text_for_every_action(db, monkeypatch, caplog, action):
    async def broken(*args):
        raise RuntimeError("unique-text-of-the-error")

    monkeypatch.setitem(crs.SPECS, action, replace(crs.SPECS[action], check=_nothing, execute=broken))
    change_id = pending_row(db, action)
    approve(db, change_id)
    row = stored(db, change_id)
    assert (row.status, row.error_code) == ("failed", crs.EXECUTION_ERROR)
    assert row.result["error"] == {"code": crs.EXECUTION_ERROR, "message": crs.EXECUTION_ERROR_MESSAGE}
    assert "unique-text-of-the-error" in caplog.text  # as before, for the operator


@pytest.mark.parametrize("action", OTHER_ACTIONS)
def test_a_lost_last_commit_of_the_other_actions_is_unchanged(db, monkeypatch, action):
    assert crs.SPECS[action].atomic is False and crs.SPECS[action].applied is None
    monkeypatch.setitem(crs.SPECS, action, replace(crs.SPECS[action], check=_nothing, execute=_nothing, summary=lambda result: {}))
    change_id = pending_row(db, action)
    with pytest.raises(OperationalError):
        approve_with_lost_commit(db, change_id, "before")
    sweep(db, after=timedelta(days=2))
    assert stored(db, change_id).status == "approved"


# --- the order of the locks (D14) --------------------------------------------------------------------------------------


def test_requester_lock_then_issuer_lock_then_the_checks_then_the_write(db, monkeypatch):
    calls: list[str] = []

    def record(module, name, label):
        real = getattr(module, name)

        async def recorded(session, *args, **kwargs):
            calls.append(label(*args))
            return await real(session, *args, **kwargs)

        monkeypatch.setattr(module, name, recorded)

    record(crs, "_lock_target", lambda action, target: "requester" if target == f"requester:key:{ISSUER}" else "target")
    record(crs, "lock_issuer", lambda issued_by: f"issuer {issued_by}")
    record(crs, "_tenant_is_active", lambda tenant_id: f"check {tenant_id}")
    record(crs, "issue_api_key", lambda: "write")
    change_id = ask(db).change_request.change_id
    assert calls == ["requester", "target"]
    calls.clear()
    approve(db, change_id)
    assert calls == ["requester", f"issuer {ISSUER}", f"check {TARGET}", f"check {HOME}", "write"]


# --- who created the key (D11 with D13) --------------------------------------------------------------------------------


def creation_event(user_id: str = "user:bob", **details) -> GovernanceEvent:
    return GovernanceEvent(id=7, tenant_id=TARGET, user_id=user_id, event_type="api_key.created", decision="created", reason="",
                           details={"key_id": "key_new", **details})


@pytest.mark.parametrize(("issuer", "details", "kind", "label"), [
    ("dashboard:usr_alice", {"requested_by": "user:alice"}, "user", "user:alice"),
    ("dashboard:usr_alice", {}, "user", "user:bob"),  # issued directly: the actor of the event is the creator
    ("dashboard:usr_alice", {"requested_by": ""}, "user", "user:bob"),
    *(("dashboard:usr_alice", {"requested_by": wrong}, "user", "dashboard:usr_alice")
      for wrong in ("alice", "key:key_x", "cli", "user:", "user:a b", "user:Alice", "user:alice\n", ["user:alice"], 7)),
    ("key_issuer", {"requested_by": "user:alice"}, "key", "key:key_issuer"),
    ("env", {"requested_by": "user:alice"}, "env", api_key_provenance.ENV_LABEL),
    ("cli", {"requested_by": "user:alice"}, "cli", "cli"),
    ("auth_disabled", {"requested_by": "user:alice"}, "unknown", "unknown"),
])
def test_the_requester_is_the_creator_not_the_approver(issuer, details, kind, label):
    creator = api_key_provenance.creator_from_issuer(issuer, creation_event(**details))
    assert (creator.kind, creator.label, creator.event_id) == (kind, label, 7)
    if kind != "unknown" and kind != "env":
        assert creator.actor == label


def test_the_cli_the_audit_and_operations_agree_on_the_creator(db, capsys):
    for who in (by_user("alice"), by_key(), by_environment()):
        approve(db, ask(db, who).change_request.change_id)
    issuers = {key.key_id: key.issued_by_key_id for key in new_keys(db)}
    env_key = next(key_id for key_id, issuer in issuers.items() if issuer == "env")

    def cli(*argv: str) -> dict:
        assert api_keys_cli.main(argv, settings=DEFAULT, session_factory=db) == 0
        return json.loads(capsys.readouterr().out)

    listed = cli("list", "--tenant", TARGET)["api_keys"]
    assert {issuers[item["key_id"]]: item["created_by"]["label"] for item in listed} == {
        "dashboard:usr_alice": "user:alice", ISSUER: f"key:{ISSUER}", "env": api_key_provenance.ENV_LABEL}
    assert [item["key_id"] for item in cli("list", "--created-by", "env")["api_keys"]] == [env_key]
    check = work(db, operations._env_created_api_keys_check)
    assert (check.status, check.metadata["key_ids"]) == ("warn", [env_key])
    scope = cli("audit-scope")
    assert {item["key_id"] for item in scope["database_keys"]["keys"]} == {ISSUER, *issuers}
    assert set(work(db, operations._platform_api_keys_check).metadata["key_ids"]) == {ISSUER, *issuers}
    # The approver is an account and the requester only asked: no key acted on the target tenant.
    assert all(TARGET not in item["event_tenant_ids"] for item in scope["cross_tenant_activity"]["keys"])


# --- pages and API -----------------------------------------------------------------------------------------------------

PAGE = "/dashboard/change-requests"


@pytest.fixture
def site(client, session_factory, signed_in):
    """The application on the shared in-memory database of the ``client`` fixture."""
    add(session_factory, *(Tenant(tenant_id=name, display_name=name, status="active") for name in (HOME, TARGET)), key_row(ISSUER))
    return SimpleNamespace(client=client, db=session_factory, sign_in=signed_in)


def _account(user) -> tuple[ApiKeyActor, crs.Requester]:
    who = principal(user.username, user_id=user.user_id)
    return ApiKeyActor.from_principal(who, who.actor), crs.Requester.from_principal(who, who.actor)


def test_the_pages_from_request_to_key(site):
    alice = site.sign_in(role="admin", username="alice")
    outcome = ask(site.db, _account(alice))
    change_id, key_hash = outcome.change_request.change_id, outcome.change_request.payload["key_hash"]
    own = site.client.post(f"{PAGE}/{change_id}/approve", follow_redirects=False)
    assert (own.status_code, own.json()["error"]["code"]) == (403, "change_request_self_approval_forbidden")
    site.sign_in(role="tenant_admin", tenant_id=TARGET, username="eve")
    assert change_id not in site.client.get(PAGE).text
    refused = site.client.post(f"{PAGE}/{change_id}/approve", follow_redirects=False)
    assert refused.status_code == 403 and stored(site.db, change_id).status == "pending"
    site.sign_in(role="admin", username="bob")
    page = site.client.get(PAGE).text
    assert change_id in page and outcome.change_request.payload["key_id"] in page
    done = site.client.post(f"{PAGE}/{change_id}/approve", follow_redirects=False)
    assert done.status_code == 303 and "approved%20and%20executed" in done.headers["location"]
    [key] = new_keys(site.db)
    assert key.issued_by_key_id == f"dashboard:{alice.user_id}"
    governance = site.client.get(f"/dashboard/governance?tenant_id={TARGET}").text
    cell = governance.split('data-testid="api-key-creator"')[1].split("</td>")[0]
    assert "user:alice" in cell and "user:bob" not in cell
    for shown in (page, governance, site.client.get(PAGE).text, site.client.get("/v1/change-requests").text):
        assert key_hash not in shown and outcome.one_time_secret not in shown
    site.sign_in(role="tenant_admin", tenant_id=TARGET, username="mallory")
    tenant_page = site.client.get("/dashboard/governance").text
    cell = tenant_page.split('data-testid="api-key-creator"')[1].split("</td>")[0]
    assert "platform" in cell and "user:alice" not in tenant_page and "user:bob" not in tenant_page


def test_the_page_names_a_stale_request(site):
    outcome = ask(site.db)
    change_id = outcome.change_request.change_id
    change(site.db, Tenant, Tenant.tenant_id, HOME, status="disabled")
    site.sign_in(role="admin", username="bob")
    response = site.client.post(f"{PAGE}/{change_id}/approve", follow_redirects=False)
    assert response.status_code == 303
    assert "approved%20but%20execution%20failed" in response.headers["location"] and "change_request_stale" in response.headers["location"]
    assert_failed(site.db, change_id, "change_request_stale")
    assert "change_request_stale" in site.client.get(response.headers["location"]).text


def test_the_page_says_when_the_result_is_unknown(site, monkeypatch):
    change_id = ask(site.db).change_request.change_id
    change(site.db, Tenant, Tenant.tenant_id, HOME, status="disabled")
    site.sign_in(role="admin", username="bob")
    monkeypatch.setattr(crs, "AsyncSession", NoDatabase)
    response = site.client.post(f"{PAGE}/{change_id}/approve", follow_redirects=False)
    assert response.status_code == 303 and "change_request_outcome_unknown" in response.headers["location"]
    assert stored(site.db, change_id).status == "approved"


def test_the_api_shows_the_request_to_the_platform_only(site, monkeypatch):
    first, second = ask(site.db), ask(site.db)
    change_id = first.change_request.change_id
    tenant_key = "rg_" + "tenant-admin-of-the-target"
    platform_key = "rg_" + "requesting-platform-key"
    add(site.db, key_row("key_eve", tenant_id=TARGET, role="tenant_admin", key_hash=auth.hash_api_key(tenant_key)))
    change(site.db, TenantApiKey, TenantApiKey.key_id, ISSUER, key_hash=auth.hash_api_key(platform_key))
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()

    def call(method: str, path: str, key: str):
        return site.client.request(method, path, headers={"X-API-Key": key})

    assert call("GET", "/v1/change-requests", tenant_key).json() == {"change_requests": [], "count": 0}
    for method, path in (("GET", ""), ("POST", "/cancel")):
        hidden = call(method, f"/v1/change-requests/{change_id}{path}", tenant_key)
        assert (hidden.status_code, hidden.json()["error"]["code"]) == (404, "change_request_not_found")
    answers = [call("GET", "/v1/change-requests", platform_key), call("GET", f"/v1/change-requests/{change_id}", platform_key),
               call("POST", f"/v1/change-requests/{change_id}/cancel", platform_key)]
    assert [answer.status_code for answer in answers] == [200, 200, 200]
    assert answers[0].json()["count"] == 2 and answers[2].json()["status"] == "cancelled"
    assert set(answers[1].json()["payload"]) == PUBLIC
    for answer in answers:
        for outcome in (first, second):
            assert outcome.change_request.payload["key_hash"] not in answer.text and outcome.one_time_secret not in answer.text
    waiting = call("GET", "/v1/change-requests", second.one_time_secret)
    assert (waiting.status_code, waiting.json()["error"]["code"]) == (401, "invalid_api_key")


def test_the_session_of_the_service_is_the_one_the_tests_replace():
    """``NoDatabase`` stands in for the new session: this fails when the service opens it in another way."""
    assert crs.AsyncSession is AsyncSession and api_key_admin.lock_issuer is crs.lock_issuer
