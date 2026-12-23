"""v1.6.6 P3a.2: who issued a key, one transaction for a key and its event, and a revocation that happens once (plan
D11, D10 for issued keys, D14 for single keys).

Every write is checked in a new session. The failures are real database errors: a trigger refuses the governance event
of one type. The Postgres part (``@pytest.mark.postgres``) covers two revocations at the same time and the row IDs that
do not fit the primary key column."""

from __future__ import annotations

import asyncio
import logging
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from logging.config import fileConfig
from datetime import datetime, timedelta, timezone
from pathlib import Path

import grimp
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.jobs import api_keys as api_keys_cli
from app.models.audit_chain import AuditChainEntry
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin as admin
from app.services import api_key_provenance as provenance
from app.services import audit_log, auth
from app.services.access.principal import LOCAL_ADMIN, Principal
from app.services.api_key_admin import ApiKeyActor, ApiKeyAdminError
from app.services.auth import AuthContext
from tests import postgres_helpers as pg

ROOT = Path(__file__).resolve().parents[1]
OWN = "t-own"
OTHER = "t-other"
DAY = timedelta(days=1)
PLATFORM = ("admin", "super_admin")
NOT_PLATFORM = tuple(role for role in auth.API_KEY_ROLES if role not in PLATFORM)


def _ctx(role: str = "admin", key_id: str = "key_caller", source: str = "db", tenant_id: str = OWN) -> AuthContext:
    return AuthContext(enabled=True, tenant_id=tenant_id, role=role, key_id=key_id, source=source)


def _user(role: str = "admin", tenant_id: str | None = None) -> ApiKeyActor:
    principal = Principal(user_id="usr_alice01", username="alice", role=role, tenant_id=tenant_id, session_id="s",
                          auth_method="password", reauth_at=None)
    return ApiKeyActor.from_principal(principal, principal.actor)


KEY = ApiKeyActor.from_auth(_ctx())
CLI = ApiKeyActor(kind="cli", role="admin", tenant_id=None, label="cli", is_platform=True)
AUTH_OFF = ApiKeyActor.from_auth(AuthContext(enabled=False))
# actor -> (issued_by_key_id, creator kind, creator label)
ISSUERS = {
    "platform key": (KEY, "key_caller", "key", "key:key_caller"),
    "tenant_admin key": (ApiKeyActor.from_auth(_ctx("tenant_admin")), "key_caller", "key", "key:key_caller"),
    "environment key": (ApiKeyActor.from_auth(_ctx(key_id="legacy", source="env")), "env", "env", provenance.ENV_LABEL),
    "cli": (CLI, "cli", "cli", "cli"),
    "dashboard user": (_user(), "dashboard:usr_alice01", "user", "user:alice"),
    "dashboard tenant user": (_user("tenant_admin", OWN), "dashboard:usr_alice01", "user", "user:alice"),
    "dashboard sign-in off": (
        ApiKeyActor.from_principal(LOCAL_ADMIN, "dashboard-admin"), "dashboard:local-admin", "user", "dashboard-admin"),
    "authentication off": (AUTH_OFF, "auth_disabled", "unknown", "unknown"),
}
issuers = pytest.mark.parametrize(("actor", "issuer", "kind", "label"), ISSUERS.values(), ids=ISSUERS.keys())


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _key(key_id: str, *, tenant_id: str = OWN, role: str = "viewer", **columns) -> TenantApiKey:
    return TenantApiKey(**{"key_id": key_id, "tenant_id": tenant_id, "name": f"name of {key_id}", "key_prefix": "rg_abcde",
                           "key_hash": auth.hash_api_key(key_id), "role": role, "status": "active", "revoked": False, **columns})


def _tenant(tenant_id: str) -> Tenant:
    return Tenant(tenant_id=tenant_id, display_name=tenant_id, status="active")


def _work(factory, work):
    """``work(session)`` in a new session."""

    async def scenario():
        async with factory() as session:
            return await work(session)

    return asyncio.run(scenario())


