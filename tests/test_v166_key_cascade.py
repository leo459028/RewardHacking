"""v1.6.6 P3a.3: revoking a key together with the keys it issued, and the lock an issuing key takes (plan D14; the
shared parts ``lock_issuer``, ``issuer_key_id`` and ``PreparedKey`` of D13).

Every write is checked in a new session. SQLite has one writer and takes no lock, so the claims about two transactions
are only in the Postgres part (``@pytest.mark.postgres``)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.audit_chain import AuditChainEntry
from app.models.base import Base
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin as admin
from app.services import auth
from app.services.access.principal import Principal
from app.services.api_key_admin import ApiKeyActor, ApiKeyAdminError, PreparedKey
from app.services.auth import AuthContext
from tests import postgres_helpers as pg

OWN = "t-own"
OTHER = "t-other"
DAY = timedelta(days=1)
NOT_DELEGABLE = tuple(role for role in auth.API_KEY_ROLES if role not in auth.TENANT_DELEGABLE_ROLES)
LABELS = ("cli", "env", "auth_disabled", "dashboard:usr_alice01", "dashboard:local-admin", "", None)


def _key_actor(key_id: str = "key_caller", role: str = "admin", tenant_id: str = OWN) -> ApiKeyActor:
    return ApiKeyActor.from_auth(AuthContext(enabled=True, tenant_id=tenant_id, role=role, key_id=key_id, source="db"))


def _user(role: str = "admin", tenant_id: str | None = None) -> ApiKeyActor:
    principal = Principal(user_id="usr_alice01", username="alice", role=role, tenant_id=tenant_id, session_id="s",
                          auth_method="password", reauth_at=None)
    return ApiKeyActor.from_principal(principal, principal.actor)


KEY = _key_actor()
TENANT_ADMIN = _key_actor("key_tenant_admin", "tenant_admin")
CLI = ApiKeyActor(kind="cli", role="admin", tenant_id=None, label="cli", is_platform=True)
AUTH_OFF = ApiKeyActor.from_auth(AuthContext(enabled=False))
ENV = ApiKeyActor.from_auth(AuthContext(enabled=True, tenant_id=OWN, role="admin", key_id="legacy", source="env"))


@pytest.fixture(autouse=True)
def _fresh_settings():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _utc(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=timezone.utc) if value is not None and value.tzinfo is None else value


def _key(key_id: str, issued_by: str | None = None, *, tenant_id: str = OWN, role: str = "viewer", **columns) -> TenantApiKey:
    """An active key; its plaintext is its ``key_id``."""
    return TenantApiKey(**{"key_id": key_id, "tenant_id": tenant_id, "name": f"name of {key_id}", "key_prefix": "rg_abcde",
                           "key_hash": auth.hash_api_key(key_id), "role": role, "status": "active", "revoked": False,
                           "issued_by_key_id": issued_by, **columns})


def _revoked(key_id: str, issued_by: str | None = None, **columns) -> TenantApiKey:
    return _key(key_id, issued_by, **{"status": "revoked", "revoked": True, "revoked_at": _now() - DAY, **columns})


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


def _revoke(factory, key_id, actor=AUTH_OFF, **options) -> tuple[str, ...]:
    options = {"cascade": True, **options}
    return _work(factory, lambda s: admin.revoke_api_key(s, actor=actor, key_id=key_id, **options)).revoked_key_ids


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


async def _load(session, model, *where) -> list:
    return list((await session.scalars(select(model).where(*where).order_by(model.id))).all())


def _states(factory) -> dict[str, tuple[str, bool, bool]]:
    keys = _work(factory, lambda s: _load(s, TenantApiKey))
    return {key.key_id: (key.status, key.revoked, key.revoked_at is not None) for key in keys}


def _dead(factory) -> set[str]:
    """The revoked keys; a key is never half revoked."""
    states = _states(factory)
    assert set(states.values()) <= {("active", False, False), ("revoked", True, True)}, states
    return {key_id for key_id, state in states.items() if state[1]}


def _events(factory) -> list[tuple[str, str, str, str, dict]]:
    events = _work(factory, lambda s: _load(s, GovernanceEvent))
    return [(e.event_type, e.decision, e.tenant_id, e.user_id, e.details) for e in events]


def _refused(factory, call, *args, **options) -> ApiKeyAdminError:
    before = _snapshot(factory)
    with pytest.raises(ApiKeyAdminError) as caught:
        call(factory, *args, **options)
    assert _snapshot(factory) == before, "a refused request changed the database"
    assert caught.value.message not in {"", caught.value.code}
    return caught.value


def _chain(length: int, prefix: str = "key_level_") -> list[TenantApiKey]:
    """A root (level 0) and ``length`` keys, each issued by the one before it."""
    return [_key(f"{prefix}{n}", f"{prefix}{n - 1}" if n else None) for n in range(length + 1)]


# --- the walk -------------------------------------------------------------------------------------------------------


def test_a_cascade_revokes_the_key_and_every_key_below_it(db):
    _add(db, _key("key_a", role="admin"), _key("key_b", "key_a", role="tenant_admin"), _key("key_c", "key_b"),
         _key("key_b2", "key_a"), _key("key_bystander", "key_z"), _key("key_foreign", tenant_id=OTHER))
    before = _now()
    assert _revoke(db, "key_a", KEY) == ("key_a", "key_b", "key_c", "key_b2")
    assert _dead(db) == {"key_a", "key_b", "key_c", "key_b2"}
    times = {_utc(key.revoked_at) for key in _work(db, lambda s: _load(s, TenantApiKey, TenantApiKey.revoked))}
    assert len(times) == 1 and before <= times.pop() <= _now()
    assert _events(db) == [
        ("api_key.revoked", "revoked", OWN, "key:key_caller", details)
        for details in ({"actor_key_id": "key_caller"}, *[{"actor_key_id": "key_caller", "cascade_of": "key_a"}] * 3)
    ]
    reasons = [e.reason for e in _work(db, lambda s: _load(s, GovernanceEvent))]
    assert reasons == [f"API key {key_id} revoked." for key_id in ("key_a", "key_b", "key_c", "key_b2")]
    assert len(_snapshot(db)["chain"]) == 5  # the genesis entry and one per event


@pytest.mark.parametrize("actor", [CLI, _user()], ids=["cli", "dashboard"])
def test_the_events_of_other_entry_points_name_the_root_too(db, actor):
    _add(db, _key("key_a"), _key("key_b", "key_a"))
    assert _revoke(db, "key_a", actor) == ("key_a", "key_b")
    assert [details for *_, details in _events(db)] == [
        {"key_id": "key_a", "key_prefix": "rg_abcde"}, {"key_id": "key_b", "key_prefix": "rg_abcde", "cascade_of": "key_a"}]


@pytest.mark.parametrize("cascade", [{}, {"cascade": False}], ids=["left out", "false"])
def test_without_cascade_only_the_key_itself_is_revoked(db, cascade):
    _add(db, _key("key_a"), _key("key_b", "key_a"))

    async def work(session):
        return (await admin.revoke_api_key(session, actor=KEY, key_id="key_a", **cascade)).revoked_key_ids

    assert _work(db, work) == ("key_a",)
    assert _dead(db) == {"key_a"}
    assert [details for *_, details in _events(db)] == [{"actor_key_id": "key_caller"}]


@pytest.mark.parametrize("state", ["expired", "revoked", "disabled"])
def test_the_walk_goes_on_below_a_key_that_is_no_longer_valid(db, state):
    middle = {"expired": _key("key_b", "key_a", expires_at=_now() - DAY), "revoked": _revoked("key_b", "key_a"),
              "disabled": _key("key_b", "key_a", status="disabled")}[state]
    _add(db, _key("key_a"), middle, _key("key_c", "key_b"))
    changed = ("key_a", "key_c") if state == "revoked" else ("key_a", "key_b", "key_c")
    assert _revoke(db, "key_a") == changed
    assert _dead(db) == {"key_a", "key_b", "key_c"}
    assert len(_events(db)) == len(changed)


def test_an_expired_root_and_an_expired_last_key_are_revoked(db):
    _add(db, _key("key_a", expires_at=_now() - DAY), _key("key_b", "key_a", expires_at=_now() - DAY))
    assert _revoke(db, "key_a") == ("key_a", "key_b")
    assert _dead(db) == {"key_a", "key_b"}


def test_a_revoked_root_can_be_completed_later_and_only_once(db):
    _add(db, _key("key_a"), _key("key_b", "key_a"), _key("key_c", "key_b"))
    assert _revoke(db, "key_a", cascade=False) == ("key_a",)
    root = _snapshot(db)["keys"][0]
    assert _revoke(db, "key_a", KEY) == ("key_b", "key_c")
    assert _snapshot(db)["keys"][0] == root  # its time and its event stay
    assert [details.get("cascade_of") for *_, details in _events(db)] == [None, "key_a", "key_a"]
    before = _snapshot(db)
    for actor in (KEY, AUTH_OFF, CLI, _user(), TENANT_ADMIN):
        assert _revoke(db, "key_a", actor) == ()
    assert _snapshot(db) == before


def test_only_a_key_id_is_an_issuer(db):
    """Keys issued by the CLI, the Dashboard and so on have no issuing key; neither has a key from before v1.6.6."""
    labelled = [_key(f"key_label_{n}", label) for n, label in enumerate(LABELS)]
    _add(db, _key("key_a", "cli"), _key("key_b", "key_a"), *labelled)
    assert _revoke(db, "key_a") == ("key_a", "key_b")
    assert _dead(db) == {"key_a", "key_b"}


def test_a_damaged_loop_ends_and_changes_each_key_once(db):
    _add(db, _key("key_a", "key_c"), _key("key_b", "key_a"), _key("key_c", "key_b"), _key("key_self", "key_self"))
    assert _revoke(db, "key_a") == ("key_a", "key_b", "key_c")
    assert _revoke(db, "key_self") == ("key_self",)
    assert len(_events(db)) == 4


def test_a_platform_actor_cascades_across_tenants(db):
    """Each event belongs to the tenant of its key."""
    _add(db, _key("key_a", role="admin"), _key("key_b", "key_a", tenant_id=OTHER, role="auditor"),
         _key("key_c", "key_b", role="super_admin"))
    assert _revoke(db, "key_a") == ("key_a", "key_b", "key_c")
    assert [tenant_id for _, _, tenant_id, _, _ in _events(db)] == [OWN, OTHER, OWN]


# --- the limits -----------------------------------------------------------------------------------------------------


def _no_key_id(message: str) -> None:
    assert "key_" not in message and re.search(r"\d", message), message


def test_depth_10_is_allowed_and_11_is_not(db):
    _add(db, *_chain(10), *_chain(11, "key_deep_"))
    refusal = _refused(db, _revoke, "key_deep_0")
    assert (refusal.code, refusal.status) == ("cascade_too_large", 409)
    _no_key_id(refusal.message)
    assert _revoke(db, "key_deep_1")[-1] == "key_deep_11"  # ten levels below this one
    assert _revoke(db, "key_level_0") == tuple(f"key_level_{n}" for n in range(11))


@pytest.mark.parametrize("shape", ["one level", "two levels"])
def test_500_keys_are_allowed_and_501_are_not(db, shape):
    def issuer(n: int) -> str:
        return "key_root" if shape == "one level" or n < 300 else f"key_{n % 300}"

    _add(db, _key("key_root"), *(_key(f"key_{n}", issuer(n)) for n in range(500)))
    _add(db, _key("key_extra", issuer(500)))
    refusal = _refused(db, _revoke, "key_root")
    assert (refusal.code, refusal.status) == ("cascade_too_large", 409)
    assert "500" in refusal.message
    _no_key_id(refusal.message)

    async def detach(session):
        [extra] = await _load(session, TenantApiKey, TenantApiKey.key_id == "key_extra")
        extra.issued_by_key_id = None
        await session.commit()

    _work(db, detach)
    assert len(_revoke(db, "key_root")) == 501  # the root is not counted
    assert _dead(db) == {"key_root", *(f"key_{n}" for n in range(500))}
    assert len(_events(db)) == 501


def test_already_revoked_keys_count_towards_the_limit(db):
    _add(db, _key("key_root"), *(_revoked(f"key_{n}", "key_root") for n in range(501)))
    assert _refused(db, _revoke, "key_root").code == "cascade_too_large"


def test_a_tree_that_is_too_large_is_not_read_completely(db):
    """At most one row more than the limit is read, over all levels."""
    _add(db, _key("key_root"), *(_key(f"key_{n}", "key_root") for n in range(300)),
         *(_key(f"key_low_{n}", f"key_{n}") for n in range(290)))
    limits = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if "LIMIT" in statement and "issued_by_key_id IN" in statement:
            limits.append(parameters[-2] if "OFFSET" in statement else parameters[-1])

    engine = db.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert _refused(db, _revoke, "key_root").code == "cascade_too_large"
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert limits == [501, 201]


# --- what a tenant administrator may cascade ------------------------------------------------------------------------


def test_a_tenant_admin_cascades_over_every_delegable_role(db):
    keys = [_key(f"key_{role}", "key_a", role=role) for role in auth.TENANT_DELEGABLE_ROLES]
    _add(db, _key("key_a", role="tenant_admin"), *keys)
    for actor in (_user("tenant_admin", OWN), TENANT_ADMIN):
        _revoke(db, "key_a", actor)
        assert _dead(db) == {"key_a", *(key.key_id for key in keys)}


@pytest.mark.parametrize("actor", [TENANT_ADMIN, _user("tenant_admin", OWN)], ids=["key", "dashboard"])
@pytest.mark.parametrize("issuer", ["key_a", "key_b"], ids=["first level", "second level"])
@pytest.mark.parametrize("conflict", [*NOT_DELEGABLE, "unlisted_role", "other tenant"])
def test_a_tenant_admin_cascade_stops_at_a_key_it_does_not_manage(db, conflict, issuer, actor):
    columns = {"tenant_id": OTHER} if conflict == "other tenant" else {"role": conflict}
    _add(db, _key("key_a"), _key("key_b", "key_a"), _key("key_conflict", issuer, **columns), _key("key_d", "key_conflict"))
    refusal = _refused(db, _revoke, "key_a", actor)
    assert (refusal.code, refusal.status) == ("cascade_scope_conflict", 409)
    assert " 1 " in refusal.message and OTHER not in refusal.message
    _no_key_id(refusal.message)
    assert _revoke(db, "key_a", actor, cascade=False) == ("key_a",)  # the key alone is still theirs to revoke


def test_the_conflict_counts_also_keys_that_are_already_revoked(db):
    _add(db, _key("key_a"), _revoked("key_b", "key_a", role="admin"), _key("key_c", "key_b", tenant_id=OTHER), _key("key_d", "key_c"))
    refusal = _refused(db, _revoke, "key_a", TENANT_ADMIN)
    assert refusal.code == "cascade_scope_conflict" and " 2 " in refusal.message


def test_the_rules_for_the_key_itself_come_first(db):
    _add(db, _key("key_platform", role="admin"), _key("key_foreign", tenant_id=OTHER), _key("key_x", "key_platform", role="admin"),
         _key("key_y", "key_foreign", tenant_id=OTHER))
    for key_id, actor, expected in (
        ("key_platform", TENANT_ADMIN, ("key_managed_by_platform", 403)),
        ("key_foreign", TENANT_ADMIN, ("cross_tenant_denied", 403)),
        ("key_missing", TENANT_ADMIN, ("api_key_not_found", 404)),
        ("key_platform", _key_actor(role="operator"), ("insufficient_role", 403)),
    ):
        refusal = _refused(db, _revoke, key_id, actor)
        assert (refusal.code, refusal.status) == expected


# --- one transaction ------------------------------------------------------------------------------------------------


def test_a_failure_on_the_last_event_undoes_the_whole_cascade(db):
    _add(db, _key("key_a"), _key("key_b", "key_a"), _key("key_c", "key_b"))
    before = _snapshot(db)

    async def run(session, statement):
        await session.execute(text(statement))
        await session.commit()

    _work(db, lambda s: run(s, "CREATE TRIGGER refuse_event BEFORE INSERT ON governance_events WHEN NEW.reason LIKE '%key_c%' "
                               "BEGIN SELECT RAISE(ABORT, 'event refused'); END"))
    with pytest.raises(IntegrityError, match="event refused"):
        _revoke(db, "key_a")
    assert _snapshot(db) == before
    _work(db, lambda s: run(s, "DROP TRIGGER refuse_event"))
    assert _revoke(db, "key_a") == ("key_a", "key_b", "key_c")  # the trigger was the only obstacle


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_the_caller_ends_the_transaction_when_commit_is_false(db, finish):
    _add(db, _key("key_a"), _key("key_b", "key_a"))
    before = _snapshot(db)

    async def work(session):
        result = await admin.revoke_api_key(session, actor=KEY, key_id="key_a", cascade=True, commit=False)
        assert len(await _load(session, GovernanceEvent)) == 2  # already sent to the database
        await getattr(session, finish)()
        return result.revoked_key_ids

    assert _work(db, work) == ("key_a", "key_b")
    if finish == "rollback":
        assert _snapshot(db) == before
    else:
        assert _dead(db) == {"key_a", "key_b"} and len(_events(db)) == 2


def test_a_key_that_was_loaded_earlier_is_read_again(db):
    """Another session revokes a key of the tree after this one loaded it: no second event, no new time."""
    _add(db, _key("key_a"), _key("key_b", "key_a"), _key("key_c", "key_b"))

    async def work(session):
        loaded = {key.key_id: key for key in await _load(session, TenantApiKey)}
        await session.commit()
        async with db() as another:
            await admin.revoke_api_key(another, actor=CLI, key_id="key_b")
        assert loaded["key_b"].revoked is False
        result = await admin.revoke_api_key(session, actor=KEY, key_id="key_a", cascade=True)
        return result.revoked_key_ids, {key_id: key.revoked for key_id, key in loaded.items()}

    assert _work(db, work) == (("key_a", "key_c"), {"key_a": True, "key_b": True, "key_c": True})
    assert [user_id for _, _, _, user_id, _ in _events(db)] == ["cli", "key:key_caller", "key:key_caller"]


# --- the API --------------------------------------------------------------------------------------------------------


def _path(key_id: str, tenant_id: str = OWN) -> str:
    return f"/v1/tenants/{tenant_id}/api-keys/{key_id}/revoke"


@pytest.mark.parametrize("body", [{}, {"json": {}}, {"json": {"cascade": False}}, {"content": "null", "headers": {"Content-Type": "application/json"}}],
                         ids=["no body", "empty object", "false", "null"])
def test_the_api_revokes_one_key_unless_asked(client, db, body):
    _add(db, _key("key_a"), _key("key_b", "key_a"))
    response = client.post(_path("key_a"), **body)
    assert response.status_code == 200, response.text
    assert (response.json()["key_id"], response.json()["revoked"]) == ("key_a", True)
    assert _dead(db) == {"key_a"}


def test_the_api_cascades_on_request(client, db):
    _add(db, _key("key_a"), _key("key_b", "key_a"), _key("key_c", "key_b"))
    [root, *_] = _work(db, lambda s: _load(s, TenantApiKey))
    first = client.post(_path(str(root.id)), json={"cascade": True})  # the path also accepts the row ID
    assert (first.status_code, first.json()["key_id"], first.json()["status"]) == (200, "key_a", "revoked")
    assert _dead(db) == {"key_a", "key_b", "key_c"}
    assert [details.get("cascade_of") for *_, details in _events(db)] == [None, "key_a", "key_a"]
    before = _snapshot(db)
    second = client.post(_path("key_a"), json={"cascade": True})
    assert second.status_code == 200 and _utc(datetime.fromisoformat(second.json()["revoked_at"])) == _utc(
        datetime.fromisoformat(first.json()["revoked_at"]))
    assert _snapshot(db) == before


@pytest.mark.parametrize("body", [{"cascade": "true"}, {"cascade": 1}, {"cascade": None}, {"cascades": True}, [], True],
                         ids=["text", "number", "null", "unknown field", "list", "bare true"])
def test_the_api_refuses_a_body_it_does_not_understand(client, db, body):
    """A misspelt request must not end as "only this key"."""
    _add(db, _key("key_a"), _key("key_b", "key_a"))
    before = _snapshot(db)
    response = client.post(_path("key_a"), json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (422, "validation_error")
    assert _snapshot(db) == before


@pytest.fixture
def auth_on(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()


def _as(key_id: str) -> dict[str, str]:
    return {"X-API-Key": key_id}


def test_the_api_refuses_a_cascade_that_leaves_the_tenant(client, db, auth_on):
    _add(db, _key("key_ta", role="tenant_admin"), _key("key_a"), _key("key_b", "key_a", role="auditor"), _key("key_c", "key_b", tenant_id=OTHER))
    before = _snapshot(db)
    response = client.post(_path("key_a"), json={"cascade": True}, headers=_as("key_ta"))
    assert response.status_code == 409
    error = response.json()["error"]
    assert set(error) == {"code", "message"} and error["code"] == "cascade_scope_conflict" and " 2 " in error["message"]
    _no_key_id(response.text)
    assert OTHER not in response.text
    assert _snapshot(db) == before


def test_the_api_reports_a_cascade_that_is_too_large(client, db):
    _add(db, *_chain(11))
    before = _snapshot(db)
    response = client.post(_path("key_level_0"), json={"cascade": True})
    assert (response.status_code, response.json()["error"]["code"]) == (409, "cascade_too_large")
    _no_key_id(response.text)
    assert _snapshot(db) == before


@pytest.mark.parametrize("cascade", [True, False])
def test_the_api_hides_a_platform_issuer_from_the_tenant(client, db, auth_on, cascade):
    _add(db, _key("key_ta", role="tenant_admin"), _key("key_platform", tenant_id=OTHER, role="admin"), _key("key_a", "key_platform"),
         _key("key_b", "key_a"))
    response = client.post(_path("key_a"), json={"cascade": cascade}, headers=_as("key_ta"))
    assert (response.status_code, response.json()["issued_by_key_id"]) == (200, "platform")
    assert _dead(db) == ({"key_a", "key_b"} if cascade else {"key_a"})
    [stored] = _work(db, lambda s: _load(s, TenantApiKey, TenantApiKey.key_id == "key_a"))
    assert stored.issued_by_key_id == "key_platform"
    seen = client.post(_path("key_a"), headers=_as("key_platform"))
    assert (seen.status_code, seen.json()["issued_by_key_id"]) == (200, "key_platform")


def test_a_key_can_revoke_itself_with_everything_it_issued(client, db, auth_on):
    _add(db, _key("key_ta", role="tenant_admin"), _key("key_b", "key_ta"))
    assert client.post(_path("key_ta"), json={"cascade": True}, headers=_as("key_ta")).status_code == 200
    assert _dead(db) == {"key_ta", "key_b"}
    again = client.post(_path("key_ta"), headers=_as("key_ta"))
    assert (again.status_code, again.json()["error"]["code"]) == (401, "invalid_api_key")


# --- issuing: the issuer inside its lock ----------------------------------------------------------------------------


NOT_VALID = {
    "revoked": ({"status": "revoked", "revoked": True}, "invalid_api_key"),
    "disabled": ({"status": "disabled"}, "invalid_api_key"),
    "expired": ({"expires_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}, "api_key_expired"),
    "revoked and expired": ({"revoked": True, "expires_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}, "invalid_api_key"),
}


@pytest.mark.parametrize("role", ["viewer", "admin"])
@pytest.mark.parametrize(("columns", "code"), NOT_VALID.values(), ids=NOT_VALID.keys())
def test_a_key_that_is_no_longer_valid_issues_nothing(db, columns, code, role):
    _add(db, _key("key_caller", role="admin", **columns))
    refusal = _refused(db, _issue, KEY, role=role)
    assert (refusal.code, refusal.status) == (code, 401)


def test_an_unknown_issuing_key_issues_nothing(db):
    refusal = _refused(db, _issue, KEY)
    assert (refusal.code, refusal.status) == ("invalid_api_key", 401)


@pytest.mark.parametrize("actor", [CLI, AUTH_OFF, ENV, _user(), _user("tenant_admin", OWN)],
                         ids=["cli", "authentication off", "environment key", "dashboard", "dashboard tenant"])
def test_an_actor_without_a_key_needs_none(db, actor):
    key_id = _issue(db, actor).record.key_id
    [stored] = _work(db, lambda s: _load(s, TenantApiKey))
    assert (stored.key_id, stored.issued_by_key_id) == (key_id, admin.issuer_of(actor))


def test_the_issuer_is_read_again_not_taken_from_the_session(db):
    """Authentication loaded the key in the same session, and it was valid then."""
    _add(db, _key("key_caller", role="admin"))

    async def work(session):
        [loaded] = await _load(session, TenantApiKey)
        await session.commit()
        async with db() as another:
            await admin.revoke_api_key(another, actor=CLI, key_id="key_caller")
        assert loaded.revoked is False
        with pytest.raises(ApiKeyAdminError) as caught:
            await admin.issue_api_key(session, actor=KEY, tenant_id=OWN, name="n", role="viewer")
        await session.commit()
        return caught.value.code

    assert _work(db, work) == "invalid_api_key"
    assert set(_states(db)) == {"key_caller"}


def test_the_expiry_of_the_issuer_is_the_one_inside_the_lock(db):
    _add(db, _key("key_caller", role="admin", expires_at=_now() + 20 * DAY))
    ends = _now() + 5 * DAY

    async def work(session):
        await _load(session, TenantApiKey)
        await session.commit()
        async with db() as another:
            [caller] = await _load(another, TenantApiKey)
            caller.expires_at = ends
            await another.commit()
        return (await admin.issue_api_key(session, actor=KEY, tenant_id=OWN, name="n", role="admin")).record.key_id

    key_id = _work(db, work)
    [stored] = _work(db, lambda s: _load(s, TenantApiKey, TenantApiKey.key_id == key_id))
    assert _utc(stored.expires_at) == ends


def test_the_api_answers_like_authentication_when_the_key_was_revoked_meanwhile(client, db, auth_on, monkeypatch):
    """The key passes authentication and is revoked before the lock is granted."""
    _add(db, _key("key_ta", role="tenant_admin"))
    lock = admin.lock_issuer

    async def revoked_meanwhile(session, issued_by):
        monkeypatch.setattr(admin, "lock_issuer", lock)
        async with db() as another:
            await admin.revoke_api_key(another, actor=CLI, key_id=issued_by)
        await lock(session, issued_by)

    monkeypatch.setattr(admin, "lock_issuer", revoked_meanwhile)
    path = f"/v1/tenants/{OWN}/api-keys"
    first = client.post(path, json={"name": "n", "role": "viewer"}, headers=_as("key_ta"))
    second = client.post(path, json={"name": "n", "role": "viewer"}, headers=_as("key_ta"))
    assert [(r.status_code, r.json()["error"]["code"]) for r in (first, second)] == [(401, "invalid_api_key")] * 2
    assert _states(db) == {"key_ta": ("revoked", True, True)}


ENV_KEYS = {"tenant_admin": "env-tenant-key", "admin": "env-admin-key"}


def _issue_by_api(client, headers):
    return client.post(f"/v1/tenants/{OWN}/api-keys", json={"name": "n", "role": "viewer"}, headers=headers)


@pytest.mark.parametrize(("role", "shown"), [("tenant_admin", "platform"), ("admin", "env")])
def test_the_answer_of_an_issue_hides_a_foreign_issuer_from_the_tenant(client, db, auth_on, monkeypatch, role, shown):
    monkeypatch.setenv("API_KEYS", ",".join(f"{key}:{OWN}:{name}" for name, key in ENV_KEYS.items()))
    get_settings.cache_clear()
    response = _issue_by_api(client, _as(ENV_KEYS[role]))
    assert response.status_code == 200, response.text
    assert response.json()["issued_by_key_id"] == shown
    [stored] = _work(db, lambda s: _load(s, TenantApiKey))
    assert (stored.key_id, stored.issued_by_key_id) == (response.json()["key_id"], "env")


def test_after_the_commit_the_answer_needs_no_database(client, db, auth_on):
    """The plaintext is shown once: a query that fails after the commit would leave an active key nobody holds."""
    _add(db, _key("key_ta", role="tenant_admin"))
    engine, log = db.kw["bind"].sync_engine, []

    def statement(connection, cursor, sql, parameters, context, executemany):
        log.append(sql)

    def committed(connection):
        log.append("COMMIT")

    event.listen(engine, "before_cursor_execute", statement)
    event.listen(engine, "commit", committed)
    try:
        response = _issue_by_api(client, _as("key_ta"))
    finally:
        event.remove(engine, "before_cursor_execute", statement)
        event.remove(engine, "commit", committed)
    assert (response.status_code, response.json()["issued_by_key_id"]) == (200, "key_ta")
    assert any(sql.startswith("INSERT INTO tenant_api_keys") for sql in log)
    assert log.count("COMMIT") == 1 and log[-1] == "COMMIT", log[-1]
    assert client.get(f"/v1/tenants/{OWN}/api-keys", headers=_as(response.json()["plaintext_key"])).status_code == 403  # it works


# --- a prepared key (D13) -------------------------------------------------------------------------------------------


def _prepared(issued_by: str = "key_requester", **values) -> PreparedKey:
    return PreparedKey(**{"key_id": "key_prepared", "key_prefix": "rg_prep1", "key_hash": auth.hash_api_key("prepared"),
                          "expires_at": datetime(2027, 3, 4, 5, 6, 7, 89, tzinfo=timezone.utc), "issued_by": issued_by,
                          "requested_by": "key:key_requester", **values})


def test_a_prepared_key_is_stored_exactly_as_given(db, monkeypatch):
    _add(db, _key("key_requester", role="admin", expires_at=_now() + DAY))

    def generated(*args, **kwargs):
        raise AssertionError("nothing is generated or computed for a prepared key")

    for name in ("generate_api_key", "hash_api_key", "resolve_api_key_expiry"):
        monkeypatch.setattr(admin, name, generated)
    prepared = _prepared()
    issued = _issue(db, _user(), prepared=prepared, role="admin", tenant_id=OTHER, name="prepared key")
    assert issued.plaintext == ""
    [stored] = _work(db, lambda s: _load(s, TenantApiKey, TenantApiKey.key_id == "key_prepared"))
    assert (stored.key_prefix, stored.key_hash, _utc(stored.expires_at), stored.issued_by_key_id) == (
        prepared.key_prefix, prepared.key_hash, prepared.expires_at, "key_requester")
    assert (stored.tenant_id, stored.name, stored.role, stored.status, stored.revoked) == (
        OTHER, "prepared key", "admin", "active", False)
    assert _events(db) == [("api_key.created", "created", OTHER, "user:alice", {
        "key_id": "key_prepared", "role": "admin", "key_prefix": "rg_prep1", "requested_by": "key:key_requester"})]
    assert prepared.key_hash not in repr(prepared)


def test_only_a_prepared_key_names_a_requester(db):
    _issue(db, _user())
    [(*_, details)] = _events(db)
    assert "requested_by" not in details


def test_a_prepared_key_checks_the_requester_not_the_approver(db):
    _add(db, _revoked("key_requester", role="admin"), _key("key_caller", role="admin"))
    refusal = _refused(db, _issue, KEY, prepared=_prepared(), role="admin")
    assert (refusal.code, refusal.status) == ("invalid_api_key", 401)
    issued = _issue(db, _key_actor("key_not_stored"), prepared=_prepared("key_caller"), role="admin")
    assert issued.record.issued_by_key_id == "key_caller"


@pytest.mark.parametrize("issued_by", ["dashboard:usr_bob", "env", "auth_disabled"])
def test_a_prepared_key_of_a_requester_without_a_key(db, issued_by):
    assert _issue(db, _user(), prepared=_prepared(issued_by), role="admin").record.issued_by_key_id == issued_by


@pytest.mark.parametrize(("actor", "options"), [
    (_user(), {"expires_in_days": 30}), (_user("tenant_admin", OWN), {}), (TENANT_ADMIN, {}),
], ids=["own lifetime", "tenant user", "tenant key"])
def test_a_prepared_key_is_refused_to_a_wrong_caller(db, actor, options):
    _add(db, _key("key_requester", role="admin"), _key("key_tenant_admin", role="tenant_admin"))
    before = _snapshot(db)
    with pytest.raises(ValueError, match="prepared"):
        _issue(db, actor, prepared=_prepared(), role="viewer", **options)
    assert _snapshot(db) == before


@pytest.mark.parametrize("label", LABELS)
def test_a_label_is_no_key(label):
    assert admin.issuer_key_id(label) == ""


def test_a_key_id_is_its_own_issuer_value():
    assert admin.issuer_key_id("key_0123456789ab") == "key_0123456789ab"
    assert admin.issuer_key_id(admin.issuer_of(KEY)) == "key_caller"


# --- Postgres: the lock ---------------------------------------------------------------------------------------------

WAIT = 15


@pytest.fixture(scope="module")
def pg_dsn():
    """The tables come from the models: the migration has its own tests (``test_v166_key_expiry.py``)."""
    with pg.scratch_database("rh_v166_cascade") as dsn:
        async def create():
            engine = create_async_engine(dsn)
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            await engine.dispose()

        pg.run_async(create)
        yield dsn


class _Pg:
    """Sessions on one scratch database, and what they wait for."""

    def __init__(self, engine) -> None:
        self.engine, self.factory = engine, async_sessionmaker(engine, expire_on_commit=False)

    async def add(self, *rows) -> None:
        async with self.factory() as session:
            session.add_all(rows)
            await session.commit()

    async def waits(self, session, pid: int) -> None:
        """Until the backend ``pid`` waits for an advisory lock."""
        deadline = asyncio.get_running_loop().time() + WAIT
        query = text("SELECT count(*) FROM pg_locks WHERE pid = :pid AND locktype = 'advisory' AND NOT granted")
        async with self.engine.connect() as connection:
            while not await connection.scalar(query, {"pid": pid}):
                assert asyncio.get_running_loop().time() < deadline, "the other transaction never waited"
                await asyncio.sleep(0.02)

    async def start(self, session, call) -> asyncio.Task:
        """Start ``call`` and return once it waits for a lock."""
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(call)
        await self.waits(session, pid)
        assert not task.done()
        return task

    async def revoked(self, prefix: str) -> dict[str, bool]:
        async with self.factory() as session:
            return {key.key_id: key.revoked for key in await _load(session, TenantApiKey, TenantApiKey.key_id.startswith(prefix))}

    async def events_of(self, prefix: str) -> list[str]:
        """The key of every ``api_key.revoked`` event, from its reason."""
        async with self.factory() as session:
            events = await _load(session, GovernanceEvent, GovernanceEvent.event_type == "api_key.revoked",
                                 GovernanceEvent.reason.contains(prefix, autoescape=True))
            return sorted(event.reason.split()[2] for event in events)


def _pg_run(dsn: str, scenario):
    async def wrapper():
        engine = create_async_engine(dsn)
        try:
            return await scenario(_Pg(engine))
        finally:
            await engine.dispose()

    return pg.run_async(wrapper)


async def _held(session) -> int:
    query = text("SELECT count(*) FROM pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory' AND granted")
    return await session.scalar(query)


def _tree(prefix: str) -> list[TenantApiKey]:
    """``a`` issued ``b``, ``b`` issued ``c``; each may issue more."""
    return [_key(f"{prefix}a", role="tenant_admin"), _key(f"{prefix}b", f"{prefix}a", role="tenant_admin"),
            _key(f"{prefix}c", f"{prefix}b", role="tenant_admin")]


async def _pg_issue(session, issuer: str, **options):
    actor = _key_actor(issuer, "tenant_admin")
    return await admin.issue_api_key(session, actor=actor, tenant_id=OWN, name="n", role="viewer", **options)


async def _pg_revoke(session, key_id: str, **options) -> tuple[str, ...]:
    return (await admin.revoke_api_key(session, actor=CLI, key_id=key_id, **options)).revoked_key_ids


@pytest.mark.postgres
def test_postgres_the_lock_admits_one_transaction_per_issuer(pg_dsn):
    async def scenario(db):
        async with db.factory() as first, db.factory() as second:
            await admin.lock_issuer(first, "key_lock")
            await admin.lock_issuer(first, "key_lock")  # again in the same transaction
            await asyncio.wait_for(admin.lock_issuer(second, "key_other"), WAIT)  # another issuer
            waiting = await db.start(second, admin.lock_issuer(second, "key_lock"))
            await first.rollback()  # every end of the transaction releases it
            await asyncio.wait_for(waiting, WAIT)
            return await _held(first), await _held(second)

    assert _pg_run(pg_dsn, scenario) == (0, 2)


@pytest.mark.postgres
def test_postgres_a_label_takes_no_lock(pg_dsn):
    async def scenario(db):
        async with db.factory() as session:
            for label in LABELS:
                await admin.lock_issuer(session, label)
            before = await _held(session)
            await admin.lock_issuer(session, "key_lock")
            return before, await _held(session)

    assert _pg_run(pg_dsn, scenario) == (0, 1)


@pytest.fixture(scope="module")
def pg_db(pg_dsn):
    _pg_run(pg_dsn, lambda db: db.add(_tenant(OWN)))
    return pg_dsn


@pytest.mark.postgres
@pytest.mark.parametrize("node", ["a", "b", "c"], ids=["root", "middle", "last"])
@pytest.mark.parametrize("cascade", [True, False], ids=["cascade", "single"])
def test_postgres_a_key_issued_first_is_revoked_with_its_issuer(pg_db, node, cascade):
    prefix = f"key_first_{node}_{int(cascade)}_"
    root = f"{prefix}a" if cascade else f"{prefix}{node}"

    async def scenario(db):
        await db.add(*_tree(prefix))
        async with db.factory() as issuing, db.factory() as revoking:
            child = (await _pg_issue(issuing, f"{prefix}{node}", commit=False)).record.key_id
            waiting = await db.start(revoking, _pg_revoke(revoking, root, cascade=cascade))
            await issuing.commit()
            changed = await asyncio.wait_for(waiting, WAIT)
        async with db.factory() as session:
            [stored] = await _load(session, TenantApiKey, TenantApiKey.key_id == child)
        return child, set(changed), stored.revoked

    child, changed, child_revoked = _pg_run(pg_db, scenario)
    if cascade:
        assert changed == {f"{prefix}a", f"{prefix}b", f"{prefix}c", child} and child_revoked is True
    else:  # the issue came first and was allowed; a later cascade still finds it
        assert changed == {root} and child_revoked is False


@pytest.mark.postgres
@pytest.mark.parametrize("node", ["a", "b", "c"], ids=["root", "middle", "last"])
@pytest.mark.parametrize("cascade", [True, False], ids=["cascade", "single"])
@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_postgres_a_key_that_is_being_revoked_issues_nothing(pg_db, node, cascade, finish):
    prefix = f"key_second_{node}_{int(cascade)}_{finish}_"
    issuer = f"{prefix}{node}"

    async def scenario(db):
        await db.add(*_tree(prefix))
        async with db.factory() as revoking, db.factory() as issuing:
            [loaded] = await _load(issuing, TenantApiKey, TenantApiKey.key_id == issuer)  # as authentication does
            await _pg_revoke(revoking, f"{prefix}a" if cascade else issuer, cascade=cascade, commit=False)
            waiting = await db.start(issuing, _pg_issue(issuing, issuer))
            assert loaded.revoked is False
            await getattr(revoking, finish)()
            try:
                result = (await asyncio.wait_for(waiting, WAIT)).record.revoked
            except ApiKeyAdminError as exc:
                result = (exc.code, exc.status)
        async with db.factory() as session:
            children = await _load(session, TenantApiKey, TenantApiKey.issued_by_key_id == issuer, TenantApiKey.name == "n")
        return result, len(children)

    expected = (("invalid_api_key", 401), 0) if finish == "commit" else (False, 1)
    assert _pg_run(pg_db, scenario) == expected


@pytest.mark.postgres
@pytest.mark.parametrize("first_root", ["a", "b"], ids=["outer first", "inner first"])
def test_postgres_two_cascades_that_overlap_change_each_key_once(pg_db, first_root):
    """The inner cascade starts at a key of the outer one's tree. Both take the inner root before anything below it."""
    prefix = f"key_overlap_{first_root}_"
    second_root = {"a": "b", "b": "a"}[first_root]

    async def scenario(db):
        await db.add(*_tree(prefix))
        async with db.factory() as first, db.factory() as second:
            won = await _pg_revoke(first, f"{prefix}{first_root}", cascade=True, commit=False)
            waiting = await db.start(second, _pg_revoke(second, f"{prefix}{second_root}", cascade=True))
            await first.commit()
            rest = await asyncio.wait_for(waiting, WAIT)
        return won, rest, await db.revoked(prefix), await db.events_of(prefix)

    everything = [f"{prefix}{name}" for name in "abc"]
    won, rest, revoked, events = _pg_run(pg_db, scenario)
    assert (won, rest) == ((tuple(everything), ()) if first_root == "a" else (tuple(everything[1:]), (everything[0],)))
    assert revoked == dict.fromkeys(everything, True) and events == everything


