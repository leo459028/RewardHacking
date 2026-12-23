"""v1.6.6 P2a: the one place that decides who may issue and revoke API keys (``app/services/api_key_admin.py``, D6), and
the read-time projection of platform actors for tenant readers (D7).

Every refusal is checked against the database in a new session: no new key, no changed key, no governance event."""

from __future__ import annotations

import asyncio
import inspect

import pytest
from sqlalchemy import select

from app.api.common import _event_actor
from app.core.config import get_settings
from app.models.access import DashboardUser
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant, TenantApiKey
from app.services import api_key_admin as admin
from app.services import api_key_provenance as provenance
from app.services import auth
from app.services.access.principal import LOCAL_ADMIN, Principal
from app.services.api_key_admin import ApiKeyActor, ApiKeyAdminError
from app.services.auth import AuthContext

OWN = "t-own"
OTHER = "t-other"
DELEGABLE = ("viewer", "operator", "reviewer", "tenant_admin", "end_user")
PLATFORM = ("admin", "super_admin")
DOMAIN = ("finops_admin", "auditor")
ALL_ROLES = (*DELEGABLE, *PLATFORM, *DOMAIN)
NO_KEY_ADMIN = tuple(role for role in ALL_ROLES if role not in {"tenant_admin", *PLATFORM})


@pytest.fixture(autouse=True)
def _fresh_settings():
    """Another file may leave settings with authentication on in the cache; blank actors are then refused (conftest)."""
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _run(coro):
    return asyncio.run(coro)


def _ctx(role: str, tenant_id: str | None = OWN, key_id: str = "key_caller", source: str = "db") -> AuthContext:
    return AuthContext(enabled=True, tenant_id=tenant_id, role=role, key_id=key_id, source=source)


def _key_actor(role: str, tenant_id: str | None = OWN) -> ApiKeyActor:
    return ApiKeyActor.from_auth(_ctx(role, tenant_id))


def _principal(role: str, tenant_id: str | None, username: str = "alice") -> Principal:
    return Principal(user_id="usr_1", username=username, role=role, tenant_id=tenant_id, session_id="ses_1",
                     auth_method="local_password", reauth_at=None)


def _dashboard_actor(role: str, tenant_id: str | None) -> ApiKeyActor:
    principal = _principal(role, tenant_id)
    return ApiKeyActor.from_principal(principal, principal.actor)


AUTH_OFF = ApiKeyActor.from_auth(AuthContext(enabled=False))
CLI = ApiKeyActor(kind="cli", role="admin", tenant_id=None, label="cli", is_platform=True)
PLATFORM_ACTORS = {
    "admin key": _key_actor("admin", "default"),
    "super_admin key": _key_actor("super_admin", "default"),
    "admin key stored in another tenant": _key_actor("admin", OTHER),
    "environment admin key": ApiKeyActor.from_auth(_ctx("admin", "default", "legacy", "env")),
    "dashboard admin": _dashboard_actor("admin", None),
    "dashboard sign-in off": ApiKeyActor.from_principal(LOCAL_ADMIN, "dashboard-admin"),
    "cli": CLI,
    "authentication off": AUTH_OFF,
}
TENANT_ACTORS = {"key": _key_actor("tenant_admin"), "dashboard": _dashboard_actor("tenant_admin", OWN)}
platform_actors = pytest.mark.parametrize("actor", PLATFORM_ACTORS.values(), ids=PLATFORM_ACTORS.keys())
tenant_actors = pytest.mark.parametrize("actor", TENANT_ACTORS.values(), ids=TENANT_ACTORS.keys())


# --- helpers: each opens its own session ----------------------------------------------------------------------------


@pytest.fixture
def db(session_factory):
    """Two tenants, each with one active key per role (``key_<tenant>_<role>``)."""

    async def seed():
        async with session_factory() as session:
            for tenant_id in (OWN, OTHER):
                session.add(Tenant(tenant_id=tenant_id, display_name=tenant_id, status="active"))
                for role in ALL_ROLES:
                    key_id = f"key_{tenant_id}_{role}"
                    session.add(TenantApiKey(key_id=key_id, tenant_id=tenant_id, name=f"name {role}", key_prefix="rg_abcde",
                                             key_hash=auth.hash_api_key(key_id), role=role, status="active", revoked=False))
            # The key of ``_ctx``: a key that issues must be stored and valid (v1.6.6 D14).
            session.add(TenantApiKey(key_id="key_caller", tenant_id=OWN, name="caller", key_prefix="rg_abcde",
                                     key_hash=auth.hash_api_key("key_caller"), role="admin", status="active", revoked=False))
            await session.commit()

    _run(seed())
    return session_factory