def _add(factory, *rows) -> None:
    async def work(session):
        session.add_all(rows)
        await session.commit()

    _work(factory, work)


@pytest.fixture
def db(session_factory):
    _add(session_factory, _tenant(OWN), _tenant(OTHER))
    return session_factory


def _issue(factory, actor=AUTH_OFF, **options):
    options = {"tenant_id": OWN, "name": "new key", "role": "viewer", **options}
    return _work(factory, lambda session: admin.issue_api_key(session, actor=actor, **options))


def _revoke(factory, key_id, actor=AUTH_OFF, **options):
    return _work(factory, lambda session: admin.revoke_api_key(session, actor=actor, key_id=key_id, **options))


async def _read_all(session) -> dict[str, list]:
    """Every column of every key and governance event, and the audit chain."""
    async def rows(model, order):
        return [tuple(row) for row in await session.execute(select(*model.__table__.columns).order_by(order))]

    return {
        "keys": await rows(TenantApiKey, TenantApiKey.id),
        "events": await rows(GovernanceEvent, GovernanceEvent.id),
        "chain": await rows(AuditChainEntry, AuditChainEntry.seq),
    }


def _snapshot(factory) -> dict[str, list]:
    return _work(factory, _read_all)


def _events(factory) -> list[dict]:
    names = [column.name for column in GovernanceEvent.__table__.columns]
    return [dict(zip(names, row, strict=True)) for row in _snapshot(factory)["events"]]


def _stored(factory, key_id: str) -> TenantApiKey | None:
    return _work(factory, lambda session: session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == key_id)))


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _creator(factory, key_id: str) -> provenance.KeyCreator:
    async def work(session):
        key = await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == key_id))
        return (await provenance.creators_for_keys(session, [key]))[key_id]

    return _work(factory, work)


def _refuse_events(factory, event_type: str) -> None:
    async def work(session):
        await session.execute(text(
            f"CREATE TRIGGER refuse_event BEFORE INSERT ON governance_events WHEN NEW.event_type = '{event_type}' "
            "BEGIN SELECT RAISE(ABORT, 'event refused'); END"))
        await session.commit()

    _work(factory, work)


def _allow_events(factory) -> None:
    async def work(session):
        await session.execute(text("DROP TRIGGER refuse_event"))
        await session.commit()

    _work(factory, work)


# --- D11: the issuer ------------------------------------------------------------------------------------------------


@issuers
def test_every_new_key_records_its_issuer(db, actor, issuer, kind, label):
    _add(db, _key("key_caller", role="admin"))  # a key that issues must be stored and valid (D14)
    key_id = _issue(db, actor).record.key_id
    assert _stored(db, key_id).issued_by_key_id == issuer == admin.issuer_of(actor)
    creator = _creator(db, key_id)
    [event_id] = [event["id"] for event in _events(db)]
    assert (creator.kind, creator.label, creator.event_id) == (kind, label, event_id)


@issuers
def test_the_column_and_the_event_name_the_same_creator(db, actor, issuer, kind, label):
    """Keys issued from now on look the same in every list as keys that only have their event."""
    _add(db, _key("key_caller", role="admin"))  # a key that issues must be stored and valid (D14)
    key_id = _issue(db, actor).record.key_id
    from_column = _creator(db, key_id)

    async def forget(session):
        (await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == key_id))).issued_by_key_id = None
        await session.commit()

    _work(db, forget)
    assert _creator(db, key_id) == from_column


def _event(key_id: str, *, user_id: str = "", actor_key_id: str | None = None) -> GovernanceEvent:
    details = {"key_id": key_id, "role": "viewer"}
    if actor_key_id is not None:
        details["actor_key_id"] = actor_key_id
    return GovernanceEvent(id=41, tenant_id=OWN, user_id=user_id, run_id="", event_type="api_key.created", decision="created",
                           reason=f"API key {key_id} created.", details=details)


