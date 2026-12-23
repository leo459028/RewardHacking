"""v1.6.6 P2a: the API key endpoints of a tenant (``app/api/routers/tenants.py``, D6).

A ``tenant_admin`` lists, issues and revokes keys of its own tenant, limited to the delegable roles; platform keys keep
their full access. Every refusal is checked against the whole database in a new session: no row added or changed.
Assertion messages show the status and the error code only, because an answer to an issue request holds a new key."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from app.models.access import DashboardUser
from app.models.governance_event import GovernanceEvent
from app.models.tenant import TenantApiKey
from app.services.auth import API_KEY_ROLES, hash_api_key
from tests.scope_table_v166 import ROWS
from tests.v166_fixtures import SLUG_B, Tenant, World, world  # noqa: F401 - pytest fixture

DELEGABLE = ("viewer", "operator", "reviewer", "tenant_admin", "end_user")
PLATFORM = ("admin", "super_admin")
DOMAIN = ("finops_admin", "auditor")
MANAGED_BY_PLATFORM = (*PLATFORM, *DOMAIN)
NO_KEY_ADMIN = ("viewer", "operator", "reviewer", "end_user", *DOMAIN)

ONE_KEY_AND_ITS_EVENT = {"tenant_api_keys": "+", "governance_events": "+", "audit_chain_entries": "+"}
ONE_REQUEST_AND_ITS_EVENT = {"change_requests": "+", "governance_events": "+", "audit_chain_entries": "+"}
REVOKED_AND_ITS_EVENT = {**ONE_KEY_AND_ITS_EVENT, "tenant_api_keys": "~"}
RECORD_FIELDS = {"key_id", "tenant_id", "name", "key_prefix", "role", "status", "revoked", "created_at", "revoked_at",
                 "expires_at", "issued_by_key_id"}


def _expect(response, status: int, code: str | None = None) -> Any:
    """Assert the exact status and error code; return the body. Never shows the body of an answer."""
    body = response.json()
    assert (response.status_code, body["error"]["code"] if response.status_code >= 400 else None) == (status, code)
    return body


def _path(tenant: Tenant, key_id: str | None = None) -> str:
    base = f"/v1/tenants/{tenant.tenant_id}/api-keys"
    return base if key_id is None else f"{base}/{key_id}/revoke"


def _issue(world: World, caller: str, target: Tenant, role: str, name: str = "new key"):  # noqa: F811
    """Tenant A's ``caller`` key issues a key in ``target``."""
    return world.call(caller, "POST", _path(target), json={"name": name, "role": role})


def _refused(world: World, caller: str, method: str, path: str, status: int, code: str, **kwargs) -> dict[str, Any]:  # noqa: F811
    before = world.snapshot()
    body = _expect(world.call(caller, method, path, **kwargs), status, code)
    assert world.diff(before) == {}, "a refused request changed the database"
    return body


def _kinds(changes) -> dict[str, str]:
    return {table: change.kinds for table, change in changes.items()}


def _last_event(world: World) -> tuple:  # noqa: F811
    event = world.rows(GovernanceEvent)[-1]
    return event.tenant_id, event.user_id, event.event_type, event.decision, event.reason, event.details


def _row_id(world: World, key_id: str) -> int:  # noqa: F811
    return world.row(TenantApiKey, key_id=key_id).id


def test_the_role_lists_of_this_file_cover_every_api_key_role():
    assert sorted((*DELEGABLE, *MANAGED_BY_PLATFORM)) == sorted(API_KEY_ROLES)
    assert sorted((*NO_KEY_ADMIN, *PLATFORM, "tenant_admin")) == sorted(API_KEY_ROLES)


# --- list -----------------------------------------------------------------------------------------------------------


def test_tenant_admin_lists_every_key_of_its_own_tenant(world: World):  # noqa: F811
    """Keys it cannot revoke are listed too: only then is it known whom to ask."""
    response = world.call("tenant_admin", "GET", _path(world.a))
    listed = _expect(response, 200)
    assert len(listed) == len(API_KEY_ROLES)
    assert {item["key_id"]: item["role"] for item in listed} == {key_id: role for role, key_id in world.a.key_ids.items()}
    assert {frozenset(item) for item in listed} == {frozenset(RECORD_FIELDS)}
    assert SLUG_B not in response.text
    assert not any(plaintext in response.text or hash_api_key(plaintext) in response.text for plaintext in world.a.keys.values())