def _snapshot(factory):
    """Every key and governance event in the database, read in a new session."""

    async def read():
        async with factory() as session:
            keys = (await session.scalars(select(TenantApiKey).order_by(TenantApiKey.id))).all()
            events = (await session.scalars(select(GovernanceEvent).order_by(GovernanceEvent.id))).all()
            return (
                {k.key_id: (k.tenant_id, k.name, k.role, k.status, k.revoked, k.revoked_at, k.key_prefix, k.key_hash) for k in keys},
                [(e.tenant_id, e.user_id, e.event_type, e.decision, e.reason, e.details) for e in events],
            )

    return _run(read())


def _issue(factory, actor, *, role="viewer", tenant_id=OWN, name="new key", **options):
    async def call():
        async with factory() as session:
            return await admin.issue_api_key(session, actor=actor, tenant_id=tenant_id, name=name, role=role, **options)

    return _run(call())


def _revoke(factory, actor, key_id, **options):
    async def call():
        async with factory() as session:
            return await admin.revoke_api_key(session, actor=actor, key_id=key_id, **options)

    return _run(call())


def _refused(factory, call, *args, **options) -> tuple[str, int]:
    before = _snapshot(factory)
    with pytest.raises(ApiKeyAdminError) as caught:
        call(factory, *args, **options)
    assert _snapshot(factory) == before, "a refused request changed the database"
    assert caught.value.message
    return caught.value.code, caught.value.status


def _assert_issued(factory, actor, role, tenant_id):
    keys_before, events_before = _snapshot(factory)
    issued = _issue(factory, actor, role=role, tenant_id=tenant_id)
    keys, events = _snapshot(factory)
    assert set(keys) - set(keys_before) == {issued.record.key_id}
    assert {key_id: keys[key_id] for key_id in keys_before} == keys_before
    assert keys[issued.record.key_id] == (tenant_id, "new key", role, "active", False, None, issued.plaintext[:8],
                                          auth.hash_api_key(issued.plaintext))
    assert len(events) == len(events_before) + 1
    assert events[-1][:4] == (tenant_id, actor.label, "api_key.created", "created")
    assert issued.plaintext not in repr(issued) and issued.plaintext not in repr(events)


def _assert_revoked(factory, actor, key_id, tenant_id):
    keys_before, events_before = _snapshot(factory)
    assert _revoke(factory, actor, key_id) == admin.RevokeResult(revoked_key_ids=(key_id,))
    keys, events = _snapshot(factory)
    assert [k for k in keys if keys[k] != keys_before[k]] == [key_id] and set(keys) == set(keys_before)
    assert keys[key_id][3:5] == ("revoked", True) and keys[key_id][5] is not None
    assert len(events) == len(events_before) + 1
    assert events[-1][:4] == (tenant_id, actor.label, "api_key.revoked", "revoked")


# --- D6: issue ------------------------------------------------------------------------------------------------------


def test_the_role_lists_of_this_file_cover_every_api_key_role():
    assert sorted(ALL_ROLES) == sorted(auth.API_KEY_ROLES)


@tenant_actors
def test_tenant_admin_issues_delegable_roles_in_its_own_tenant(db, actor):
    for role in DELEGABLE:
        _assert_issued(db, actor, role, OWN)


@tenant_actors
def test_tenant_admin_cannot_issue_any_other_role(db, actor):
    for role in PLATFORM:
        assert _refused(db, _issue, actor, role=role) == ("platform_role_requires_platform_key", 403), role
    for role in DOMAIN:
        assert _refused(db, _issue, actor, role=role) == ("role_not_delegable", 403), role


@tenant_actors
def test_tenant_admin_cannot_issue_for_another_tenant(db, actor):
    """The tenant is checked before the role, and a tenant that does not exist answers the same."""
    for role in ALL_ROLES:
        for tenant_id in (OTHER, "t-missing"):
            assert _refused(db, _issue, actor, role=role, tenant_id=tenant_id) == ("cross_tenant_denied", 403), role