@pytest.mark.parametrize(("issuer", "kind", "label", "actor"), [
    ("key_parent", "key", "key:key_parent", "key:key_parent"),
    ("env", "env", provenance.ENV_LABEL, "key:legacy"),
    ("cli", "cli", "cli", "cli"),
    ("dashboard:usr_1", "user", "dashboard:usr_1", "dashboard:usr_1"),
    ("auth_disabled", "unknown", "unknown", ""),
])
def test_the_column_decides_whatever_the_event_says(issuer, kind, label, actor):
    """The event may name somebody else, or be missing; it only adds its ID (and a Dashboard username)."""
    key = _key("key_child", issued_by_key_id=issuer)
    other = _event("key_child", actor_key_id="key_somebody_else")
    for events, event_id in (([other], 41), ([], None)):
        creator = provenance.attribute_keys([key], events)["key_child"]
        assert (creator.kind, creator.label, creator.actor, creator.event_id) == (kind, label, actor, event_id)
        assert creator.reason == ("no_actor" if issuer == "auth_disabled" else "")


def test_a_key_from_before_the_column_is_still_read_from_its_event():
    key = _key("key_old")
    assert key.issued_by_key_id is None
    events = {"key:key_parent": _event("key_old", actor_key_id="key_parent"), "user:bob": _event("key_old", user_id="user:bob"),
              "cli": _event("key_old", user_id="cli")}
    for label, event in events.items():
        assert provenance.attribute_keys([key], [event])["key_old"].label == label
    assert provenance.attribute_keys([key], [])["key_old"] == provenance.UNKNOWN_NO_EVENT


def test_operations_counts_follow_the_column(db):
    """An environment-created key and an unattributed key are found by the column alone."""
    _add(db, _key("key_env", issued_by_key_id="env"), _key("key_off", issued_by_key_id="auth_disabled"),
         _key("key_cli", issued_by_key_id="cli"), _key("key_child", issued_by_key_id="key_cli"))

    async def work(session):
        env = await provenance.active_env_created_keys(session)
        unattributed = await provenance.active_unattributed_keys(session)
        return [key.key_id for key in env], [(key.key_id, creator.reason) for key, creator in unattributed]

    assert _work(db, work) == (["key_env"], [("key_off", "no_actor")])


# --- D10: expiry of an issued key -----------------------------------------------------------------------------------


def _lifetime(factory, actor=AUTH_OFF, **options) -> timedelta | None:
    """Lifetime of a newly issued key, read from the database; None = never expires. Exact to the call's duration."""
    before = datetime.now(timezone.utc)
    issued = _issue(factory, actor, **options)
    after = datetime.now(timezone.utc)
    expires_at = _utc(_stored(factory, issued.record.key_id).expires_at)
    assert _utc(issued.record.expires_at) == expires_at
    if expires_at is None:
        return None
    days = timedelta(days=round((expires_at - before) / DAY))
    assert before + days <= expires_at <= after + days
    return days


def _refused(factory, actor=AUTH_OFF, **options) -> tuple[str, int]:
    before = _snapshot(factory)
    with pytest.raises(ApiKeyAdminError) as caught:
        _issue(factory, actor, **options)
    assert _snapshot(factory) == before, "a refused request changed the database"
    assert caught.value.message not in {"", caught.value.code}
    return caught.value.code, caught.value.status


@pytest.mark.parametrize("role", PLATFORM)
def test_a_platform_key_always_expires(db, role):
    _add(db, _key("key_caller", role="admin"))  # a key that issues must be stored and valid (D14)
    for actor in (AUTH_OFF, CLI, KEY, _user()):
        assert _lifetime(db, actor, role=role) == 30 * DAY
        assert _lifetime(db, actor, role=role, expires_in_days=90) == 90 * DAY
        assert _refused(db, actor, role=role, expires_in_days=91) == ("expires_too_far", 422)
        assert _refused(db, actor, role=role, expires_in_days=120) == ("expires_too_far", 422)