def test_a_key_issued_by_the_platform_shows_no_foreign_key_id(world: World):  # noqa: F811
    """A platform key stored in tenant B issues a key in A; A sees the new key and nothing of B. The answer to the
    issuing key names that key itself, and nothing else of B."""
    issued = world.call("admin", "POST", _path(world.a), tenant=world.b, json={"name": "from the platform", "role": "viewer"})
    key_id = _expect(issued, 200)["key_id"]
    assert _last_event(world)[1] == f"key:{world.b.key_ids['admin']}"
    listed = world.call("tenant_admin", "GET", _path(world.a))
    revoked = world.call("tenant_admin", "POST", _path(world.a, key_id))
    assert key_id in {item["key_id"] for item in _expect(listed, 200)}
    assert _expect(revoked, 200)["key_id"] == key_id
    for response in (listed, revoked):
        assert (world.b.key_ids["admin"] in response.text, SLUG_B in response.text) == (False, False)
    own_answer = issued.json()
    assert own_answer.pop("issued_by_key_id") == world.b.key_ids["admin"]
    assert SLUG_B not in json.dumps(own_answer)


def test_who_issued_a_key_as_each_reader_sees_it(world: World):  # noqa: F811
    """D7, D11: a tenant reads ``platform`` for an issuer outside it. Only the answer changes, never the stored row."""
    tenant_a, tenant_b = world.a.tenant_id, world.b.tenant_id
    own, foreign = world.a.key_ids["operator"], world.b.key_ids["admin"]
    seen_by_tenant = {  # issued_by_key_id -> what a reader of tenant A sees
        own: own,
        foreign: "platform",
        "key_deleted": "platform",
        "env": "platform",
        "dashboard:usr_own": "dashboard:usr_own",
        "dashboard:usr_foreign": "platform",
        "dashboard:usr_root": "platform",
        "dashboard:usr_deleted": "platform",
        "dashboard:local-admin": "platform",
        "cli": "cli",
        "auth_disabled": "auth_disabled",
        None: None,
    }
    issuer_of = {f"key_issued_{number}": issuer for number, issuer in enumerate(seen_by_tenant)}

    async def seed():
        async with world.session_factory() as session:
            for name, tenant_id in (("own", tenant_a), ("foreign", tenant_b), ("root", None)):
                role = "tenant_admin" if tenant_id else "admin"
                session.add(DashboardUser(user_id=f"usr_{name}", username=name, role=role, tenant_id=tenant_id))
            session.add_all(TenantApiKey(
                key_id=key_id, tenant_id=tenant_a, name=key_id, key_prefix="rg_abcde", key_hash=hash_api_key(key_id), role="viewer",
                status="active", revoked=False, issued_by_key_id=issuer) for key_id, issuer in issuer_of.items())
            await session.commit()

    asyncio.run(seed())
    before = world.snapshot()
    for caller, tenant, expected in (("tenant_admin", world.a, seen_by_tenant), ("admin", world.b, {issuer: issuer for issuer in seen_by_tenant})):
        listed = _expect(world.call(caller, "GET", _path(world.a), tenant=tenant), 200)
        shown = {item["key_id"]: item["issued_by_key_id"] for item in listed if item["key_id"] in issuer_of}
        assert shown == {key_id: expected[issuer] for key_id, issuer in issuer_of.items()}, caller
    assert world.diff(before) == {}
    for key_id, issuer in issuer_of.items():
        assert _expect(world.call("tenant_admin", "POST", _path(world.a, key_id)), 200)["issued_by_key_id"] == seen_by_tenant[issuer]
        assert world.row(TenantApiKey, key_id=key_id).issued_by_key_id == issuer
    issued = _expect(_issue(world, "tenant_admin", world.a, "viewer"), 200)
    assert issued["issued_by_key_id"] == world.a.key_ids["tenant_admin"]