@platform_actors
def test_platform_actors_issue_every_role_for_any_tenant(db, actor):
    for role in ALL_ROLES:
        _assert_issued(db, actor, role, OWN)
    _assert_issued(db, actor, "viewer", OTHER)


@pytest.mark.parametrize("actor_role", NO_KEY_ADMIN)
def test_other_roles_manage_no_keys(db, actor_role):
    for actor in (_key_actor(actor_role), _dashboard_actor(actor_role, OWN), _dashboard_actor(actor_role, None)):
        for target, role in [(target, role) for target in (OWN, OTHER) for role in ALL_ROLES]:
            assert _refused(db, _issue, actor, role=role, tenant_id=target) == ("insufficient_role", 403), (target, role)
            assert _refused(db, _revoke, actor, f"key_{target}_{role}") == ("insufficient_role", 403), (target, role)


@pytest.mark.parametrize("role", ["approver", "Admin", "admin ", ""])
def test_an_unknown_role_is_invalid_for_everyone_who_may_manage_the_tenant(db, role):
    for actor in (AUTH_OFF, _key_actor("admin"), _key_actor("tenant_admin")):
        assert _refused(db, _issue, actor, role=role) == ("invalid_role", 422)
    assert _refused(db, _issue, AUTH_OFF, role=role, tenant_id="t-missing") == ("invalid_role", 422)
    assert _refused(db, _issue, _key_actor("tenant_admin", OTHER), role=role) == ("cross_tenant_denied", 403)


def test_a_new_role_is_not_delegable_until_it_is_classified(db, monkeypatch):
    monkeypatch.setattr(auth, "API_KEY_ROLES", (*auth.API_KEY_ROLES, "brand_new"))
    monkeypatch.setattr(admin, "API_KEY_ROLES", auth.API_KEY_ROLES)
    assert _refused(db, _issue, _key_actor("tenant_admin"), role="brand_new") == ("role_not_delegable", 403)
    _assert_issued(db, _key_actor("admin"), "brand_new", OWN)


def test_a_missing_tenant_is_not_created(db):
    assert _refused(db, _issue, _key_actor("admin"), tenant_id="t-missing") == ("tenant_not_found", 404)
    assert _refused(db, _issue, _key_actor("tenant_admin", "t-missing"), tenant_id="t-missing") == ("tenant_not_found", 404)


def test_a_tenant_admin_without_a_tenant_manages_nothing(db):
    """Not a valid Dashboard account; it must not become a platform actor or fall back to the default tenant."""
    actor = _dashboard_actor("tenant_admin", None)
    for tenant_id in (OWN, "default", ""):
        assert _refused(db, _issue, actor, tenant_id=tenant_id) == ("cross_tenant_denied", 403)
    assert _refused(db, _revoke, actor, f"key_{OWN}_viewer") == ("cross_tenant_denied", 403)


def test_a_blank_target_is_not_the_own_tenant(db):
    """``require_tenant_scope`` reads a blank target as "my own tenant"; here it is a tenant ID like any other."""
    actor = _key_actor("tenant_admin")
    assert _refused(db, _issue, actor, tenant_id="") == ("cross_tenant_denied", 403)

    async def seed():
        async with db() as session:
            session.add(Tenant(tenant_id="", display_name="blank", status="active"))
            session.add(TenantApiKey(key_id="key_blank", tenant_id="", name="blank", key_prefix="rg_abcde",
                                     key_hash=auth.hash_api_key("key_blank"), role="viewer", status="active", revoked=False))
            await session.commit()

    _run(seed())
    for actor in TENANT_ACTORS.values():
        assert _refused(db, _issue, actor, tenant_id="") == ("cross_tenant_denied", 403)
        assert _refused(db, _revoke, actor, "key_blank") == ("cross_tenant_denied", 403)
    _assert_revoked(db, _key_actor("admin"), "key_blank", "")