@pytest.mark.parametrize("role", NOT_PLATFORM)
def test_other_keys_expire_only_on_request(db, role):
    assert _lifetime(db, role=role) is None
    assert _lifetime(db, role=role, expires_in_days=1) == DAY
    assert _lifetime(db, role=role, expires_in_days=365) == 365 * DAY
    for days in (366, 400):
        assert _refused(db, role=role, expires_in_days=days) == ("expires_too_far", 422)


@pytest.mark.parametrize("days", [0, -1, 1.5, "30", True])
def test_a_lifetime_is_a_positive_whole_number(db, days):
    for role in ("viewer", "admin"):
        assert _refused(db, role=role, expires_in_days=days) == ("invalid_expires_in_days", 422)


def test_the_limits_are_the_settings(db, monkeypatch):
    for name, value in (("PLATFORM_API_KEY_DEFAULT_TTL_DAYS", "3"), ("PLATFORM_API_KEY_MAX_TTL_DAYS", "5"), ("API_KEY_MAX_TTL_DAYS", "7")):
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    assert _lifetime(db, role="admin") == 3 * DAY
    assert _refused(db, role="admin", expires_in_days=6) == ("expires_too_far", 422)
    assert _refused(db, role="viewer", expires_in_days=8) == ("expires_too_far", 422)


def test_a_platform_key_does_not_outlive_the_key_that_issues_it(db):
    ends = datetime.now(timezone.utc) + 10 * DAY
    _add(db, _key("key_caller", role="admin", expires_at=ends))
    issued = _issue(db, KEY, role="admin").record.key_id  # the default is shortened
    assert _utc(_stored(db, issued).expires_at) == ends
    assert _refused(db, KEY, role="admin", expires_in_days=11) == ("expires_too_far", 422)
    assert _lifetime(db, KEY, role="admin", expires_in_days=9) == 9 * DAY
    assert _lifetime(db, KEY, role="viewer", expires_in_days=300) == 300 * DAY  # other roles ignore the issuer (Q2)


def test_a_refusal_about_the_role_comes_before_the_lifetime(db):
    tenant_admin = ApiKeyActor.from_auth(_ctx("tenant_admin"))
    assert _refused(db, tenant_admin, role="admin", expires_in_days=0) == ("platform_role_requires_platform_key", 403)
    assert _refused(db, tenant_id="t-missing", expires_in_days=0) == ("tenant_not_found", 404)


def _cli(factory, capsys, *arguments) -> tuple[int, str]:
    code = api_keys_cli.main(list(arguments), session_factory=factory)
    return code, capsys.readouterr().out


def test_cli_keys_follow_the_same_rules(db, capsys):
    before = datetime.now(timezone.utc)
    for role in ("admin", "viewer"):
        code, out = _cli(db, capsys, "create", "--tenant", OWN, "--role", role, "--name", f"{role} key")
        assert code == 0 and '"created_by": {' in out
    keys = {row.role: row for row in _work(db, lambda s: _scalars(s, select(TenantApiKey)))}
    assert {role: key.issued_by_key_id for role, key in keys.items()} == {"admin": "cli", "viewer": "cli"}
    assert keys["viewer"].expires_at is None
    assert before + 30 * DAY <= _utc(keys["admin"].expires_at) <= datetime.now(timezone.utc) + 30 * DAY


async def _scalars(session, statement) -> list:
    return list((await session.scalars(statement)).all())


# --- D14: the key and its event are one commit ----------------------------------------------------------------------


@pytest.mark.parametrize("commit", [True, False])
def test_without_its_event_there_is_no_new_key(db, commit):
    before = _snapshot(db)
    _refuse_events(db, "api_key.created")
    with pytest.raises(IntegrityError, match="event refused"):
        _issue(db, commit=commit)
    assert _snapshot(db) == before
    _allow_events(db)
    assert _stored(db, _issue(db).record.key_id) is not None  # the trigger was the only obstacle