# --- issue ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", DELEGABLE)
def test_tenant_admin_issues_a_delegable_role(world: World, role):  # noqa: F811
    before = world.snapshot()
    created = _expect(_issue(world, "tenant_admin", world.a, role), 200)
    changes = world.diff(before)
    assert _kinds(changes) == ONE_KEY_AND_ITS_EVENT and list(changes["tenant_api_keys"].added) == [created["key_id"]]
    stored = world.row(TenantApiKey, key_id=created["key_id"])
    assert (stored.tenant_id, stored.name, stored.role, stored.status, stored.revoked) == (
        world.a.tenant_id, "new key", role, "active", False)
    plaintext = created["plaintext_key"]
    assert (stored.key_hash == hash_api_key(plaintext), stored.key_prefix == plaintext[:8]) == (True, True)
    in_database = any(plaintext in str(row) for change in changes.values() for row in change.touched)
    assert not in_database, "the plaintext key was stored"
    actor_id = world.a.key_ids["tenant_admin"]
    assert _last_event(world) == (
        world.a.tenant_id, f"key:{actor_id}", "api_key.created", "created", f"API key {created['key_id']} created.",
        {"key_id": created["key_id"], "role": role, "actor_key_id": actor_id})


def test_the_answer_to_an_issue_request_keeps_its_shape(world: World):  # noqa: F811
    created = _expect(_issue(world, "tenant_admin", world.a, "viewer"), 200)
    assert set(created) == RECORD_FIELDS | {"plaintext_key"}
    record = {name: value for name, value in created.items() if name != "plaintext_key"}
    listed = {item["key_id"]: item for item in _expect(world.call("tenant_admin", "GET", _path(world.a)), 200)}
    assert listed[created["key_id"]] == record


@pytest.mark.parametrize(("role", "code"), [
    *((role, "platform_role_requires_platform_key") for role in PLATFORM),
    *((role, "role_not_delegable") for role in DOMAIN),
])
def test_tenant_admin_cannot_issue_any_other_role(world: World, role, code):  # noqa: F811
    """The comparison covers every table, so no change request is waiting either."""
    _refused(world, "tenant_admin", "POST", _path(world.a), 403, code, json={"name": "x", "role": role})


@pytest.mark.parametrize("caller", ("tenant_admin", *PLATFORM))
def test_an_unknown_role_is_invalid(world: World, caller):  # noqa: F811
    body = _refused(world, caller, "POST", _path(world.a), 422, "invalid_role", json={"name": "x", "role": "approver"})
    assert body["error"]["message"] == "Role must be a supported RBAC role."


@pytest.mark.parametrize("caller", PLATFORM)
def test_platform_keys_issue_every_role_in_any_tenant(world: World, caller):  # noqa: F811
    """Directly, except a platform role: that is a request for a second person (D12)."""
    for target in (world.a, world.b):
        for role in API_KEY_ROLES:
            before = world.snapshot()
            if role in PLATFORM:
                requested = _expect(_issue(world, caller, target, role), 202)["api_key"]
                assert _kinds(world.diff(before)) == ONE_REQUEST_AND_ITS_EVENT, role
                assert (requested["tenant_id"], requested["role"], requested["active"]) == (target.tenant_id, role, False)
                assert world.rows(TenantApiKey, key_id=requested["key_id"]) == []
                continue
            created = _expect(_issue(world, caller, target, role), 200)
            assert _kinds(world.diff(before)) == ONE_KEY_AND_ITS_EVENT, role
            stored = world.row(TenantApiKey, key_id=created["key_id"])
            assert (stored.tenant_id, stored.role, stored.status) == (target.tenant_id, role, "active")