@pytest.mark.parametrize("role", PLATFORM)
def test_a_platform_role_without_platform_scope_manages_nothing(db, role):
    actor = ApiKeyActor(kind="dashboard", role=role, tenant_id=OWN, label="user:x", is_platform=False)
    for target in (OWN, OTHER):
        assert _refused(db, _issue, actor, tenant_id=target) == ("insufficient_role", 403)
        assert _refused(db, _revoke, actor, f"key_{target}_viewer") == ("insufficient_role", 403)


def test_platform_scope_does_not_lift_the_limits_of_a_tenant_admin(db):
    actor = ApiKeyActor(kind="dashboard", role="tenant_admin", tenant_id=OWN, label="user:x", is_platform=True)
    assert _refused(db, _issue, actor, tenant_id=OTHER) == ("cross_tenant_denied", 403)
    assert _refused(db, _issue, actor, role="admin") == ("platform_role_requires_platform_key", 403)
    assert _refused(db, _revoke, actor, f"key_{OTHER}_viewer") == ("cross_tenant_denied", 403)
    assert _refused(db, _revoke, actor, f"key_{OWN}_admin") == ("key_managed_by_platform", 403)
    _assert_issued(db, actor, "viewer", OWN)


# --- D6: revoke -----------------------------------------------------------------------------------------------------


@tenant_actors
def test_tenant_admin_revokes_delegable_roles_in_its_own_tenant(db, actor):
    for role in DELEGABLE:
        _assert_revoked(db, actor, f"key_{OWN}_{role}", OWN)


@tenant_actors
def test_tenant_admin_cannot_revoke_a_key_the_platform_manages(db, actor):
    for role in (*PLATFORM, *DOMAIN):
        assert _refused(db, _revoke, actor, f"key_{OWN}_{role}") == ("key_managed_by_platform", 403), role


@tenant_actors
def test_tenant_admin_cannot_revoke_a_key_of_another_tenant(db, actor):
    for role in ALL_ROLES:
        assert _refused(db, _revoke, actor, f"key_{OTHER}_{role}") == ("cross_tenant_denied", 403), role


@platform_actors
def test_platform_actors_revoke_every_role_in_any_tenant(db, actor):
    for role in ALL_ROLES:
        _assert_revoked(db, actor, f"key_{OWN}_{role}", OWN)
    _assert_revoked(db, actor, f"key_{OTHER}_viewer", OTHER)


def test_revoking_a_key_that_does_not_exist(db):
    for actor in (AUTH_OFF, _key_actor("admin"), _key_actor("tenant_admin")):
        assert _refused(db, _revoke, actor, "key_missing") == ("api_key_not_found", 404)


# --- governance events: the shapes written up to v1.6.5 ---------------------------------------------------------------


def _created_and_revoked(factory, actor) -> tuple[TenantApiKey, tuple, tuple]:
    record = _issue(factory, actor, name="ops key").record
    _revoke(factory, actor, record.key_id)
    created, revoked = _snapshot(factory)[1]
    return record, created, revoked


@pytest.mark.parametrize("context", [_ctx("tenant_admin"), _ctx("admin", "default", "legacy", "env"), AuthContext(enabled=False)],
                         ids=["database key", "environment key", "authentication off"])
def test_api_events_keep_their_shape(db, context):
    record, created, revoked = _created_and_revoked(db, ApiKeyActor.from_auth(context))
    assert created == (OWN, _event_actor(context), "api_key.created", "created", f"API key {record.key_id} created.",
                       {"key_id": record.key_id, "role": "viewer", "actor_key_id": context.key_id})
    assert revoked == (OWN, _event_actor(context), "api_key.revoked", "revoked", f"API key {record.key_id} revoked.",
                       {"actor_key_id": context.key_id})


@pytest.mark.parametrize(("actor", "label"), [(TENANT_ACTORS["dashboard"], "user:alice"),
                                              (PLATFORM_ACTORS["dashboard sign-in off"], "dashboard-admin")])
def test_dashboard_events_keep_their_shape(db, actor, label):
    record, created, revoked = _created_and_revoked(db, actor)
    assert created == (OWN, label, "api_key.created", "created", f"API key ops key (viewer) issued for tenant {OWN}.",
                       {"key_id": record.key_id, "role": "viewer", "key_prefix": record.key_prefix})
    assert revoked == (OWN, label, "api_key.revoked", "revoked",
                       f"API key ops key (id={record.key_id}) revoked from Governance Dashboard.",
                       {"key_id": record.key_id, "key_prefix": record.key_prefix})