def test_without_its_event_a_key_stays_active(db):
    _add(db, _key("key_active"))
    before = _snapshot(db)
    _refuse_events(db, "api_key.revoked")
    with pytest.raises(IntegrityError, match="event refused"):
        _revoke(db, "key_active")
    assert _snapshot(db) == before
    _allow_events(db)
    assert _revoke(db, "key_active").revoked_key_ids == ("key_active",)


def test_an_event_that_cannot_be_built_leaves_nothing_to_commit(db, monkeypatch):
    """The caller may go on with its session and commit; no key and no revocation may slip in."""
    _add(db, _key("key_active"))
    before = _snapshot(db)

    def broken(*args, **kwargs):
        raise RuntimeError("no event")

    monkeypatch.setattr(admin, "add_governance_event", broken)

    async def work(session):
        with pytest.raises(RuntimeError, match="no event"):
            await admin.issue_api_key(session, actor=AUTH_OFF, tenant_id=OWN, name="n", role="viewer")
        with pytest.raises(RuntimeError, match="no event"):
            await admin.revoke_api_key(session, actor=AUTH_OFF, key_id="key_active")
        await session.commit()

    _work(db, work)
    assert _snapshot(db) == before


def test_the_api_reports_the_failure_and_stores_no_key(client, db):
    before = _snapshot(db)
    _refuse_events(db, "api_key.created")
    with pytest.raises(IntegrityError, match="event refused"):  # the test client raises what a server answers with 500
        client.post(f"/v1/tenants/{OWN}/api-keys", json={"name": "n", "role": "viewer"})
    assert _snapshot(db) == before


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_the_caller_decides_when_commit_is_false(db, finish):
    _add(db, _key("key_active"), _key("key_caller", role="admin"))
    before = _snapshot(db)

    async def work(session):
        issued = await admin.issue_api_key(session, actor=KEY, tenant_id=OWN, name="n", role="viewer", commit=False)
        revoked = await admin.revoke_api_key(session, actor=KEY, key_id="key_active", commit=False)
        assert issued.record.id is not None and issued.record.created_at is not None  # already sent to the database
        assert issued.record.issued_by_key_id == "key_caller" and revoked.revoked_key_ids == ("key_active",)
        seen_inside = await session.scalar(select(func.count()).select_from(GovernanceEvent))
        await getattr(session, finish)()
        return issued.record.key_id, seen_inside

    key_id, seen_inside = _work(db, work)
    assert seen_inside == len(before["events"]) + 2
    after = _snapshot(db)
    if finish == "rollback":
        assert after == before
        return
    assert _stored(db, key_id).key_hash and _stored(db, "key_active").revoked is True
    assert [event["event_type"] for event in _events(db)] == ["api_key.created", "api_key.revoked"]
    assert len(after["chain"]) == 3  # the genesis entry and one per event


# --- D14: a revocation happens once ---------------------------------------------------------------------------------


@pytest.mark.parametrize("commit", [True, False])
def test_revoking_again_changes_nothing(db, commit):
    _add(db, _key("key_active"))
    assert _revoke(db, "key_active", KEY).revoked_key_ids == ("key_active",)
    before = _snapshot(db)
    assert _stored(db, "key_active").revoked_at is not None
    for actor in (KEY, AUTH_OFF, CLI, _user()):
        assert _revoke(db, "key_active", actor, commit=commit).revoked_key_ids == ()
    assert _snapshot(db) == before


def test_a_key_revoked_after_it_was_loaded_is_not_revoked_again(db):
    """The endpoints load the key first; the service must not trust that older copy."""
    _add(db, _key("key_active"))

    async def work(session):
        loaded = await audit_log.get_tenant_api_key(session, tenant_id=OWN, key_id="key_active")
        await session.commit()
        async with db() as another:
            await admin.revoke_api_key(another, actor=KEY, key_id="key_active")
        assert loaded.revoked is False
        result = await admin.revoke_api_key(session, actor=AUTH_OFF, key_id=loaded.key_id)
        return result, loaded.revoked, _utc(loaded.revoked_at)

    result, revoked, revoked_at = _work(db, work)
    assert (result.revoked_key_ids, revoked) == ((), True)
    assert revoked_at == _utc(_stored(db, "key_active").revoked_at)
    assert [event["user_id"] for event in _events(db)] == ["key:key_caller"]