@pytest.mark.postgres
def test_postgres_overlapping_cascades_do_not_block_each_other(pg_db):
    """Both are in the middle of their walk: the inner one waits below its root, the outer one for that root."""
    prefix = "key_middle_"

    async def scenario(db):
        await db.add(*_tree(prefix))
        async with db.factory() as holder, db.factory() as inner, db.factory() as outer:
            await admin.lock_issuer(holder, f"{prefix}c")
            inner_walk = await db.start(inner, _pg_revoke(inner, f"{prefix}b", cascade=True))
            outer_walk = await db.start(outer, _pg_revoke(outer, f"{prefix}a", cascade=True))
            await holder.rollback()
            results = await asyncio.wait_for(asyncio.gather(inner_walk, outer_walk), WAIT)
        return results, await db.events_of(prefix)

    results, events = _pg_run(pg_db, scenario)
    assert results == [(f"{prefix}b", f"{prefix}c"), (f"{prefix}a",)]
    assert events == [f"{prefix}a", f"{prefix}b", f"{prefix}c"]


@pytest.mark.postgres
def test_postgres_a_prepared_key_locks_its_requester(pg_db):
    """The lock is on ``prepared.issued_by``; the approver's own key is not locked."""
    async def scenario(db):
        await db.add(_key("key_pg_requester", role="admin"), _key("key_pg_approver", role="admin"))
        prepared = _prepared("key_pg_requester", key_id="key_pg_prepared", key_hash=auth.hash_api_key("pg prepared"))
        async with db.factory() as approver_lock, db.factory() as revoking, db.factory() as approving:
            await admin.lock_issuer(approver_lock, "key_pg_approver")
            await _pg_revoke(revoking, "key_pg_requester", commit=False)
            waiting = await db.start(approving, admin.issue_api_key(
                approving, actor=_key_actor("key_pg_approver"), tenant_id=OWN, name="n", role="admin", prepared=prepared))
            await revoking.rollback()  # the approver's lock is still held by the other session
            issued = await asyncio.wait_for(waiting, WAIT)
            assert issued.record.issued_by_key_id == "key_pg_requester"
            await _pg_revoke(revoking, "key_pg_requester")
            with pytest.raises(ApiKeyAdminError) as caught:
                await admin.issue_api_key(approving, actor=_key_actor("key_pg_approver"), tenant_id=OWN, name="n", role="admin",
                                          prepared=_prepared("key_pg_requester", key_id="key_pg_late", key_hash="late"))
        async with db.factory() as session:
            late = await _load(session, TenantApiKey, TenantApiKey.key_id == "key_pg_late")
        return caught.value.code, late

    assert _pg_run(pg_db, scenario) == ("invalid_api_key", [])


@pytest.mark.postgres
def test_postgres_a_cascade_of_500_keys(pg_db):
    """The largest cascade fits the parameters of one statement and the lock table."""
    prefix = "key_large_"

    async def scenario(db):
        await db.add(_key(f"{prefix}root"), *(_key(f"{prefix}{n}", f"{prefix}root" if n < 250 else f"{prefix}{n - 250}") for n in range(500)))
        async with db.factory() as session:
            changed = await _pg_revoke(session, f"{prefix}root", cascade=True, commit=False)
            held = await _held(session)
            await session.commit()
        return len(changed), held, await db.revoked(prefix)

    changed, held, revoked = _pg_run(pg_db, scenario)
    assert (changed, held) == (501, 501)
    assert len(revoked) == 501 and all(revoked.values())