# --- revoke ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("by_row_id", [False, True], ids=["key_id", "row_id"])
@pytest.mark.parametrize("caller", ("tenant_admin", *PLATFORM))
def test_revoking_a_key_by_either_id(world: World, caller, by_row_id):  # noqa: F811
    key_id = world.a.key_ids["viewer"]
    named = str(_row_id(world, key_id)) if by_row_id else key_id
    before = world.snapshot()
    answer = _expect(world.call(caller, "POST", _path(world.a, named)), 200)
    assert set(answer) == RECORD_FIELDS
    assert (answer["key_id"], answer["status"], answer["revoked"]) == (key_id, "revoked", True) and answer["revoked_at"]
    changes = world.diff(before)
    assert _kinds(changes) == REVOKED_AND_ITS_EVENT
    assert changes["tenant_api_keys"].changed == {key_id: {"status", "revoked", "revoked_at"}}
    actor_id = world.a.key_ids[caller]
    assert _last_event(world) == (
        world.a.tenant_id, f"key:{actor_id}", "api_key.revoked", "revoked", f"API key {key_id} revoked.",
        {"actor_key_id": actor_id})


def test_tenant_admin_revokes_every_delegable_role(world: World):  # noqa: F811
    issued = {role: _expect(_issue(world, "tenant_admin", world.a, role), 200) for role in DELEGABLE}
    for role, created in issued.items():
        headers = {"X-API-Key": created["plaintext_key"]}
        assert world.client.get("/v1/runs", headers=headers).status_code == 200, role
        _expect(world.call("tenant_admin", "POST", _path(world.a, created["key_id"])), 200)
        stored = world.row(TenantApiKey, key_id=created["key_id"])
        assert (stored.status, stored.revoked) == ("revoked", True), role
        _expect(world.client.get("/v1/runs", headers=headers), 401, "invalid_api_key")


@pytest.mark.parametrize("role", MANAGED_BY_PLATFORM)
def test_a_key_the_platform_manages_is_revoked_by_the_platform_only(world: World, role):  # noqa: F811
    key_id = world.a.key_ids[role]
    for named in (key_id, str(_row_id(world, key_id))):
        _refused(world, "tenant_admin", "POST", _path(world.a, named), 403, "key_managed_by_platform")
    _expect(world.call("admin", "POST", _path(world.a, key_id), tenant=world.b), 200)
    stored = world.row(TenantApiKey, key_id=key_id)
    assert (stored.status, stored.revoked) == ("revoked", True)


# --- who may not ----------------------------------------------------------------------------------------------------


def test_tenant_admin_manages_no_key_of_another_tenant(world: World):  # noqa: F811
    """The same answer whatever the request names, so it does not tell which tenants and keys exist."""
    missing = Tenant("missing", "missing-v166", {}, {})
    for target, key_ids in ((world.b, [*world.b.key_ids.values(), "key_missing"]), (missing, ["key_missing"])):
        requests = [("GET", _path(target), {})]
        requests += [("POST", _path(target), {"json": {"name": "x", "role": role}}) for role in (*API_KEY_ROLES, "approver")]
        requests += [("POST", _path(target, key_id), {}) for key_id in key_ids]
        for method, path, options in requests:
            body = _refused(world, "tenant_admin", method, path, 403, "cross_tenant_denied", **options)
            assert body["error"]["message"] == "The target belongs to a different tenant than the API key."


@pytest.mark.parametrize("caller", ("tenant_admin", "admin"))
def test_a_key_is_found_only_under_its_own_tenant(world: World, caller):  # noqa: F811
    foreign = world.b.key_ids["viewer"]
    for named in (foreign, str(_row_id(world, foreign)), "key_missing", "999999"):
        body = _refused(world, caller, "POST", _path(world.a, named), 404, "http_error")
        assert body == {"error": {"code": "http_error", "message": "API key not found."}}


def test_a_platform_key_gets_404_for_a_missing_tenant(world: World):  # noqa: F811
    body = _refused(world, "admin", "POST", "/v1/tenants/missing-v166/api-keys", 404, "http_error", json={"name": "x", "role": "viewer"})
    assert body == {"error": {"code": "http_error", "message": "Tenant not found."}}


@pytest.mark.parametrize("caller", NO_KEY_ADMIN)
def test_no_other_role_manages_keys(world: World, caller):  # noqa: F811
    for target in (world.a, world.b):
        _refused(world, caller, "GET", _path(target), 403, "insufficient_role")
        _refused(world, caller, "POST", _path(target), 403, "insufficient_role", json={"name": "x", "role": "viewer"})
        _refused(world, caller, "POST", _path(target, target.key_ids["viewer"]), 403, "insufficient_role")