def test_an_expired_key_can_still_be_revoked(db):
    _add(db, _key("key_expired", expires_at=datetime.now(timezone.utc) - DAY))
    assert _revoke(db, "key_expired").revoked_key_ids == ("key_expired",)
    assert _stored(db, "key_expired").revoked is True


def test_the_rules_still_apply_to_a_revoked_key(db):
    _add(db, _key("key_platform", role="admin", status="revoked", revoked=True), _key("key_foreign", tenant_id=OTHER, revoked=True))
    tenant_admin = ApiKeyActor.from_auth(_ctx("tenant_admin"))
    for key_id, code in (("key_platform", "key_managed_by_platform"), ("key_foreign", "cross_tenant_denied")):
        with pytest.raises(ApiKeyAdminError) as caught:
            _revoke(db, key_id, tenant_admin)
        assert (caught.value.code, caught.value.status) == (code, 403)


def test_the_api_answers_a_second_revocation_with_the_first_time(client, db):
    _add(db, _key("key_active"))
    path = f"/v1/tenants/{OWN}/api-keys/key_active/revoke"
    first = client.post(path)
    before = _snapshot(db)
    second = client.post(path)
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json()["revoked"] is True and first.json()["revoked_at"] is not None
    assert datetime.fromisoformat(second.json()["revoked_at"]).replace(tzinfo=None) == datetime.fromisoformat(
        first.json()["revoked_at"]).replace(tzinfo=None)
    assert _snapshot(db) == before


# --- looking a key up by its row ID, and the whole list -------------------------------------------------------------

# Over the column, over 64 bits, over the length Python converts, and digits of other scripts.
NUL = "key_\0first"  # Postgres refuses the character in any text
NOT_A_ROW_ID = [NUL, str(2**31), "9999999999", str(2**63), "9" * 5000, "²", "１", "٣", "-1", "+1", "1_0", " 1", "1.0"]


async def _lookup(session, key_id: str) -> str | None:
    found = await audit_log.get_tenant_api_key(session, tenant_id=OWN, key_id=key_id)
    return found.key_id if found is not None else None


def test_a_row_id_is_plain_digits_that_fit_the_column(db):
    _add(db, *(_key(f"key_{number}") for number in range(3)), _key("key_last", id=2**31 - 1), _key("key_foreign", tenant_id=OTHER, id=77))
    assert _work(db, lambda s: _lookup(s, "1")) == "key_0"
    assert _work(db, lambda s: _lookup(s, "3")) == "key_2"
    assert _work(db, lambda s: _lookup(s, str(2**31 - 1))) == "key_last"
    assert _work(db, lambda s: _lookup(s, "77")) is None
    for value in NOT_A_ROW_ID:
        assert _work(db, lambda s, value=value: _lookup(s, value)) is None, value[:20]


def test_a_key_id_of_digits_is_found_before_a_row_id(db):
    _add(db, _key("key_first"), _key("1"), _key(str(2**63)))
    assert _work(db, lambda s: _lookup(s, "1")) == "1"
    assert _work(db, lambda s: _lookup(s, str(2**63))) == str(2**63)


@pytest.mark.parametrize("value", [str(2**31), str(2**63), "9" * 5000, "%C2%B2", "%EF%BC%91", "key_%00first"],
                         ids=["over 32 bits", "over 64 bits", "5000 digits", "superscript", "full width", "NUL"])
def test_the_api_answers_404_for_a_number_that_is_no_row_id(client, db, value):
    _add(db, _key("key_first"))
    before = _snapshot(db)
    response = client.post(f"/v1/tenants/{OWN}/api-keys/{value}/revoke")
    assert (response.status_code, response.json()) == (404, {"error": {"code": "http_error", "message": "API key not found."}})
    assert _snapshot(db) == before


