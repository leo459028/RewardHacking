"""v1.6.6 P3b.2: ``POST /v1/tenants/{tenant_id}/api-keys`` for platform roles (plan D12, D13).

A platform role is always answered with ``202`` and a change request; the key works only after a second person approved
it. Other roles keep the flat ``200``. Both accept ``expires_in_days`` and both forbid caching. Assertion messages never
show a body, because an answer to an issue request holds a new key."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import update

from app.core.config import get_settings
from app.jobs import api_keys as api_keys_cli
from app.main import app
from app.models.access import ChangeRequest
from app.models.governance_event import GovernanceEvent
from app.models.tenant import Tenant as TenantRow
from app.models.tenant import TenantApiKey
from app.schemas import audit as schemas
from app.services import change_requests as crs
from app.services.access.principal import Principal
from app.services.auth import API_KEY_ROLES, hash_api_key
from tests.v166_fixtures import Tenant, World, world  # noqa: F401 - pytest fixture

PLATFORM = ("admin", "super_admin")
OTHER_ROLES = tuple(role for role in API_KEY_ROLES if role not in PLATFORM)
NO_KEY_ADMIN = tuple(role for role in OTHER_ROLES if role != "tenant_admin")
DAY = timedelta(days=1)

A_REQUEST_AND_ITS_EVENT = {"change_requests": "+", "governance_events": "+", "audit_chain_entries": "+"}
KEY_FIELDS = {"key_id", "key_prefix", "name", "role", "tenant_id", "expires_at", "plaintext_key", "active"}
PAYLOAD_FIELDS = {"key_id", "key_prefix", "name", "role", "tenant_id", "expires_at", "issued_by"}
FLAT_FIELDS = {"key_id", "tenant_id", "name", "key_prefix", "role", "status", "revoked", "created_at", "revoked_at", "expires_at",
               "issued_by_key_id", "plaintext_key"}


def _path(tenant: Tenant) -> str:
    return f"/v1/tenants/{tenant.tenant_id}/api-keys"


def _expect(response, status: int, code: str | None = None) -> Any:
    """Assert the exact status and error code; return the body."""
    body = response.json()
    assert (response.status_code, body["error"]["code"] if response.status_code >= 400 else None) == (status, code)
    return body


def _ask(world: World, caller: str | None = "admin", target: Tenant | None = None, tenant: Tenant | None = None, **body):  # noqa: F811
    """``caller`` of ``tenant`` (A unless given) asks for a key in ``target`` (B unless given)."""
    body = {"name": "deploy", "role": "admin", **body}
    return world.call(caller, "POST", _path(target or world.b), tenant=tenant, json=body)


def _refused(world: World, status: int, code: str, *args, **kwargs) -> dict[str, Any]:  # noqa: F811
    before = world.snapshot()
    body = _expect(_ask(world, *args, **kwargs), status, code)
    assert world.diff(before) == {}, "a refused request changed the database"
    return body


def _kinds(changes) -> dict[str, str]:
    return {table: change.kinds for table, change in changes.items()}


def _write(world: World, model, column, value, **values) -> None:  # noqa: F811
    async def scenario():
        async with world.session_factory() as session:
            await session.execute(update(model).where(column == value).values(**values))
            await session.commit()

    asyncio.run(scenario())


def _approve(world: World, change_id: str) -> ChangeRequest:  # noqa: F811
    """A signed-in platform administrator approves, as the Dashboard page does."""
    bob = Principal(user_id="usr_bob", username="bob", role="admin", tenant_id=None, session_id="ses_bob",
                    auth_method="local_password", reauth_at=datetime.now(timezone.utc))

    async def scenario():
        async with world.session_factory() as session:
            return await crs.approve(session, get_settings(), change_id, bob)

    return asyncio.run(scenario())


def _utc(value: str | datetime) -> datetime:
    value = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _near(value: str | datetime, expected: datetime) -> bool:
    return abs(_utc(value) - expected) < timedelta(minutes=2)


def _leaves(node: Any, path: str = "") -> dict[str, Any]:
    if isinstance(node, dict):
        return {key: leaf for name, item in node.items() for key, leaf in _leaves(item, f"{path}.{name}").items()}
    return {path.lstrip("."): node}


# --- 202: a request, not a key ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("dual_control", ["", "retention.apply"])
@pytest.mark.parametrize("role", PLATFORM)
@pytest.mark.parametrize("caller", PLATFORM)
def test_a_platform_role_is_always_a_request(world: World, caller, role, dual_control):  # noqa: F811
    world.configure(DUAL_CONTROL_ACTIONS=dual_control)
    for target in (world.a, world.b):
        before = world.snapshot()
        response = _ask(world, caller, target, role=role)
        body, changes = _expect(response, 202), world.diff(before)
        assert response.headers["cache-control"] == "no-store"
        assert _kinds(changes) == A_REQUEST_AND_ITS_EVENT
        assert (set(body), body["status"], body["created"]) == (
            {"status", "created", "change_request", "api_key"}, "pending_second_approval", True)

        key, request, issuer = body["api_key"], body["change_request"], world.a.key_ids[caller]
        assert (set(key), key["active"], key["name"], key["role"], key["tenant_id"]) == (
            KEY_FIELDS, False, "deploy", role, target.tenant_id)
        assert key["plaintext_key"].startswith("rg_") and key["key_prefix"] == key["plaintext_key"][:8]
        assert _near(key["expires_at"], datetime.now(timezone.utc) + 30 * DAY)

        assert request["change_id"].startswith("chg_") and list(changes["change_requests"].added) == [request["change_id"]]
        assert (request["action"], request["status"], request["tenant_id"], request["requested_by"], request["target_ref"]) == (
            "api_key.issue_platform", "pending", None, f"key:{issuer}", f"api_key:{key['key_id']}")
        assert set(request["payload"]) == PAYLOAD_FIELDS and request["payload"]["issued_by"] == issuer
        assert {name: request["payload"][name] for name in ("key_id", "key_prefix", "name", "role", "tenant_id")} == {
            name: key[name] for name in ("key_id", "key_prefix", "name", "role", "tenant_id")}
        assert _utc(request["payload"]["expires_at"]) == _utc(key["expires_at"])

        stored = world.row(ChangeRequest, change_id=request["change_id"])
        assert (stored.payload["key_hash"] == hash_api_key(key["plaintext_key"]), stored.payload["issued_by"]) == (True, issuer)
        waiting = world.client.get("/v1/runs", headers={"X-API-Key": key["plaintext_key"]})
        _expect(waiting, 401, "invalid_api_key")
        assert world.rows(TenantApiKey, key_id=key["key_id"]) == []


def test_the_answer_shows_the_request_as_the_change_request_api_does(world: World):  # noqa: F811
    """The same fields and texts; a field added to ``to_dict`` must be added to the response model too."""
    request = _expect(_ask(world), 202)["change_request"]
    path = f"/v1/change-requests/{request['change_id']}"
    assert _expect(world.call("admin", "GET", path), 200) == request
    assert _expect(world.call("admin", "POST", f"{path}/cancel", json={}), 200)["status"] == "cancelled"  # it is the requester
    assert world.rows(TenantApiKey, key_id=request["payload"]["key_id"]) == []


def test_the_key_works_after_the_approval(world: World):  # noqa: F811
    answer = _expect(_ask(world, expires_in_days=7), 202)
    key, headers = answer["api_key"], {"X-API-Key": answer["api_key"]["plaintext_key"]}
    assert _near(key["expires_at"], datetime.now(timezone.utc) + 7 * DAY)
    assert _approve(world, answer["change_request"]["change_id"]).status == "executed"
    stored = world.row(TenantApiKey, key_id=key["key_id"])
    assert (stored.tenant_id, stored.name, stored.role, stored.status, stored.key_prefix, stored.issued_by_key_id) == (
        world.b.tenant_id, "deploy", "admin", "active", key["key_prefix"], world.a.key_ids["admin"])
    assert _utc(stored.expires_at) == _utc(key["expires_at"])
    assert world.client.get("/v1/runs", headers=headers).status_code == 200
    event = world.row(GovernanceEvent, event_type="api_key.created")
    assert (event.user_id, event.details["requested_by"]) == ("user:bob", f"key:{world.a.key_ids['admin']}")


def test_the_plaintext_is_in_one_field_and_the_hash_nowhere(world: World, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG, logger="app")
    before = world.snapshot()
    body = _expect(_ask(world, name="unique-name"), 202)
    change_id, plaintext = body["change_request"]["change_id"], body["api_key"]["plaintext_key"]
    key_hash = hash_api_key(plaintext)
    assert [path for path, leaf in _leaves(body).items() if plaintext in str(leaf)] == ["api_key.plaintext_key"]
    assert [path for path, leaf in _leaves(body).items() if key_hash in str(leaf) or path.endswith("key_hash")] == []
    later = [world.call("admin", "GET", path) for path in (
        "/v1/change-requests", f"/v1/change-requests/{change_id}", f"/v1/governance/events?tenant_id={world.a.tenant_id}")]
    later.append(world.call("admin", "GET", _path(world.b)))
    later.append(world.call("admin", "POST", f"/v1/change-requests/{change_id}/cancel", json={}))
    assert [response.status_code for response in later] == [200] * len(later)
    texts = [response.text for response in later] + [caplog.text]
    assert [plaintext in text or key_hash in text for text in texts] == [False] * len(texts)
    rows = [row for change in world.diff(before).values() for row in change.touched]
    assert (any(plaintext in str(row) for row in rows), any(key_hash in str(row) for row in rows)) == (False, True)


def test_a_field_added_by_mistake_does_not_appear(world: World, monkeypatch):  # noqa: F811
    """``JSONResponse`` skips the filter of ``response_model``, so the body may only come from the model."""
    to_dict, pending_response = crs.to_dict, crs.pending_response

    def leaking(cr):
        view = to_dict(cr)
        return {**view, "leak_request": "x", "payload": {**view["payload"], "key_hash": cr.payload["key_hash"], "leak_payload": "x"}}

    monkeypatch.setattr(crs, "to_dict", leaking)
    monkeypatch.setattr(crs, "pending_response", lambda outcome: {**pending_response(outcome), "leak_top": "x"})
    response = _ask(world)
    body = _expect(response, 202)
    assert ("leak_" in response.text, "key_hash" in response.text) == (False, False)
    assert (set(body), set(body["api_key"]), set(body["change_request"]["payload"])) == (
        {"status", "created", "change_request", "api_key"}, KEY_FIELDS, PAYLOAD_FIELDS)


def test_a_broken_answer_does_not_log_the_key():
    """A validation error of the model ends in the server log, and pydantic quotes the input unless told not to."""
    secret = "rg_" + "never-in-a-log"
    with pytest.raises(ValidationError) as broken:
        schemas.ApiKeyPendingResponse.model_validate({"api_key": {"plaintext_key": secret}, "status": secret})
    assert secret not in str(broken.value)
    key = schemas.ApiKeyPendingKey(key_id="k", key_prefix="p", name="n", role="admin", tenant_id="t",
                                   expires_at=datetime.now(timezone.utc), plaintext_key=secret, active=False)
    assert secret not in repr(key) and key.model_dump()["plaintext_key"] == secret


# --- 200: the other roles ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", OTHER_ROLES)
def test_another_role_keeps_the_flat_answer(world: World, role):  # noqa: F811
    for days in (None, 365):
        before = world.snapshot()
        response = _ask(world, role=role, **({} if days is None else {"expires_in_days": days}))
        body = _expect(response, 200)
        assert (response.headers["cache-control"], set(body), body["status"]) == ("no-store", FLAT_FIELDS, "active")
        assert _kinds(world.diff(before)) == {"tenant_api_keys": "+", "governance_events": "+", "audit_chain_entries": "+"}
        stored = world.row(TenantApiKey, key_id=body["key_id"])
        if days is None:
            assert (body["expires_at"], stored.expires_at) == (None, None)
        else:
            assert _utc(stored.expires_at) == _utc(body["expires_at"])
            assert _near(stored.expires_at, datetime.now(timezone.utc) + days * DAY)
        assert world.client.get("/v1/runs", headers={"X-API-Key": body["plaintext_key"]}).status_code != 401


# --- expires_in_days --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("role", "days", "code"), [
    ("admin", 0, "invalid_expires_in_days"),
    ("super_admin", -1, "invalid_expires_in_days"),
    ("admin", 91, "expires_too_far"),
    ("super_admin", 10**30, "expires_too_far"),
    ("viewer", 0, "invalid_expires_in_days"),
    ("viewer", 366, "expires_too_far"),
    # not a whole number in JSON: refused with the request, never converted
    *((role, value, "validation_error") for role in ("admin", "viewer") for value in ("30", 1.5, 7.0, True, [7])),
])
def test_a_lifetime_that_is_not_allowed(world: World, role, days, code):  # noqa: F811
    _refused(world, 422, code, role=role, expires_in_days=days)


def test_the_longest_lifetime_and_an_explicit_null(world: World):  # noqa: F811
    now = datetime.now(timezone.utc)
    assert _near(_expect(_ask(world, expires_in_days=90), 202)["api_key"]["expires_at"], now + 90 * DAY)
    assert _near(_expect(_ask(world, expires_in_days=None), 202)["api_key"]["expires_at"], now + 30 * DAY)


def test_a_platform_key_never_outlives_the_key_that_asks(world: World):  # noqa: F811
    issuer_expires_at = datetime.now(timezone.utc) + 10 * DAY
    _write(world, TenantApiKey, TenantApiKey.key_id, world.a.key_ids["admin"], expires_at=issuer_expires_at)
    _refused(world, 422, "expires_too_far", expires_in_days=11)
    assert _utc(_expect(_ask(world), 202)["api_key"]["expires_at"]) == issuer_expires_at
    assert _near(_expect(_ask(world, role="viewer", expires_in_days=11), 200)["expires_at"], datetime.now(timezone.utc) + 11 * DAY)


# --- refusals ---------------------------------------------------------------------------------------------------------


def test_the_sixth_open_request_of_one_key(world: World):  # noqa: F811
    requests = [_expect(_ask(world), 202)["change_request"]["change_id"] for _ in range(5)]
    assert len(set(requests)) == 5
    _refused(world, 409, "too_many_pending_key_requests")
    _expect(_ask(world, role="viewer"), 200)  # only platform roles are counted
    _expect(_ask(world, "super_admin"), 202)  # another key
    _expect(world.call("admin", "POST", f"/v1/change-requests/{requests[0]}/cancel", json={}), 200)
    _expect(_ask(world), 202)


@pytest.mark.parametrize("role", PLATFORM)
def test_the_role_and_the_tenant_are_checked_first(world: World, role):  # noqa: F811
    """Also with a lifetime that is refused: who may not ask learns nothing about it."""
    for days in (None, 0, 5000):
        for target in (world.a, world.b):
            for caller in NO_KEY_ADMIN:
                _refused(world, 403, "insufficient_role", caller, target, role=role, expires_in_days=days)
        _refused(world, 403, "platform_role_requires_platform_key", "tenant_admin", world.a, role=role, expires_in_days=days)
        _refused(world, 403, "cross_tenant_denied", "tenant_admin", world.b, role=role, expires_in_days=days)
    _refused(world, 401, "auth_required", None, role=role)


def test_the_tenant_must_exist_and_be_active(world: World):  # noqa: F811
    missing = Tenant("missing", "missing-v166", {}, {})
    assert _refused(world, 404, "http_error", "admin", missing) == {"error": {"code": "http_error", "message": "Tenant not found."}}
    _write(world, TenantRow, TenantRow.tenant_id, world.b.tenant_id, status="disabled")
    _refused(world, 409, "tenant_inactive")


@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_a_name_must_fit_its_column(world: World, role):  # noqa: F811
    limit = TenantApiKey.__table__.c.name.type.length
    for name in ("", "n" * (limit + 1)):
        _refused(world, 422, "validation_error", name=name, role=role)
    _expect(_ask(world, name="n" * limit, role=role), 202 if role == "admin" else 200)


def test_every_entry_point_has_the_length_of_the_column():
    limit = TenantApiKey.__table__.c.name.type.length
    assert (schemas.API_KEY_NAME_MAX_LENGTH, api_keys_cli.MAX_NAME_LENGTH) == (limit, limit)


# --- callers without a database key (dev / test only) -----------------------------------------------------------------


def test_an_environment_key_asks_too(world: World):  # noqa: F811
    env_key = "rg_" + "env-key-v166"
    world.configure(APP_ENV="test", API_KEYS=f"{env_key}:{world.a.tenant_id}:admin")
    response = world.client.post(_path(world.b), headers={"X-API-Key": env_key}, json={"name": "deploy", "role": "admin"})
    request = _expect(response, 202)["change_request"]
    assert (request["requested_by"], request["payload"]["issued_by"]) == ("key:legacy", "env")
    assert world.rows(TenantApiKey, key_id=request["payload"]["key_id"]) == []


def test_authentication_off_is_no_exception(world: World):  # noqa: F811
    world.configure(APP_ENV="test", AUTH_ENABLED="false")
    request = _expect(_ask(world, None), 202)["change_request"]
    assert (request["requested_by"], request["payload"]["issued_by"]) == ("dashboard", "auth_disabled")
    assert world.rows(TenantApiKey, key_id=request["payload"]["key_id"]) == []


# --- the published contract -------------------------------------------------------------------------------------------


def test_openapi_publishes_both_answers():
    spec = app.openapi()
    published = spec["components"]["schemas"]
    operation = spec["paths"]["/v1/tenants/{tenant_id}/api-keys"]["post"]

    def answer(status: str) -> str:
        return operation["responses"][status]["content"]["application/json"]["schema"]["$ref"].rsplit("/", 1)[-1]

    assert (answer("200"), answer("202")) == ("ApiKeyCreateResponse", "ApiKeyPendingResponse")
    assert set(published["ApiKeyCreateResponse"]["properties"]) == FLAT_FIELDS
    pending = published["ApiKeyPendingResponse"]
    assert set(pending["properties"]) == set(pending["required"]) == {"status", "created", "change_request", "api_key"}
    parts = {name: published[pending["properties"][name]["$ref"].rsplit("/", 1)[-1]] for name in ("change_request", "api_key")}
    assert set(parts["api_key"]["properties"]) == KEY_FIELDS
    payload = published[parts["change_request"]["properties"]["payload"]["$ref"].rsplit("/", 1)[-1]]
    assert set(payload["properties"]) == PAYLOAD_FIELDS == set(crs.PLATFORM_KEY_PUBLIC_FIELDS)
    assert "key_hash" not in json.dumps([pending, parts, payload])

    request = published["ApiKeyCreateRequest"]
    assert (set(request["properties"]), request["required"]) == ({"name", "role", "expires_in_days"}, ["name", "role"])
    assert [item["type"] for item in request["properties"]["expires_in_days"]["anyOf"]] == ["integer", "null"]