def test_cli_events_keep_their_shape(db):
    record, created, revoked = _created_and_revoked(db, CLI)
    assert created == (OWN, "cli", "api_key.created", "created", f"API key {record.key_id} (viewer) created from the CLI.",
                       {"key_id": record.key_id, "role": "viewer", "key_prefix": record.key_prefix, "name": "ops key"})
    assert revoked == (OWN, "cli", "api_key.revoked", "revoked", f"API key {record.key_id} revoked from the CLI.",
                       {"key_id": record.key_id, "key_prefix": record.key_prefix})


@pytest.mark.parametrize(("actor", "kind"), [
    (TENANT_ACTORS["key"], provenance.CREATOR_KEY),
    (PLATFORM_ACTORS["environment admin key"], provenance.CREATOR_ENV),
    (TENANT_ACTORS["dashboard"], provenance.CREATOR_USER),
    (CLI, provenance.CREATOR_CLI),
    (AUTH_OFF, provenance.CREATOR_UNKNOWN),
])
def test_provenance_reads_the_creator_of_an_issued_key(db, actor, kind):
    record = _issue(db, actor).record

    async def read():
        async with db() as session:
            return (await provenance.creators_for_keys(session, [record]))[record.key_id]

    creator = _run(read())
    assert (creator.kind, creator.reason) == (kind, "no_actor" if actor is AUTH_OFF else "")


# --- options of later phases ----------------------------------------------------------------------------------------


def test_issue_refuses_a_lifetime_of_no_days(db):
    """The options of ``issue_api_key`` and ``commit`` are supported since P3a.2 (``test_v166_key_issuer.py``)."""
    assert _refused(db, _issue, AUTH_OFF, expires_in_days=0) == ("invalid_expires_in_days", 422)


@pytest.mark.parametrize("options", [{"cascade": True}, {"cascade": True, "commit": False}])
def test_revoke_supports_every_option(db, options):
    """``cascade`` is supported since P3a.3 (``test_v166_key_cascade.py``)."""
    assert _revoke(db, AUTH_OFF, f"key_{OWN}_viewer", **options).revoked_key_ids == (f"key_{OWN}_viewer",)


def test_the_signatures_are_the_agreed_ones():
    def shape(function):
        return [(p.name, p.kind.name, p.default) for p in inspect.signature(function).parameters.values()]

    empty = inspect.Parameter.empty
    keyword = "KEYWORD_ONLY"
    assert shape(admin.issue_api_key) == [
        ("session", "POSITIONAL_OR_KEYWORD", empty), ("actor", keyword, empty), ("tenant_id", keyword, empty),
        ("name", keyword, empty), ("role", keyword, empty), ("expires_in_days", keyword, None),
        ("prepared", keyword, None), ("commit", keyword, True)]
    assert shape(admin.revoke_api_key) == [
        ("session", "POSITIONAL_OR_KEYWORD", empty), ("actor", keyword, empty), ("key_id", keyword, empty),
        ("cascade", keyword, False), ("commit", keyword, True)]
    assert list(inspect.signature(ApiKeyActor).parameters) == ["kind", "role", "tenant_id", "label", "is_platform"]


# --- ApiKeyActor ----------------------------------------------------------------------------------------------------


def test_actor_from_an_auth_context():
    assert ApiKeyActor.from_auth(_ctx("tenant_admin")) == ApiKeyActor("key", "tenant_admin", OWN, "key:key_caller", False)
    assert ApiKeyActor.from_auth(_ctx("super_admin")) == ApiKeyActor("key", "super_admin", OWN, "key:key_caller", True)
    assert ApiKeyActor.from_auth(_ctx("admin", OWN, "legacy", "env")) == ApiKeyActor("env", "admin", OWN, "key:legacy", True)
    assert ApiKeyActor.from_auth(_ctx("tenant_admin", None)).tenant_id == "default"
    assert AUTH_OFF == ApiKeyActor("auth_disabled", "admin", None, "", True)
    assert ApiKeyActor.from_auth(AuthContext(enabled=False, role="viewer")) == AUTH_OFF
    nameless = _ctx("viewer", OWN, "")
    assert ApiKeyActor.from_auth(nameless).label == _event_actor(nameless) == f"tenant:{OWN}"