def test_the_list_shows_every_key_newest_first(client, db):
    """More than the old limit; keys of the same instant keep one order (the later row first)."""
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    _add(db, *(_key(f"key_{n:03d}", created_at=start + timedelta(hours=n // 3)) for n in range(130)),
         _key("key_old_row_new_id", created_at=start - DAY), _key("key_foreign", tenant_id=OTHER))
    expected = [f"key_{n:03d}" for n in reversed(range(130))] + ["key_old_row_new_id"]
    listed = _work(db, lambda s: audit_log.list_tenant_api_keys(s, tenant_id=OWN))
    assert [key.key_id for key in listed] == expected
    response = client.get(f"/v1/tenants/{OWN}/api-keys")
    assert response.status_code == 200 and [item["key_id"] for item in response.json()] == expected
    page = client.get(f"/dashboard/governance?tenant_id={OWN}")
    assert page.status_code == 200
    assert [key_id for key_id in expected if f"name of {key_id}<" not in page.text] == []


# --- the import contract (AGENTS.md 2.3) ----------------------------------------------------------------------------


def test_change_requests_may_import_the_key_service():
    """P3b: ``change_requests`` will call ``issue_api_key``. The contract forbids it to reach the lease, event and
    worker code, so the key service must not reach it either."""
    [contract] = [item for item in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["importlinter"]["contracts"]
                  if "app.services.change_requests" in item.get("source_modules", [])]
    forbidden = contract["forbidden_modules"]
    assert "app.services.finops.leases" in forbidden
    graph = grimp.build_graph("app", cache_dir=None)

    def reached(source: str) -> list[str]:
        return [module for module in forbidden if graph.find_shortest_chains(source, module, as_packages=True)]

    assert reached("app.services.audit_log") != []  # the search does find such chains
    assert reached("app.services.api_key_admin") == []
    graph.add_import(importer="app.services.change_requests", imported="app.services.api_key_admin")
    assert reached("app.services.change_requests") == []


# --- Postgres -------------------------------------------------------------------------------------------------------


@contextmanager
def _logging_unchanged() -> Iterator[None]:
    """Alembic's ``env.py`` configures logging for its own process and disables every existing logger; undo that here,
    or later tests that read the log find nothing."""
    known = [logging.getLogger(), *(item for item in logging.Logger.manager.loggerDict.values() if isinstance(item, logging.Logger))]
    before = [(logger, logger.disabled, logger.level, logger.propagate, logger.handlers[:]) for logger in known]
    try:
        yield
    finally:
        for logger, disabled, level, propagate, handlers in before:
            logger.disabled, logger.propagate, logger.handlers[:] = disabled, propagate, handlers
            logger.setLevel(level)


@pytest.fixture(scope="module")
def migrated_dsn():
    with pg.scratch_database("rh_v166_key_issuer") as dsn:
        with _logging_unchanged():
            pg.alembic(dsn, "upgrade", "head")
        yield dsn


def test_the_migration_leaves_the_log_of_other_tests_alone(caplog):
    """The same call as in ``migrations/env.py``, so the check needs no database."""
    logger, root = logging.getLogger("tests.v166.log_probe"), logging.getLogger()
    before = (root.level, root.handlers[:])
    with _logging_unchanged():
        fileConfig(ROOT / "alembic.ini")
        assert logger.disabled is True
    assert (logger.disabled, root.level, root.handlers) == (False, *before)
    logger.warning("still recorded")
    assert "still recorded" in caplog.text


def _pg_run(dsn: str, scenario):
    async def wrapper():
        engine = create_async_engine(dsn)
        try:
            return await scenario(engine, async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    return pg.run_async(wrapper)


async def _wait_for_lock(engine, pid: int) -> None:
    deadline = asyncio.get_running_loop().time() + 15
    async with engine.connect() as connection:
        while await connection.scalar(text("SELECT wait_event_type FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid}) != "Lock":
            assert asyncio.get_running_loop().time() < deadline, "the second revocation never waited for the first"
            await asyncio.sleep(0.05)


@pytest.mark.postgres
def test_postgres_two_revocations_at_once_are_one(migrated_dsn):
    async def scenario(engine, factory):
        async with factory() as session:
            session.add_all([_tenant(OWN), _key("key_race")])
            await session.commit()
        async with factory() as first, factory() as second:
            loaded = await audit_log.get_tenant_api_key(second, tenant_id=OWN, key_id="key_race")
            pid = await second.scalar(text("SELECT pg_backend_pid()"))
            won = await admin.revoke_api_key(first, actor=KEY, key_id="key_race", commit=False)
            waiting = asyncio.create_task(admin.revoke_api_key(second, actor=AUTH_OFF, key_id="key_race"))
            await _wait_for_lock(engine, pid)
            await first.commit()
            lost = await asyncio.wait_for(waiting, 15)
            seen = loaded.revoked_at
        async with factory() as session:
            key = await session.scalar(select(TenantApiKey).where(TenantApiKey.key_id == "key_race"))
            events = await _scalars(session, select(GovernanceEvent).where(GovernanceEvent.event_type == "api_key.revoked"))
            return won.revoked_key_ids, lost.revoked_key_ids, seen == key.revoked_at, [event.user_id for event in events]

    assert _pg_run(migrated_dsn, scenario) == (("key_race",), (), True, ["key:key_caller"])


@pytest.mark.postgres
def test_postgres_key_and_event_are_one_commit(migrated_dsn):
    async def scenario(engine, factory):
        async with factory() as session:
            session.add_all([_tenant("t-atomic"), _key("key_atomic", tenant_id="t-atomic")])
            await session.commit()
            await session.execute(text("ALTER TABLE governance_events ADD CONSTRAINT refuse_keys CHECK (event_type NOT LIKE 'api_key.%') NOT VALID"))
            await session.commit()
        try:
            async with factory() as session:
                with pytest.raises(DBAPIError, match="refuse_keys"):
                    await admin.issue_api_key(session, actor=CLI, tenant_id="t-atomic", name="n", role="admin")
            async with factory() as session:
                with pytest.raises(DBAPIError, match="refuse_keys"):
                    await admin.revoke_api_key(session, actor=CLI, key_id="key_atomic")
        finally:
            async with factory() as session:
                await session.execute(text("ALTER TABLE governance_events DROP CONSTRAINT refuse_keys"))
                await session.commit()
        async with factory() as session:
            keys = await _scalars(session, select(TenantApiKey).where(TenantApiKey.tenant_id == "t-atomic"))
            return [(key.key_id, key.status, key.revoked, key.revoked_at) for key in keys]

    assert _pg_run(migrated_dsn, scenario) == [("key_atomic", "active", False, None)]


@pytest.mark.postgres
def test_postgres_a_number_outside_the_column_is_no_row_id(migrated_dsn):
    async def scenario(engine, factory):
        async with factory() as session:
            session.add_all([_key("key_pg_row", tenant_id="t-rows"), _key("key_pg_last", tenant_id="t-rows", id=2**31 - 1)])
            await session.commit()
            row_id = await session.scalar(select(TenantApiKey.id).where(TenantApiKey.key_id == "key_pg_row"))
        found = {}
        for value in [str(row_id), str(2**31 - 1), *NOT_A_ROW_ID]:
            async with factory() as session:
                key = await audit_log.get_tenant_api_key(session, tenant_id="t-rows", key_id=value)
                found[value] = key.key_id if key is not None else None
        return str(row_id), found

    row_id, found = _pg_run(migrated_dsn, scenario)
    assert found == {**dict.fromkeys(NOT_A_ROW_ID), row_id: "key_pg_row", str(2**31 - 1): "key_pg_last"}
