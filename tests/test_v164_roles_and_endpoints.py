"""v1.6.4 P2: one list of API key roles (D10), a role declaration on every /v1 endpoint (D11), and the Dashboard's
disabled-auth context kept to its existing places (D12)."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.core.config import get_settings
from app.jobs import api_keys as api_keys_cli
from app.main import app
from app.models.tenant import TenantApiKey
from app.services import auth
from tests.auth_helpers import seed_db_api_key
from tests.openapi_contract import iter_routes

ROOT = Path(__file__).resolve().parents[1]

# --- D10 ------------------------------------------------------------------------------------------------------------


def test_one_role_list_for_the_api_the_cli_and_the_dashboard():
    assert set(auth.API_KEY_ROLES) == {
        "viewer", "operator", "admin", "super_admin", "finops_admin", "tenant_admin", "reviewer", "auditor", "end_user"}
    assert api_keys_cli.API_KEY_ROLES is auth.API_KEY_ROLES
    assert auth.DASHBOARD_API_KEY_ROLES == tuple(role for role in auth.API_KEY_ROLES if role != "super_admin")


def test_no_second_role_list_under_app():
    """A literal naming most API key roles anywhere but app/services/auth.py is a second copy (v1.6.3 had three)."""
    roles = set(auth.API_KEY_ROLES)
    copies = []
    for path in (ROOT / "app").rglob("*.py"):
        if path == ROOT / "app" / "services" / "auth.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
                named = {e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)} & roles
                if len(named) >= 7:
                    copies.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not copies, f"use app.services.auth.API_KEY_ROLES instead of: {copies}"
    template = (ROOT / "app" / "ui" / "templates" / "governance.html").read_text(encoding="utf-8")
    assert "{% for role in api_key_roles %}" in template and "approver" not in template


def test_api_refuses_an_unknown_role(client):
    assert client.post("/v1/tenants", json={"tenant_id": "t-api-roles", "display_name": "Roles"}).status_code in (200, 201)
    refused = client.post("/v1/tenants/t-api-roles/api-keys", json={"name": "x", "role": "approver"})
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "invalid_role"
    created = client.post("/v1/tenants/t-api-roles/api-keys", json={"name": "ta", "role": "tenant_admin"})
    assert created.status_code == 200 and created.json()["role"] == "tenant_admin"


def _keys(session_factory) -> list[TenantApiKey]:
    import asyncio

    async def run():
        async with session_factory() as session:
            return list((await session.scalars(select(TenantApiKey))).all())

    return asyncio.run(run())


def test_dashboard_role_select_offers_every_dashboard_role_and_no_approver(client):
    page = client.get("/dashboard/governance").text
    select_html = page.split('data-testid="api-key-role"', 1)[1].split("</select>", 1)[0]
    offered = [part.split('"', 1)[0] for part in select_html.split('<option value="')[1:]]
    assert offered == list(auth.DASHBOARD_API_KEY_ROLES)
    assert "approver" not in offered and "super_admin" not in offered and "tenant_admin" in offered
    assert '<option value="operator" selected>' in select_html


@pytest.mark.parametrize("path", ["/dashboard/governance/api-keys", "/dashboard/governance/tenants/t-roles/api-keys"])
@pytest.mark.parametrize("role", ["approver", "super_admin", "Admin"])
def test_dashboard_refuses_an_unknown_role_and_creates_no_key(client, session_factory, path, role):
    form = {"tenant_id": "t-roles", "name": "bad-role", "role": role}
    response = client.post(path, data=form, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard/governance?tenant_id=t-roles&error=invalid_role"
    assert _keys(session_factory) == []
    page = client.get(response.headers["location"]).text
    assert 'data-testid="api-key-role-error"' in page


def test_dashboard_issues_tenant_admin_keys(client, session_factory):
    response = client.post("/dashboard/governance/api-keys", data={"tenant_id": "t-roles", "name": "ta", "role": "tenant_admin"})
    assert response.status_code == 200 and "One-Time API Key Issued" in response.text
    assert [key.role for key in _keys(session_factory)] == ["tenant_admin"]


def test_governance_page_echoes_only_known_errors(client):
    page = client.get("/dashboard/governance?error=<b>x</b>").text
    assert 'data-testid="api-key-role-error"' not in page and "<b>x</b>" not in page


# --- D11 ------------------------------------------------------------------------------------------------------------

# Endpoints that declare no role on purpose: (method, path) -> reason. Keep it exact: a stale entry fails too.
ROLE_EXEMPT: dict[tuple[str, str], str] = {
    ("GET", "/v1/healthz"): "liveness probe, no data",
    ("GET", "/v1/readyz"): "readiness probe, no data",
    ("GET", "/v1/runs"): "any valid key reads its own tenant's runs (end_user keys check the runs they submitted)",
    ("GET", "/v1/runs/{run_id}"): "same as GET /v1/runs; the tenant check is in the handler",
    ("POST", "/v1/legal-holds"): "the retention service checks the role (enforcement at the service layer, G4)",
    ("POST", "/v1/legal-holds/{hold_id}/release"): "the retention service checks the role (G4)",
}


def _declares_role(endpoint) -> bool:
    source = inspect.getsource(endpoint)
    if "require_role(" in source:
        return True
    module = inspect.getmodule(endpoint)
    for node in ast.walk(ast.parse(inspect.cleandoc(source) if source.startswith(" ") else source)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            helper = getattr(module, node.func.id, None)
            helper_source = inspect.getsource(helper) if callable(helper) else ""
            if node.func.id.startswith("_require") and ("require_role(" in helper_source or "\"insufficient_role\"" in helper_source):
                return True
    return False


def _api_routes():
    for route in iter_routes(app.routes):
        if isinstance(route, APIRoute) and route.path.startswith("/v1"):
            for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
                yield method, route.path, route.endpoint


def test_every_v1_endpoint_declares_a_role_or_is_listed_as_exempt():
    routes = list(_api_routes())
    assert len(routes) > 150
    undeclared = {(method, path) for method, path, endpoint in routes if not _declares_role(endpoint)}
    assert undeclared - set(ROLE_EXEMPT) == set(), "new endpoint without require_role(): add one or an exemption with a reason"
    assert set(ROLE_EXEMPT) - undeclared == set(), "stale exemption: the endpoint declares a role now (or is gone)"


@pytest.fixture
def keyed_client(client, session_factory, monkeypatch):
    for role in ("end_user", "viewer", "operator", "reviewer"):
        seed_db_api_key(session_factory, f"rh-v164-{role}", tenant_id="t-d11", role=role)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    yield client
    get_settings.cache_clear()


@pytest.mark.parametrize("path", ["/v1/governance/summary", "/v1/incidents", "/v1/evaluations"])
def test_end_user_keys_cannot_read_governance_incidents_or_evaluations(keyed_client, path):
    refused = keyed_client.get(path, headers={"X-API-Key": "rh-v164-end_user"})
    assert refused.status_code == 403 and refused.json()["error"]["code"] == "insufficient_role"
    for role in ("viewer", "operator", "reviewer"):
        assert keyed_client.get(path, headers={"X-API-Key": f"rh-v164-{role}"}).status_code == 200, role


def test_end_user_keys_still_read_their_runs(keyed_client):
    assert keyed_client.get("/v1/runs", headers={"X-API-Key": "rh-v164-end_user"}).status_code == 200


# --- D12 ------------------------------------------------------------------------------------------------------------

DISABLED_AUTH_ALLOWED = {
    "app/services/auth.py": "AUTH_ENABLED=false",
    "app/ui/routers/benchmark.py": "existing Dashboard honeypot calls; moves to the service layer when the benchmark domain changes",
}


def test_disabled_auth_context_is_only_built_where_it_already_was():
    found = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "app").rglob("*.py")
        if "AuthContext(enabled=False" in path.read_text(encoding="utf-8")
    }
    assert found == set(DISABLED_AUTH_ALLOWED), f"enforce roles in the service layer instead: {found - set(DISABLED_AUTH_ALLOWED)}"
