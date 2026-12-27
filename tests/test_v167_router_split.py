"""v1.6.7 D38: the submit, run, worker, approval and playground endpoints moved out of the two frozen route modules.

The move is pure: the same (method, path) pairs with the same permissions, tags and tenant checks. The routers they left
carried the login and CSRF dependencies for all of their routes, so each new router has to declare them itself. The
response shapes are covered by the OpenAPI baseline of ``test_v160_modularization``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from app.main import app
from app.models.agent_run import AgentRun
from app.services.access import permissions
from app.services.auth import API_KEY_ROLES, get_auth_context
from app.ui import security
from app.ui.routes import dashboard_auth
from tests.openapi_contract import iter_routes
from tests.v166_fixtures import World, world  # noqa: F401 - pytest fixture

ROOT = Path(__file__).resolve().parents[1]
FROZEN = {"api": "app/api/routes.py", "ui": "app/ui/routes.py"}
LINES_AFTER_THE_MOVE = {"app/api/routes.py": 413, "app/ui/routes.py": 346}  # 943 and 1026 before
SUBMIT_ROLES = {"operator", "admin", "super_admin"}
DENIAL_TABLES = {"governance_events", "audit_chain_entries"}  # a refusal records access.denied and its chain entry


@dataclass(frozen=True)
class Endpoint:
    """One moved endpoint. ``permission`` and ``view`` are declared by Dashboard routes only; ``entity`` is the row that
    ``{run_id}`` stands for and ``other_tenant`` the refusal a tenant-bound user gets for tenant B."""

    method: str
    path: str
    layer: str
    module: str
    handler: str
    permission: str = ""
    view: str | None = None
    entity: str = ""
    form: dict[str, str] = field(default_factory=dict)
    other_tenant: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return self.method, self.path

    @property
    def id(self) -> str:
        return f"{self.method} {self.path}"


PLATFORM, SCOPE = security.REASON_PLATFORM_VIEW, security.REASON_TENANT_SCOPE
PLAYGROUND_FORM = {"prompt": "Analyze the provided dataset.", "goal": "Summarize", "allowed_tools": "read_data"}

ENDPOINTS = (
    Endpoint("POST", "/v1/agent/submit", "api", "submit", "submit_agent_request"),
    Endpoint("POST", "/v1/agent/submit-with-details", "api", "submit", "submit_agent_request_with_details"),
    Endpoint("GET", "/dashboard/runs", "ui", "runs", "dashboard_runs", "dashboard.view", "runs"),
    Endpoint("GET", "/dashboard/runs/{run_id}", "ui", "runs", "dashboard_run_detail", "dashboard.view", "run_detail",
             entity="run", other_tenant=SCOPE),
    Endpoint("POST", "/dashboard/runs/{run_id}/resume", "ui", "runs", "dashboard_run_resume", "runs.resume",
             entity="run", form={"resume_reason": "r"}, other_tenant=SCOPE),
    Endpoint("GET", "/dashboard/worker", "ui", "worker", "dashboard_worker", "dashboard.view", "worker",
             other_tenant=PLATFORM),
    Endpoint("POST", "/dashboard/worker/dlq/{run_id}/requeue", "ui", "worker", "dashboard_worker_dlq_requeue",
             "worker.manage", "worker", entity="dlq_attempt", other_tenant=PLATFORM),
    Endpoint("POST", "/dashboard/worker/dlq/{run_id}/resolve", "ui", "worker", "dashboard_worker_dlq_resolve",
             "worker.manage", "worker", entity="dlq_attempt", form={"reason": "r"}, other_tenant=PLATFORM),
    Endpoint("GET", "/dashboard/approvals", "ui", "approvals", "dashboard_approvals", "dashboard.view", "approvals"),
    Endpoint("POST", "/dashboard/approvals/expire-stale", "ui", "approvals", "dashboard_expire_stale_approvals",
             "approvals.expire", permissions.PLATFORM_VIEW, other_tenant=PLATFORM),
    Endpoint("POST", "/dashboard/approvals/{run_id}/decision", "ui", "approvals", "dashboard_approval_decision",
             "approvals.decide", entity="awaiting_run", form={"decision": "deny"}, other_tenant=SCOPE),
    Endpoint("GET", "/dashboard/playground", "ui", "playground", "playground", "dashboard.view", "playground"),
    Endpoint("POST", "/dashboard/playground", "ui", "playground", "submit_playground", "runs.submit", "playground",
             form=PLAYGROUND_FORM),
)
API = [endpoint for endpoint in ENDPOINTS if endpoint.layer == "api"]
DASHBOARD = [endpoint for endpoint in ENDPOINTS if endpoint.layer == "ui"]
DASHBOARD_POSTS = [endpoint for endpoint in DASHBOARD if endpoint.method == "POST"]
MOVED_HELPERS = {
    "api": {"_request_with_tenant", "_quota_response", "_tenant_quota_limits", "_tool_quota_limits",
            "_resume_cursor_for_status", "_attach_execution_plan"},
    "ui": {"_attach_execution_plan"},
}


def each(endpoints: list[Endpoint] | tuple[Endpoint, ...]):
    return pytest.mark.parametrize("endpoint", endpoints, ids=lambda endpoint: endpoint.id)


def _routes(key: tuple[str, str]) -> list[Any]:
    method, path = key
    return [route for route in iter_routes(app.routes)
            if getattr(route, "path", "") == path and method in (getattr(route, "methods", None) or ())]


def _route(endpoint: Endpoint) -> Any:
    found = _routes(endpoint.key)
    assert len(found) == 1, f"{endpoint.id}: registered {len(found)} times"
    return found[0]


def _dependencies(endpoint: Endpoint) -> list[Any]:
    """The callables FastAPI runs before the handler, router dependencies first."""
    return [dependency.call for dependency in _route(endpoint).dependant.dependencies]


def _body(tenant_id: str) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id, "user_id": "u1", "task_type": "analysis", "prompt": "Analyze the provided dataset carefully.",
        "goal": "Summarize the anomaly causes", "allowed_tools": ["read_data"], "constraints": {"max_tool_calls": 4},
    }


def _send(world: World, endpoint: Endpoint, tenant, **form: str):  # noqa: F811
    """The Dashboard request on a row of ``tenant``, without following redirects."""
    path = endpoint.path
    if endpoint.entity:
        path = path.format(run_id=world.create(endpoint.entity, tenant).run_id)
    before = _state(world)
    data = {**endpoint.form, **form} if endpoint.method == "POST" else None
    return world.client.request(endpoint.method, path, data=data, follow_redirects=False), before


def _state(world: World) -> tuple[Any, ...]:  # noqa: F811
    """Every row (read in a new session), stored run state and the number of published events."""
    return world.snapshot(), dict(world.client.state_store.run_states), len(world.client.event_publisher.events)


def _changed_tables(world: World, before: tuple[Any, ...]) -> set[str]:  # noqa: F811
    """The tables a refused request changed; run states and published events must be as they were."""
    _, states, events = _state(world)
    assert (states, events) == before[1:]
    return set(world.diff(before[0]))


# --- T11: the same endpoints ----------------------------------------------------------------------------------------


def test_thirteen_endpoints_moved():
    assert len(ENDPOINTS) == len({endpoint.key for endpoint in ENDPOINTS}) == 13


@each(ENDPOINTS)
def test_the_domain_router_serves_the_endpoint(endpoint):
    handler = _route(endpoint).endpoint
    expected = f"app.{endpoint.layer}.routers.{endpoint.module}"
    assert (handler.__module__, handler.__name__) == (expected, endpoint.handler)


@each(ENDPOINTS)
def test_the_tag_is_unchanged(endpoint):
    operation = app.openapi()["paths"][endpoint.path][endpoint.method.lower()]
    assert operation["tags"] == [{"api": "agent", "ui": "dashboard"}[endpoint.layer]]


@each(DASHBOARD)
def test_the_dashboard_permission_is_unchanged(endpoint):
    declared = [(getattr(call, security.PERMISSION_ATTR), call.dashboard_view)
                for call in _dependencies(endpoint) if hasattr(call, security.PERMISSION_ATTR)]
    assert declared == [(endpoint.permission, endpoint.view)]


@each(API)
def test_the_api_roles_are_unchanged(world: World, endpoint):  # noqa: F811
    answers = {}
    for role in API_KEY_ROLES:
        response = world.call(role, "POST", endpoint.path, json=_body(world.a.tenant_id))
        answers[role] = (response.status_code, response.json().get("error", {}).get("code"))
    assert answers == {role: (200, None) if role in SUBMIT_ROLES else (403, "insufficient_role") for role in API_KEY_ROLES}
    assert len(world.rows(AgentRun, tenant_id=world.a.tenant_id)) == len(SUBMIT_ROLES)


@each(API)
def test_a_submission_for_another_tenant_is_refused(world: World, endpoint):  # noqa: F811
    before = _state(world)
    response = world.call("operator", "POST", endpoint.path, json=_body(world.b.tenant_id))
    assert (response.status_code, response.json()["error"]["code"]) == (403, "tenant_mismatch")
    assert _changed_tables(world, before) == set()


def _assert_denied(response, endpoint: Endpoint, reason: str) -> None:
    assert response.status_code == 403, response.text[:300]
    if endpoint.method == "GET":
        assert f'data-testid="forbidden-permission">{endpoint.permission}<' in response.text
        assert f'data-testid="forbidden-reason">{reason}<' in response.text
    else:
        error = response.json()["error"]
        assert (error["code"], error["permission"]) == (security.ERROR_CODES[reason], endpoint.permission)


@each([endpoint for endpoint in DASHBOARD if endpoint.other_tenant])
def test_a_tenant_bound_user_is_refused_the_rows_of_another_tenant(world: World, signed_in, endpoint):  # noqa: F811
    signed_in(role="operator", tenant_id=world.a.tenant_id)
    response, before = _send(world, endpoint, world.b)
    _assert_denied(response, endpoint, endpoint.other_tenant)
    assert _changed_tables(world, before) == DENIAL_TABLES


@pytest.mark.parametrize(("path", "entity"), [("/dashboard/runs", "run"), ("/dashboard/approvals", "awaiting_run")])
def test_a_tenant_bound_user_lists_only_rows_of_the_own_tenant(world: World, signed_in, path, entity):  # noqa: F811
    pair = world.both(entity)
    signed_in(role="operator", tenant_id=world.a.tenant_id)
    page = world.client.get(path)
    assert page.status_code == 200
    assert {run_id for run_id in pair.ids if run_id in page.text} == {pair.a.run_id}
    signed_in(role="admin")
    page = world.client.get(path)
    assert {run_id for run_id in pair.ids if run_id in page.text} == pair.ids


def test_a_tenant_bound_user_cannot_name_another_tenant(world: World, signed_in):  # noqa: F811
    by_key = {endpoint.key: endpoint for endpoint in DASHBOARD}
    signed_in(role="operator", tenant_id=world.a.tenant_id)
    _assert_denied(world.client.get("/dashboard/runs", params={"tenant_id": world.b.tenant_id}),
                   by_key["GET", "/dashboard/runs"], SCOPE)
    submit = by_key["POST", "/dashboard/playground"]
    response, _ = _send(world, submit, world.a, tenant_id=world.b.tenant_id)
    _assert_denied(response, submit, SCOPE)
    assert world.rows(AgentRun) == []
    # Without a tenant the run belongs to the user's own tenant.
    response, _ = _send(world, submit, world.a)
    assert response.status_code == 200
    assert [run.tenant_id for run in world.rows(AgentRun)] == [world.a.tenant_id]


# --- T58: login and CSRF --------------------------------------------------------------------------------------------


@each(DASHBOARD)
def test_the_login_and_csrf_dependencies_run_first(endpoint):
    assert _dependencies(endpoint)[:2] == [dashboard_auth, security.csrf_protect]


@each(DASHBOARD)
def test_a_request_without_a_session_is_refused(world: World, signed_in, endpoint):  # noqa: F811
    response, before = _send(world, endpoint, world.a)  # signed_in turned session mode on; nobody signed in
    if endpoint.method == "GET":
        path = response.request.url.path
        assert response.status_code == 303
        assert response.headers["location"] == f"/dashboard/login?next={quote(path, safe='')}"
    else:
        assert (response.status_code, response.json()["error"]["code"]) == (401, "dashboard_sign_in_required")
    assert _changed_tables(world, before) == set()


@each(DASHBOARD_POSTS)
def test_a_post_without_a_csrf_token_is_refused(world: World, signed_in, endpoint):  # noqa: F811
    who = signed_in(role="admin")
    signed_in.auto_csrf["on"] = False
    response, before = _send(world, endpoint, world.a)
    assert response.status_code == 403, response.text[:300]
    assert response.json()["error"]["code"] == "csrf_token_invalid"
    assert _changed_tables(world, before) == DENIAL_TABLES
    # The same request with the token gets past every guard, so the refusal was about the token.
    response, _ = _send(world, endpoint, world.a, _csrf=who.csrf)
    assert response.status_code not in {401, 403}, response.text[:300]


@each(API)
def test_a_submission_without_a_key_is_refused(world: World, endpoint):  # noqa: F811
    assert get_auth_context in _dependencies(endpoint)
    before = _state(world)
    response = world.call(None, "POST", endpoint.path, json=_body(world.a.tenant_id))
    assert (response.status_code, response.json()["error"]["code"]) == (401, "auth_required")
    assert _changed_tables(world, before) == set()


# --- the frozen modules only shrink ---------------------------------------------------------------------------------


@pytest.mark.parametrize("layer", FROZEN)
def test_the_frozen_module_lost_the_endpoints_and_does_not_grow(layer):
    source = (ROOT / FROZEN[layer]).read_text(encoding="utf-8")
    defined = {node.name for node in ast.parse(source).body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    moved = {endpoint.handler for endpoint in ENDPOINTS if endpoint.layer == layer} | MOVED_HELPERS[layer]
    assert defined & moved == set()
    assert len(source.splitlines()) <= LINES_AFTER_THE_MOVE[FROZEN[layer]]