# --- what an issued key reaches -------------------------------------------------------------------------------------

PLATFORM_ROWS = [row for row in ROWS if row.scope == "platform"]
# Requests that pass validation, so that the role check answers; every other endpoint needs no body.
JUDGE_PROFILE = {"provider": "openai_compatible", "model": "m"}
BODIES: dict[tuple[str, str], dict[str, Any]] = {
    ("POST", "/v1/control-plane/workflows"): {"workflow_id": "w", "version": "1", "task_type": "analysis", "display_name": "w"},
    ("POST", "/v1/control-plane/tools"): {"tool_name": "t", "display_name": "t"},
    ("POST", "/v1/control-plane/mcp-servers"): {"mcp_server_id": "mcp-v166"},
    ("POST", "/v1/tenants"): {"tenant_id": "new-v166", "display_name": "new"},
    ("PATCH", "/v1/tenants/{tenant_id}"): {"display_name": "renamed"},
    ("POST", "/v1/pricing"): {"resource_type": "model", "price_unit": "per_1m_tokens", "unit_price": "1"},
    ("PATCH", "/v1/pricing/{pricing_id}"): {},
    ("PATCH", "/v1/admin/finops/pricing/{pricing_id}"): {},
    ("POST", "/v1/admin/finops/pricing/import/apply"): {},
    ("POST", "/v1/evaluations/judge/profiles"): {"name": "judge-v166", "config": JUDGE_PROFILE},
    ("PUT", "/v1/evaluations/judge/profiles/{name}"): {"version": 1, "config": JUDGE_PROFILE},
    ("POST", "/v1/honeypots/{probe_id}/enabled"): {"enabled": False},
    ("POST", "/v1/operations/evidence"): {"evidence_type": "e", "status": "pass", "summary": "s"},
    ("POST", "/v1/operations/release-gates"): {"release_version": "v0"},
    ("POST", "/v1/retention/plans/{purge_id}/apply"): {"plan_digest": "d", "confirm": True},
    ("POST", "/v1/legal-holds/{hold_id}/release"): {"release_reason": "r"},
}
# The retention service checks the role of this endpoint itself and answers with its own code.
OWN_ROLE_CODE = {("POST", "/v1/legal-holds/{hold_id}/release"): "legal_hold_forbidden"}


def test_the_platform_endpoints_are_closed_to_delegable_roles():
    """In the scope table; an endpoint that is still open today has a planned role change."""
    assert len(PLATFORM_ROWS) >= 35 and BODIES.keys() | OWN_ROLE_CODE.keys() <= {row.key for row in PLATFORM_ROWS}
    assert [row.key for row in PLATFORM_ROWS if row.roles_target & set(DELEGABLE)] == []
    still_open = [row for row in PLATFORM_ROWS if row.roles_current & set(DELEGABLE)]
    assert all(any("roles" in gap.what.partition(":")[0] for gap in row.gaps) for row in still_open)


@pytest.mark.parametrize("role", DELEGABLE)
def test_an_issued_key_reaches_no_platform_endpoint(world: World, role):  # noqa: F811
    headers = {"X-API-Key": _expect(_issue(world, "tenant_admin", world.a, role), 200)["plaintext_key"]}
    assert world.client.get("/v1/runs", headers=headers).status_code == 200  # the key itself works
    before, wrong = world.snapshot(), {}
    for row in PLATFORM_ROWS:
        if role in row.roles_current:  # a planned role change of the scope table (test above)
            continue
        path = row.path.replace("{tenant_id}", world.a.tenant_id).replace("{", "").replace("}", "")
        response = world.client.request(row.method, path, headers=headers, json=BODIES.get(row.key))
        answer = (response.status_code, json.loads(response.text).get("error", {}).get("code"))
        if answer != (403, OWN_ROLE_CODE.get(row.key, "insufficient_role")):
            wrong[row.key] = answer
    assert wrong == {}
    assert world.diff(before) == {}