def test_actor_from_a_dashboard_principal():
    assert _dashboard_actor("tenant_admin", OWN) == ApiKeyActor("dashboard", "tenant_admin", OWN, "user:alice", False)
    assert _dashboard_actor("auditor", None) == ApiKeyActor("dashboard", "auditor", None, "user:alice", True)
    assert ApiKeyActor.from_principal(LOCAL_ADMIN, "dashboard-admin") == ApiKeyActor("dashboard", "admin", None, "dashboard-admin", True)


# --- D7: project_actor ----------------------------------------------------------------------------------------------

LABELS = {  # label -> what a reader bound to OWN sees
    f"key:key_{OWN}_viewer": f"key:key_{OWN}_viewer",
    f"key:key_{OWN}_admin": f"key:key_{OWN}_admin",  # a platform key of this tenant is in the tenant's own key list
    f"key:key_{OTHER}_viewer": "platform",
    "key:key_missing": "platform",
    "key:legacy": "platform",
    "key:": "platform",
    "user:own": "user:own",
    "user:other": "platform",
    "user:root": "platform",  # a platform account: no tenant
    "user:missing": "platform",
    "dashboard-admin": "platform",
    provenance.ENV_LABEL: "platform",
    "cli": "cli",
    "system:startup": "system:startup",
    "system": "platform",
    "clip": "platform",
    "": "",
}


@pytest.fixture
def actor_tenants(db):
    async def load():
        async with db() as session:
            for username, tenant_id in (("own", OWN), ("other", OTHER), ("root", None)):
                role = "tenant_admin" if tenant_id else "admin"
                session.add(DashboardUser(user_id=f"usr_{username}", username=username, role=role, tenant_id=tenant_id))
            await session.commit()
        async with db() as session:
            return await admin.load_actor_tenants(session, LABELS)

    return _run(load())


def test_only_known_owners_are_loaded(actor_tenants):
    assert actor_tenants == {
        f"key:key_{OWN}_viewer": OWN, f"key:key_{OWN}_admin": OWN, f"key:key_{OTHER}_viewer": OTHER,
        "user:own": OWN, "user:other": OTHER, "user:root": None,
    }


def test_loading_without_key_or_user_labels_needs_no_query():
    assert _run(admin.load_actor_tenants(None, ["cli", "", "system:startup", "dashboard-admin"])) == {}


@tenant_actors
def test_a_tenant_reader_sees_platform_for_every_foreign_actor(actor_tenants, actor):
    assert {label: admin.project_actor(actor, label, actor_tenants) for label in LABELS} == LABELS


@platform_actors
def test_a_platform_reader_sees_every_actor(actor_tenants, actor):
    assert [admin.project_actor(actor, label, actor_tenants) for label in LABELS] == list(LABELS)
    assert [admin.project_actor(actor, label) for label in LABELS] == list(LABELS)


def test_a_platform_auditor_sees_every_actor(actor_tenants):
    """Reading for the platform needs no platform role."""
    reader = _dashboard_actor("auditor", None)
    assert [admin.project_actor(reader, label, actor_tenants) for label in LABELS] == list(LABELS)


def test_a_tenant_admin_reader_is_never_a_platform_reader(actor_tenants):
    """A damaged account row without a tenant counts as platform scope; it must not reveal who acts for the platform."""
    reader = _dashboard_actor("tenant_admin", None)
    assert reader.is_platform is True
    shown = {label for label in LABELS if admin.project_actor(reader, label, actor_tenants) != "platform"}
    assert shown == {"cli", "system:startup", ""}


def test_without_loaded_owners_the_projection_hides_every_key_and_user():
    reader = TENANT_ACTORS["key"]
    shown = {label for label in LABELS if admin.project_actor(reader, label) != "platform"}
    assert shown == {"cli", "system:startup", ""}


def test_a_reader_without_a_tenant_does_not_match_platform_accounts(actor_tenants):
    reader = ApiKeyActor(kind="dashboard", role="viewer", tenant_id=None, label="user:x", is_platform=False)
    assert admin.project_actor(reader, "user:root", actor_tenants) == "platform"
