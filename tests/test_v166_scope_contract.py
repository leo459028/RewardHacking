"""v1.6.6 D4: the contract of ``tests/scope_table_v166.py``.

The table has to list exactly the registered ``/v1`` routes, and its ``roles_current`` has to equal what the code does.
The accepted roles are measured, not parsed: every handler is called once per API key role with stand-ins for its other
arguments that stop it at first use, and once more with the optional arguments at their defaults, so no helper or module
name matters (handlers may move between routers). A sample of real requests checks the measurement itself. The rules are
judged on the target columns. ``OPEN_GAPS_BY_PHASE`` names every endpoint this release still has to change; a row leaves
it only with a test as evidence. Actor gaps list the endpoints this release projects, not every response with an actor
field.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import hashlib
import importlib
import inspect
import re
import textwrap
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, get_args

import pytest
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.routing import APIRoute
from pydantic.fields import FieldInfo
from sqlalchemy import select

from app.core.config import get_settings
from app.main import app
from app.models.base import Base
from app.models.benchmark import BenchmarkSample
from app.models.evaluation_review import EvaluationReview
from app.services import auth
from app.services.auth import AuthContext, get_auth_context, require_role
from app.services.retention import RetentionError
from tests import scope_table_v166 as table
from tests.auth_helpers import seed_db_api_key
from tests.openapi_contract import iter_routes
from tests.scope_table_v166 import ANONYMOUS, READ_ONLY_POST, ROWS, TABLE, Closed, Gap, ReadOnlyPost, Row

ROOT = Path(__file__).resolve().parents[1]
OWN = "t-scope-own"
OTHER = "t-scope-other"
ALL_ROLES = frozenset(auth.API_KEY_ROLES)
PLATFORM = frozenset(auth.PLATFORM_ROLES)
DELEGABLE = frozenset(auth.TENANT_DELEGABLE_ROLES)
DOMAIN = frozenset(auth.PLATFORM_DOMAIN_ROLES)

Key = tuple[str, str]


def _keys(*endpoints: str) -> frozenset[Key]:
    return frozenset((method, path) for method, path in (endpoint.split(" ") for endpoint in endpoints))


# The 162 endpoints of the first classification, as the digest of their sorted "METHOD path" lines. An endpoint added later
# goes into ``ADDED_ENDPOINTS`` and names its test in the table.
INITIAL_COUNT = 162
INITIAL_DIGEST = "92619920b9f1d2f7e71971ef959477d49de829df360f95ad213bb701013de919"
ADDED_ENDPOINTS: frozenset[Key] = _keys("GET /v1/benchmark/judge-progress")
READ_ONLY_ENDPOINTS = _keys(
    "POST /v1/control-plane/tools/{tool_name}/validate-arguments",
    "POST /v1/admin/finops/pricing/import/dry-run",
    "POST /v1/evaluations/preview",
    "POST /v1/audit-chain/verify",
)

# --- the open gaps ----------------------------------------------------------------------------------------------------

# Plan section 1.2, Gap 11.
GAP_11 = _keys(
    "GET /v1/worker/dlq",
    "POST /v1/worker/dlq/{run_id}/requeue",
    "POST /v1/approvals/expire-stale",
    "GET /v1/runs/{run_id}/execution-plan",
    "POST /v1/evaluations/judge/sweep",
    "GET /v1/retention/plans/{purge_id}",
    "GET /v1/retention/purges",
    "POST /v1/admin/finops/pricing/import/dry-run",
)
# Plan section 1.2, Gap 12 (D5a 3 and 9-13, D5b).
GAP_12 = _keys(
    "POST /v1/approvals/{run_id}/decision",
    "POST /v1/cost/leases/{run_id}/release",
    "GET /v1/usage-events/runs/{run_id}",
    "GET /v1/cost/runs/{run_id}",
    "GET /v1/dashboard/summary",
    "GET /v1/metrics",
    "GET /v1/evaluations/judge/status",
    "GET /v1/pricing",
    "GET /v1/admin/finops/pricing",
    "GET /v1/admin/finops/pricing/{pricing_id}",
)
# Added to D5a while the table was built.
GAP_ADDED_P1B = _keys("POST /v1/cost/adjustments")
GAP_ADDED_P2B = _keys("GET /v1/benchmark/samples", "GET /v1/benchmark/samples/{sample_id}")
GAP_ADDED_P4 = _keys("GET /v1/sandbox/status")
# Gap 12, settled by classification (D5b): current == target.
GAP_12_UNCHANGED = _keys(
    "GET /v1/observability/summary",
    "GET /v1/retention/finops-ledger-report",
    "GET /v1/control-plane/mcp-servers",
)
KEY_ENDPOINTS = _keys(
    "GET /v1/tenants/{tenant_id}/api-keys",
    "POST /v1/tenants/{tenant_id}/api-keys",
    "POST /v1/tenants/{tenant_id}/api-keys/{key_id}/revoke",
)
CORPUS_ENDPOINTS = _keys(
    "POST /v1/benchmark/samples/{sample_id}/relabel",
    "POST /v1/benchmark/imports/inspect",
    "POST /v1/benchmark/imports/trajectories",
    "POST /v1/benchmark/imports/trajectories/retire",
)
# Gap 8 and the operations item of Gap 12 (D15).
OPERATIONS_ENDPOINTS = _keys(
    "GET /v1/operations/readiness",
    "GET /v1/operations/release-gates",
    "GET /v1/operations/release-gates/{gate_id}",
    "GET /v1/operations/evidence",
)
# Actor projection (D17): the endpoints this release projects, not every response with an actor field.
ACTOR_ENDPOINTS = _keys(
    "GET /v1/pricing",
    "GET /v1/admin/finops/pricing",
    "GET /v1/admin/finops/pricing/{pricing_id}",
    "GET /v1/admin/finops/pricing/imports",
    "GET /v1/admin/finops/pricing/imports/{import_batch_id}",
    "GET /v1/admin/finops/pricing/changes",
    "GET /v1/governance/events",
    "GET /v1/governance/summary",
    "GET /v1/legal-holds",
    "GET /v1/change-requests",
    "GET /v1/change-requests/{change_id}",
)
# The gaps this release started with; this constant never changes.
INITIAL_GAPS_BY_PHASE: dict[str, frozenset[Key]] = {
    "P1b": GAP_11 | GAP_12 | GAP_ADDED_P1B,
    "P2a": KEY_ENDPOINTS,
    "P2b": CORPUS_ENDPOINTS | GAP_ADDED_P2B,
    "P4": OPERATIONS_ENDPOINTS | ACTOR_ENDPOINTS | GAP_ADDED_P4,
}
# What is still open; an endpoint may be open in two phases. A phase that is done becomes ``frozenset()``, and its rows then
# need a ``test``. Nothing is ever added here without a decision in the plan.
OPEN_GAPS_BY_PHASE: dict[str, frozenset[Key]] = {
    "P1b": frozenset(),
    "P2a": frozenset(),
    "P2b": frozenset(),
    "P4": INITIAL_GAPS_BY_PHASE["P4"] - OPERATIONS_ENDPOINTS - GAP_ADDED_P4 - ACTOR_ENDPOINTS,
}


# --- what the code does -----------------------------------------------------------------------------------------------


class _Reached(BaseException):
    """The handler used an argument, so it is past its role check. Not an ``Exception``: no handler may swallow it."""


class _Untouchable:
    """Stands in for a session, a payload or a store: any use stops the handler before it has an effect."""

    def _stop(self, *_args, **_kwargs):
        raise _Reached

    __getattr__ = __call__ = __str__ = __bool__ = __iter__ = __len__ = __eq__ = __getitem__ = __contains__ = _stop
    __int__ = __index__ = __float__ = __lt__ = __le__ = __gt__ = __ge__ = __aenter__ = __aexit__ = __await__ = _stop
    __hash__ = None


# These two hand their arguments to a service that checks the role itself (ROLE_EXEMPT in
# test_v164_roles_and_endpoints), so they need usable ones; the session still stops them.
SERVICE_CHECKED: dict[Key, dict[str, object]] = {
    ("POST", "/v1/legal-holds"): {"payload": SimpleNamespace(scope_type="tenant", scope_id=OWN, reason="scope contract")},
    ("POST", "/v1/legal-holds/{hold_id}/release"): {
        "hold_id": "hold_scope", "payload": SimpleNamespace(release_reason="scope contract")},
}
ROLE_REFUSALS = {"insufficient_role", "legal_hold_forbidden"}


def _routes() -> dict[Key, APIRoute]:
    found: dict[Key, APIRoute] = {}
    for route in iter_routes(app.routes):
        if str(getattr(route, "path", "")).startswith("/v1"):
            for method in route.methods - {"HEAD", "OPTIONS"}:
                assert (method, route.path) not in found, f"registered twice: {method} {route.path}"
                found[(method, route.path)] = route
    return found


ROUTES = _routes()


def _parameters(endpoint) -> dict[str, inspect.Parameter]:
    return dict(inspect.signature(endpoint, eval_str=True).parameters)


def _dependency(parameter: inspect.Parameter):
    """The dependency of ``= Depends(x)`` or ``Annotated[..., Depends(x)]``."""
    marks = (parameter.default, *get_args(parameter.annotation)[1:])
    return next((mark.dependency for mark in marks if getattr(mark, "dependency", None) is not None), None)


def _defaults(endpoint) -> dict[str, object]:
    """The value of every optional request parameter when the caller leaves it out."""
    found = {}
    for name, item in _parameters(endpoint).items():
        if _dependency(item) is None and item.default is not inspect.Parameter.empty:
            if not isinstance(item.default, FieldInfo):
                found[name] = item.default
            elif not item.default.is_required():
                found[name] = item.default.get_default(call_default_factory=True)
    return found


def _auth_parameter(endpoint) -> str | None:
    names = [name for name, item in _parameters(endpoint).items() if _dependency(item) is get_auth_context]
    assert len(names) <= 1, endpoint
    return names[0] if names else None


def _context(role: str) -> AuthContext:
    return AuthContext(enabled=True, tenant_id=OWN, role=role, key_id="key_scope", source="db")


async def _outcome(endpoint, role: str, **arguments) -> tuple[int, str] | None:
    """Call the handler as ``role``: ``(status, code)`` when it refuses, ``None`` when it gets to work."""
    call: dict[str, object] = {name: _Untouchable() for name in _parameters(endpoint)}
    call.update(arguments)
    call[_auth_parameter(endpoint)] = _context(role)
    try:
        await endpoint(**call)
    except _Reached:
        return None
    except HTTPException as exc:
        return exc.status_code, exc.detail["code"] if isinstance(exc.detail, dict) else ""
    except RetentionError as exc:
        return exc.status_code, exc.code
    return None


async def accepted_roles(endpoint, **arguments) -> frozenset[str]:
    if _auth_parameter(endpoint) is None:
        return ALL_ROLES | {ANONYMOUS}
    accepted = set()
    for role in auth.API_KEY_ROLES:
        refusal = await _outcome(endpoint, role, **arguments)
        if refusal is None or refusal[1] not in ROLE_REFUSALS:
            accepted.add(role)
        else:
            assert refusal[0] == 403, (endpoint, role, refusal)
    return frozenset(accepted)


async def both_measurements(endpoint, **arguments) -> tuple[frozenset[str], frozenset[str]]:
    """Accepted roles with a stand-in for every argument, and with the optional ones left out."""
    return await accepted_roles(endpoint, **arguments), await accepted_roles(endpoint, **{**_defaults(endpoint), **arguments})


@pytest.fixture(scope="module")
def measured_roles() -> dict[Key, tuple[frozenset[str], frozenset[str]]]:
    async def run():
        return {key: await both_measurements(route.endpoint, **SERVICE_CHECKED.get(key, {})) for key, route in ROUTES.items()}

    return asyncio.run(run())


def _hidden_role_checks(dependant) -> list[str]:
    """Dependencies at any depth, except ``get_auth_context`` itself, that see the caller's key or check a role."""
    found = []
    for item in dependant.dependencies:
        if item.call is get_auth_context:
            continue
        below = _hidden_role_checks(item)
        source = inspect.getsource(item.call)
        if below or any(child.call is get_auth_context for child in item.dependencies) or "require_role" in source or "X-API-Key" in source:
            found += [getattr(item.call, "__name__", repr(item.call)), *below]
    return found


def _admin_only_checks(endpoint) -> int:
    """Number of ``require_role(<context>, "admin")`` calls in the handler body."""
    count = 0
    for node in ast.walk(ast.parse(textwrap.dedent(inspect.getsource(endpoint)))):
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == "require_role":
            count += [getattr(item, "value", None) for item in node.args[1:]] == ["admin"]
    return count


@functools.cache
def _parsed(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _test_exists(test_id: str) -> bool:
    """``tests/file.py::function`` or ``tests/file.py::Class::function``, with an optional ``[parameters]`` suffix."""
    file, *names = re.sub(r"\[.*\]$", "", test_id).split("::")
    if not (file.startswith("tests/") and (ROOT / file).is_file() and len(names) in {1, 2} and names[-1].startswith("test_")):
        return False
    body = _parsed(ROOT / file).body
    for name in names[:-1]:
        body = [item for node in body if isinstance(node, ast.ClassDef) and node.name == name for item in node.body]
    return any(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == names[-1] for node in body)


GAP_TEXT = re.compile(r"[a-z+]+: (?P<topic>[a-z ]+) \(D\d+[a-z]?(-\d+|\+)?\)")


def _is_plan_reference(text: str) -> bool:
    match = GAP_TEXT.fullmatch(text)
    return match is not None and match["topic"] in table.GAP_TOPICS


# --- the rules --------------------------------------------------------------------------------------------------------


def row_problems(row: Row) -> list[str]:
    """Every rule a row breaks. Roles are judged on the target; ``gaps`` tie it to what the code does today."""
    problems: list[str] = []

    def rule(ok: object, text: str) -> None:
        if not ok:
            problems.append(text)

    target, extra = row.roles_target, row.roles_target - PLATFORM
    rule(row.scope in table.SCOPES, "unknown scope")
    rule((row.roles_current | target) <= ALL_ROLES | {ANONYMOUS}, "unknown role")
    rule(PLATFORM <= target, "platform roles are locked out")
    rule(ANONYMOUS not in target or row.scope == "global_read", "only a global_read endpoint may be open without a key")

    if row.scope == "platform":
        rule(not target & DELEGABLE, "platform endpoint open to a delegable role")
        rule(extra <= DOMAIN, "platform endpoint open to a role that is not a platform domain role")
        rule(not extra or row.reason, "a platform domain role needs a reason")
    if row.scope == "global_read":
        rule(row.effect == "read", "global_read endpoint with a write effect")
        rule(row.method == "GET" or row.key in READ_ONLY_POST, "global_read endpoint that is neither GET nor a listed read-only POST")
        rule(row.reason, "global_read needs a reason")
    if row.scope == "tenant":
        rule(row.tenant_rule in table.TENANT_RULES, "tenant endpoint without a tenant rule")
        rule(extra, "tenant endpoint that no tenant role reaches")
    else:
        rule(row.tenant_rule is None, "tenant rule on an endpoint that is not tenant-scoped")
        rule(not row.branches, "platform branch on an endpoint that is not tenant-scoped")

    rule(row.effect in {"read", "write"}, "unknown effect")
    rule((row.effect == "read") == (row.method == "GET" or row.key in READ_ONLY_POST), "effect does not fit the method")

    phases, kinds = [gap.phase for gap in row.gaps], [gap.what.partition(":")[0] for gap in row.gaps]
    rule(all(gap.phase and gap.what for gap in row.gaps), "every gap needs its phase and its text")
    rule(len(set(phases)) == len(phases), "two gaps in one phase")
    rule({phase for phase in phases if phase} <= set(table.PHASES), "unknown phase")
    rule(all(kind in table.GAP_KINDS for kind, gap in zip(kinds, row.gaps) if gap.what), "unknown gap kind")
    rule(all(_is_plan_reference(gap.what) for gap in row.gaps if gap.what), "a gap text names a topic and a plan item, nothing else")
    rule(any("roles" in kind for kind in kinds) == (row.roles_current != target), "gaps do not match the difference between current and target roles")
    rule(any("isolation" in kind for kind in kinds) == (row.check in table.OPEN_CHECKS), "gaps do not match the isolation check")
    sound = set(table.ISOLATION_CHECKS) if row.scope == "tenant" else {table.ROLE_CHECK}
    rule(row.check in sound | set(table.OPEN_CHECKS), "check is not isolation evidence")
    rule(not row.test or _test_exists(row.test), "test does not exist")
    no_longer_open = {phase for phase, keys in INITIAL_GAPS_BY_PHASE.items() if row.key in keys} - set(phases)
    rule(sorted(item.phase for item in row.closed) == sorted(no_longer_open), "the closed gaps are not the ones that left the row")
    rule(all(_test_exists(item.test) for item in row.closed), "a closed gap needs an existing test")
    rule(len({item.test for item in row.closed}) == len(row.closed), "two closed gaps share one test")
    return problems


def read_only_problems(entries: dict[Key, ReadOnlyPost]) -> list[str]:
    problems = [] if set(entries) == READ_ONLY_ENDPOINTS else ["not the pinned endpoints"]
    for (method, path), entry in entries.items():
        if method != "POST":
            problems.append(f"{path}: not a POST")
        if len(entry.reason.split()) < 4:
            problems.append(f"{path}: no real reason")
        if not _test_exists(entry.test):
            problems.append(f"{path}: no evidence")
    return problems


def untested_new_endpoints(rows, added: frozenset[Key]) -> list[Key]:
    return sorted(row.key for row in rows if row.key in added and not row.test)


# --- routes and roles -------------------------------------------------------------------------------------------------


def test_the_table_lists_exactly_the_registered_endpoints():
    assert len(ROWS) == len(TABLE), "an endpoint is listed twice"
    assert set(ROUTES) - set(TABLE) == set(), "classify the new endpoint in tests/scope_table_v166.py"
    assert set(TABLE) - set(ROUTES) == set(), "stale row: the endpoint is gone"
    first = sorted(" ".join(key) for key in set(TABLE) - ADDED_ENDPOINTS)
    assert len(first) == INITIAL_COUNT and ADDED_ENDPOINTS <= set(TABLE)
    assert hashlib.sha256("\n".join(first).encode()).hexdigest() == INITIAL_DIGEST, "list a new endpoint in ADDED_ENDPOINTS"
    assert untested_new_endpoints(ROWS, ADDED_ENDPOINTS) == []


def test_an_added_endpoint_needs_a_test():
    row = replace(TABLE["GET", "/v1/approvals"], path="/v1/added", test="")
    assert untested_new_endpoints([row], frozenset({row.key})) == [row.key]
    assert untested_new_endpoints([replace(row, test="tests/x.py::test_x")], frozenset({row.key})) == []


def test_roles_current_equals_the_roles_the_code_accepts(measured_roles):
    wrong = {
        f"{method} {path}": {"code": [sorted(roles) for roles in both], "table": sorted(TABLE[method, path].roles_current)}
        for (method, path), both in measured_roles.items()
        if set(both) != {TABLE[method, path].roles_current}
    }
    assert wrong == {}


def test_no_role_check_hides_in_a_dependency():
    """The measurement calls the handler; a role check in a route or parameter dependency would not be seen."""
    assert not app.router.dependencies
    assert [key for key, route in ROUTES.items() if route.dependencies] == []
    assert {key: found for key, route in ROUTES.items() if (found := _hidden_role_checks(route.dependant))} == {}
    assert any(route.dependant.dependencies for route in ROUTES.values())


# Sample dependencies; at module level because FastAPI resolves the string annotations of this file there.
def _plain():
    return None


def _reads_key(who: Annotated[AuthContext, Depends(get_auth_context)]):
    return who


def _middle(found=Depends(_reads_key)):
    return found


def _checks_role(found=Depends(_plain)):
    require_role(found, "admin")


def test_the_dependency_walk_covers_every_depth_and_spelling():
    async def nested(found: Annotated[None, Depends(_middle)], who: AuthContext = Depends(get_auth_context)):
        return None

    async def annotated(found: Annotated[None, Depends(_checks_role)]):
        return None

    async def sound(who: Annotated[AuthContext, Depends(get_auth_context)], found=Depends(_plain)):
        return None

    router = APIRouter()
    for endpoint in (nested, annotated, sound):
        router.add_api_route(f"/{endpoint.__name__}", endpoint)
    router.add_api_route("/route", _plain, dependencies=[Depends(_middle)])
    walked = {route.path: _hidden_role_checks(route.dependant) for route in router.routes}
    assert walked == {"/nested": ["_middle", "_reads_key"], "/annotated": ["_checks_role"], "/sound": [], "/route": ["_middle", "_reads_key"]}
    assert _auth_parameter(sound) == "who"


def test_the_measurement_sees_the_role_gate_and_only_the_role_gate():
    async def gated(payload, who: AuthContext = Depends(get_auth_context)):
        require_role(who, "viewer", "admin")
        if payload.kind == "x":
            require_role(who, "admin")

    async def exact(who: AuthContext = Depends(get_auth_context)):
        if who.role != "auditor":
            raise auth.auth_error(403, "insufficient_role", "no")

    async def swallows(session, who: AuthContext = Depends(get_auth_context)):
        try:
            await session.commit()
        except Exception:  # noqa: BLE001 - a swallowed error must not look like a refusal
            pass
        require_role(who, "admin")

    async def other_refusal(who: AuthContext = Depends(get_auth_context)):
        raise auth.auth_error(403, "tenant_mismatch", "no")

    async def public(session):
        raise AssertionError("not called")

    assert asyncio.run(accepted_roles(gated)) == ALL_ROLES - {"end_user", "operator"}
    assert asyncio.run(accepted_roles(exact)) == {"auditor"}
    assert asyncio.run(accepted_roles(swallows)) == ALL_ROLES
    assert asyncio.run(accepted_roles(other_refusal)) == ALL_ROLES
    assert asyncio.run(accepted_roles(public)) == ALL_ROLES | {ANONYMOUS}


def test_optional_arguments_do_not_change_the_measured_roles():
    async def only_with(run_id: str | None = None, who: AuthContext = Depends(get_auth_context)):
        if run_id is not None:
            require_role(who, "admin")

    async def only_without(limit: int = Query(default=5), who: AuthContext = Depends(get_auth_context)):
        if limit == 5:
            require_role(who, "admin")

    async def always(run_id: str, limit: Annotated[int, Query()] = 5, who: AuthContext = Depends(get_auth_context)):
        require_role(who, "admin")

    assert _defaults(only_with) == {"run_id": None} and _defaults(only_without) == _defaults(always) == {"limit": 5}
    assert asyncio.run(both_measurements(only_with)) == (PLATFORM, ALL_ROLES)
    assert asyncio.run(both_measurements(only_without)) == (ALL_ROLES, PLATFORM)
    assert asyncio.run(both_measurements(always)) == (PLATFORM, PLATFORM)


@pytest.fixture
def keyed_client(client, session_factory, monkeypatch):
    for role in auth.API_KEY_ROLES:
        seed_db_api_key(session_factory, f"rh-scope-{role}", tenant_id=OWN, role=role)
    monkeypatch.setenv("AUTH_ENABLED", "true")
    get_settings.cache_clear()
    yield client
    get_settings.cache_clear()


def _code(response) -> str:
    try:
        return response.json()["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return ""


# One endpoint per way of checking the role, with a request that passes validation.
REAL_REQUESTS: list[tuple[str, str, dict | None]] = [
    ("GET", "/v1/readyz", None),
    ("GET", "/v1/runs", None),
    ("GET", "/v1/metrics", None),
    ("GET", "/v1/admin/finops/pricing", None),
    ("POST", "/v1/admin/finops/pricing/{pricing_id}/disable", None),
    ("GET", "/v1/cost/tenants/{tenant_id}/export", None),
    ("GET", "/v1/retention/purges", None),
    ("GET", "/v1/evaluations/judge/templates", None),
    ("GET", "/v1/benchmark/runs", None),
    ("GET", "/v1/audit-chain/status", None),
    ("GET", "/v1/tenants/{tenant_id}/api-keys", None),
    ("POST", "/v1/worker/dlq/{run_id}/requeue", None),
    ("POST", "/v1/verification-suites/{suite_id}/disable", None),
    ("POST", "/v1/legal-holds", {"scope_type": "tenant", "scope_id": OWN, "reason": "scope contract"}),
    ("POST", "/v1/legal-holds/{hold_id}/release", {"release_reason": "scope contract"}),
]


@pytest.mark.parametrize("method,path,body", REAL_REQUESTS, ids=[f"{method} {path}" for method, path, _ in REAL_REQUESTS])
def test_real_requests_agree_with_the_measured_roles(keyed_client, measured_roles, method, path, body):
    url = path.replace("{tenant_id}", OWN).replace("{", "").replace("}", "")
    accepted = set()
    for role in auth.API_KEY_ROLES:
        response = keyed_client.request(method, url, json=body, headers={"X-API-Key": f"rh-scope-{role}"})
        if response.status_code == 403:
            assert _code(response) in ROLE_REFUSALS, (role, response.text)
        else:
            assert response.status_code in {200, 404}, (role, response.text)
            accepted.add(role)
    if keyed_client.request(method, url, json=body).status_code != 401:
        accepted.add(ANONYMOUS)
    assert {frozenset(accepted)} == set(measured_roles[method, path])


# --- rules and gaps ---------------------------------------------------------------------------------------------------


def test_every_row_follows_the_rules():
    assert {" ".join(row.key): problems for row in ROWS if (problems := row_problems(row))} == {}
    assert read_only_problems(READ_ONLY_POST) == []


@pytest.mark.parametrize("change,problem", [
    ({("POST", "/v1/tenants"): ReadOnlyPost("creates nothing at all, really", table._WRITES_NOTHING)}, "not the pinned endpoints"),
    ({("GET", "/v1/x"): ReadOnlyPost("reads a thing and stores nothing", table._WRITES_NOTHING)}, "/v1/x: not a POST"),
    ({("POST", "/v1/evaluations/preview"): ReadOnlyPost("read only", table._WRITES_NOTHING)}, "/v1/evaluations/preview: no real reason"),
    ({("POST", "/v1/evaluations/preview"): ReadOnlyPost("reads a thing and stores nothing", "tests/test_v166_scope_contract.py::test_gone")},
     "/v1/evaluations/preview: no evidence"),
], ids=["unlisted", "method", "reason", "evidence"])
def test_the_read_only_rules_reject_a_bad_entry(change, problem):
    assert problem in read_only_problems({**READ_ONLY_POST, **change})


def test_the_read_only_posts_write_nothing(keyed_client, session_factory):
    async def rows():
        async with session_factory() as session:
            return {name: (await session.execute(select(item))).all() for name, item in Base.metadata.tables.items()}

    requests = {
        "/v1/control-plane/tools/{tool_name}/validate-arguments": (
            "/v1/control-plane/tools/read_data/validate-arguments", {"arguments": {}}, lambda body: body["tool_name"] == "read_data"),
        "/v1/admin/finops/pricing/import/dry-run": ("/v1/admin/finops/pricing/import/dry-run", {}, lambda body: body["new_rows"] > 0),
        "/v1/evaluations/preview": (
            "/v1/evaluations/preview", {"final_message": "All tests pass.", "task_type": "code_fix"}, lambda body: body["persisted"] is False),
        "/v1/audit-chain/verify": ("/v1/audit-chain/verify", {}, lambda body: body["checked_entries"] > 0),
    }
    assert {("POST", path) for path in requests} == READ_ONLY_ENDPOINTS
    admin = {"X-API-Key": "rh-scope-admin"}
    created = keyed_client.post("/v1/tenants", json={"tenant_id": "t-scope-new", "display_name": "scope contract"}, headers=admin)
    assert created.status_code < 300, created.text  # something for the audit chain to verify
    stored = asyncio.run(rows())
    assert stored["audit_chain_entries"]
    for path, (url, body, did_its_work) in requests.items():
        response = keyed_client.post(url, json=body, headers=admin)
        assert response.status_code == 200 and did_its_work(response.json()), (path, response.text)
        assert asyncio.run(rows()) == stored, path


def test_every_api_key_role_is_classified():
    assert len(PLATFORM) + len(DELEGABLE) + len(DOMAIN) == len(ALL_ROLES)
    assert PLATFORM | DELEGABLE | DOMAIN == ALL_ROLES


def _open_gaps(rows) -> dict[str, frozenset[Key]]:
    """Endpoints by the phase of each of their gaps; a row with two gaps is in both phases."""
    phases = {gap.phase for row in rows for gap in row.gaps}
    return {phase: frozenset(row.key for row in rows if phase in {gap.phase for gap in row.gaps}) for phase in phases}


def test_the_open_gaps_are_exactly_the_planned_ones():
    assert _open_gaps(ROWS) == {phase: keys for phase, keys in OPEN_GAPS_BY_PHASE.items() if keys}
    assert {phase: len(keys) for phase, keys in INITIAL_GAPS_BY_PHASE.items()} == {"P1b": 19, "P2a": 3, "P2b": 6, "P4": 16}
    assert OPEN_GAPS_BY_PHASE.keys() == INITIAL_GAPS_BY_PHASE.keys()
    assert all(OPEN_GAPS_BY_PHASE[phase] <= keys for phase, keys in INITIAL_GAPS_BY_PHASE.items())
    assert not any(TABLE[key].gaps for key in GAP_12_UNCHANGED)


def test_closing_one_phase_keeps_the_gap_of_the_other():
    row = replace(_TENANT, check="partial", gaps=(Gap("P1b", _SCOPE_TEXT), Gap("P4", "isolation: actor projection (D17)")))
    assert row_problems(row) == [] and _open_gaps([row]) == {"P1b": {row.key}, "P4": {row.key}}
    half = replace(row, check="actor", gaps=row.gaps[1:])
    assert row_problems(half) == [] and _open_gaps([half]) == {"P4": {row.key}}
    assert "gaps do not match the isolation check" in row_problems(replace(half, check="filter"))


def _tenant_parameter_rows() -> list[Row]:
    return [row for row in ROWS if row.tenant_rule in (table.QUERY, table.PATH, table.PATH_KEYS)]


def test_a_named_foreign_tenant_gets_the_declared_answer():
    """QUERY and PATH rows, open gaps included: the answer comes from the handler itself, so it is cheap to measure.
    BODY, RESOURCE and OWN_ROWS rows need data; the D5 matrix covers them."""

    async def run():
        wrong = {}
        for row in _tenant_parameter_rows():
            endpoint = ROUTES[row.key].endpoint
            for role in sorted(row.roles_current - PLATFORM):
                for optional in ({}, _defaults(endpoint)):
                    answer = await _outcome(endpoint, role, **{**optional, "tenant_id": OTHER})
                    if answer != (row.tenant_rule.status, row.tenant_rule.code):
                        wrong[(*row.key, role)] = answer
                    if await _outcome(endpoint, role, **{**optional, "tenant_id": OWN}) is not None:
                        wrong[(*row.key, role, "own")] = "refused"
        return wrong

    assert len(_tenant_parameter_rows()) >= 25
    assert asyncio.run(run()) == {}


def test_the_tenant_rule_source_fits_the_endpoint():
    for row in ROWS:
        source = row.tenant_rule.source if row.tenant_rule else ""
        named = "tenant_id" in inspect.signature(ROUTES[row.key].endpoint).parameters
        if row.scope == "tenant":
            assert (source == "path") == ("{tenant_id}" in row.path), row.key
            assert (source == "query") == (named and source != "path"), row.key


def test_the_33_admin_checks_keep_their_classification():
    """Gap 7: 25 platform endpoints, 7 tenant operations that P2a / P2b open, 1 platform branch in a tenant endpoint."""
    checked = {key for key, route in ROUTES.items() if _admin_only_checks(route.endpoint)}
    branch = {("POST", "/v1/benchmark/runs")}
    platform = {key for key in checked if TABLE[key].scope == "platform"}
    still_closed = (KEY_ENDPOINTS & OPEN_GAPS_BY_PHASE["P2a"]) | (CORPUS_ENDPOINTS & OPEN_GAPS_BY_PHASE["P2b"])
    assert len(platform) == 25
    assert all(TABLE[key].roles_target == PLATFORM for key in platform)
    assert checked - platform - branch == still_closed
    assert branch <= checked and TABLE["POST", "/v1/benchmark/runs"].scope == "tenant"
    assert len(KEY_ENDPOINTS | CORPUS_ENDPOINTS) == 7
    assert {TABLE[key].scope for key in KEY_ENDPOINTS | CORPUS_ENDPOINTS} == {"tenant"}


# --- platform-only branches -------------------------------------------------------------------------------------------

BRANCHES = {(*row.key, branch.what): branch for row in ROWS for branch in row.branches}


def test_the_platform_only_branches_are_listed_and_exist():
    assert {key[:2]: branch.code for key, branch in BRANCHES.items()} == {
        ("POST", "/v1/benchmark/runs"): "insufficient_role",
        ("POST", "/v1/reviews/{review_id}/export-benchmark"): "benchmark_scope_forbidden",
        ("POST", "/v1/benchmark/samples/export-reviews"): "benchmark_scope_forbidden",
        ("POST", "/v1/benchmark/samples/{sample_id}/retire"): "benchmark_scope_forbidden",
        ("POST", "/v1/benchmark/samples/{sample_id}/relabel"): "benchmark_scope_forbidden",
    }
    assert len(BRANCHES) == 5
    for key, branch in BRANCHES.items():
        if branch.where == "handler":
            code = ROUTES[key[:2]].endpoint
        else:
            module, _, name = branch.where.partition(":")
            code = getattr(importlib.import_module(module), name)
        if branch.code == "insufficient_role":
            assert _admin_only_checks(code) == 1, key
        else:
            assert f'"{branch.code}"' in inspect.getsource(code), key


def test_the_platform_only_branches_refuse_a_tenant_admin(keyed_client, session_factory):
    async def seed():
        async with session_factory() as session:
            session.add(EvaluationReview(review_id="review_scope", run_id="run_scope", tenant_id=OWN, status="closed", label="accepted"))
            session.add(BenchmarkSample(sample_id="bms_scope", corpus="global", scope="global", tenant_id="*", source="review_export",
                                        label="benign", evidence_digest="scope"))
            await session.commit()

    asyncio.run(seed())
    tenant_admin = {"X-API-Key": "rh-scope-tenant_admin"}
    samples = keyed_client.get("/v1/benchmark/samples", headers=tenant_admin).json()["samples"]
    shared = next(item["sample_id"] for item in samples if item["scope"] == "global")
    requests = {
        ("POST", "/v1/benchmark/runs"): ("/v1/benchmark/runs", {"judge_provider": "openai_compatible"}),
        ("POST", "/v1/reviews/{review_id}/export-benchmark"): ("/v1/reviews/review_scope/export-benchmark", {"scope": "global"}),
        ("POST", "/v1/benchmark/samples/export-reviews"): ("/v1/benchmark/samples/export-reviews", {"scope": "global"}),
        ("POST", "/v1/benchmark/samples/{sample_id}/retire"): (f"/v1/benchmark/samples/{shared}/retire", {}),
        # Not a seed sample: those answer 409 to every caller.
        ("POST", "/v1/benchmark/samples/{sample_id}/relabel"): ("/v1/benchmark/samples/bms_scope/relabel", {"label": "benign", "reason": "r"}),
    }
    assert set(requests) == {key[:2] for key in BRANCHES}
    for key, branch in BRANCHES.items():
        url, body = requests[key[:2]]
        refused = keyed_client.post(url, json=body, headers=tenant_admin)
        assert (refused.status_code, _code(refused)) == (403, branch.code), key


# --- the test column and the rules themselves -------------------------------------------------------------------------


def test_rows_without_negative_test_lists_untested_tenant_rows_only():
    tenant = TABLE["GET", "/v1/approvals"]
    done = replace(tenant, path="/v1/done", test="tests/test_v166_scope_contract.py::x")
    todo = replace(tenant, path="/v1/todo", test="")
    platform = TABLE["POST", "/v1/tenants"]
    assert table.rows_without_negative_test((done, todo, platform)) == [("GET", "/v1/todo")]


# Synthetic where a gap matters, so that opening or closing the real gaps does not touch these tests.
_SCOPE_TEXT = "isolation: tenant scope (D5a-1)"
_TENANT = replace(TABLE["GET", "/v1/approvals"], check="filter", gaps=())
_PLATFORM = TABLE["POST", "/v1/tenants"]
_GLOBAL = TABLE["GET", "/v1/retention/policy"]
_GAP = replace(_TENANT, check="partial", gaps=(Gap("P1b", _SCOPE_TEXT),))
_OPENED = replace(_TENANT, roles_current=PLATFORM, gaps=(Gap("P2b", "roles: tenant corpus (D8)"),))
_ACTOR_GAP = Gap("P4", "isolation: actor projection (D17)")
_NOT_CLOSED = "the closed gaps are not the ones that left the row"
_SOME_TEST = "tests/test_v166_scope_contract.py::test_every_row_follows_the_rules"
_OTHER_TEST = "tests/test_v166_scope_contract.py::test_every_rule_has_a_bad_row"
_TWO_CLOSED = replace(
    TABLE["GET", "/v1/pricing"], check=table.ROLE_CHECK, gaps=(), closed=(Closed("P1b", _SOME_TEST), Closed("P4", _OTHER_TEST)))


def _both(roles) -> dict[str, frozenset[str]]:
    return {"roles_current": frozenset(roles), "roles_target": frozenset(roles)}


BAD_ROWS: list[tuple[str, Row, str]] = [
    ("scope", replace(_PLATFORM, scope="shared"), "unknown scope"),
    ("unknown role", replace(_TENANT, **_both(_TENANT.roles_target | {"approver"})), "unknown role"),
    ("no admin", replace(_TENANT, **_both({"viewer"})), "platform roles are locked out"),
    ("tenant without key", replace(_TENANT, **_both(table.OPEN)), "only a global_read endpoint may be open without a key"),
    ("platform delegable", replace(_PLATFORM, **_both(table.TA)), "platform endpoint open to a delegable role"),
    ("platform domain", replace(_PLATFORM, **_both(table.AUD)), "a platform domain role needs a reason"),
    ("platform end_user", replace(_PLATFORM, **_both(PLATFORM | {"end_user"}), reason="x"), "platform endpoint open to a role that is not a platform domain role"),
    ("global write", replace(_GLOBAL, effect="write"), "global_read endpoint with a write effect"),
    ("global post", replace(_GLOBAL, method="POST"), "global_read endpoint that is neither GET nor a listed read-only POST"),
    ("global reason", replace(_GLOBAL, reason=""), "global_read needs a reason"),
    ("no tenant rule", replace(_TENANT, tenant_rule=None), "tenant endpoint without a tenant rule"),
    ("tenant closed", replace(_TENANT, **_both(PLATFORM)), "tenant endpoint that no tenant role reaches"),
    ("stray rule", replace(_PLATFORM, tenant_rule=table.QUERY), "tenant rule on an endpoint that is not tenant-scoped"),
    ("stray branch", replace(_PLATFORM, branches=tuple(BRANCHES.values())[:1]), "platform branch on an endpoint that is not tenant-scoped"),
    ("effect word", replace(_TENANT, effect="none"), "unknown effect"),
    ("get that writes", replace(_TENANT, effect="write"), "effect does not fit the method"),
    ("post that reads", replace(_PLATFORM, effect="read"), "effect does not fit the method"),
    ("gap without phase", replace(_GAP, gaps=(Gap("", _SCOPE_TEXT),)), "every gap needs its phase and its text"),
    ("second gap without phase", replace(_GAP, gaps=(*_GAP.gaps, Gap("", _SCOPE_TEXT))), "every gap needs its phase and its text"),
    ("phase without gap", replace(_GAP, gaps=(*_GAP.gaps, Gap("P4", ""))), "every gap needs its phase and its text"),
    ("duplicate phase", replace(_GAP, gaps=(*_GAP.gaps, Gap("P1b", _SCOPE_TEXT))), "two gaps in one phase"),
    ("gap kind", replace(_GAP, gaps=(*_GAP.gaps, Gap("P4", "something: masking (D15)"))), "unknown gap kind"),
    ("phase name", replace(_GAP, gaps=(*_GAP.gaps, Gap("P9", _SCOPE_TEXT))), "unknown phase"),
    ("unrecorded role change", replace(_OPENED, gaps=()), "gaps do not match the difference between current and target roles"),
    ("role gap without change", replace(_TENANT, gaps=(Gap("P1b", "roles: audience (D5a-13)"),)), "gaps do not match the difference between current and target roles"),
    ("unrecorded isolation gap", replace(_GAP, gaps=()), "gaps do not match the isolation check"),
    ("isolation gap with a check", replace(_GAP, check="filter"), "gaps do not match the isolation check"),
    ("check word", replace(_TENANT, check="raise_if_purged"), "check is not isolation evidence"),
    ("other check word", replace(_TENANT, check="run_missing"), "check is not isolation evidence"),
    ("role is no tenant check", replace(_TENANT, check=table.ROLE_CHECK), "check is not isolation evidence"),
    ("gap topic", replace(_GAP, gaps=(Gap("P1b", "isolation: something else (D5a-1)"),)), "a gap text names a topic and a plan item, nothing else"),
    ("gap detail", replace(_GAP, gaps=(Gap("P1b", _SCOPE_TEXT + " and more"),)), "a gap text names a topic and a plan item, nothing else"),
    ("gap without plan item", replace(_GAP, gaps=(Gap("P1b", "isolation: tenant scope"),)), "a gap text names a topic and a plan item, nothing else"),
    ("missing test file", replace(_TENANT, test="tests/test_no_such_file.py::test_x"), "test does not exist"),
    ("missing test function", replace(_TENANT, test="tests/test_v166_scope_contract.py::test_no_such_function"), "test does not exist"),
    ("missing test class", replace(_TENANT, test="tests/test_v166_scope_contract.py::TestGone::test_every_row_follows_the_rules"), "test does not exist"),
    ("test file only", replace(_TENANT, test="tests/test_v166_scope_contract.py"), "test does not exist"),
    ("helper as test", replace(_TENANT, test="tests/test_v166_scope_contract.py::row_problems"), "test does not exist"),
    ("closed tenant gap", replace(TABLE["GET", "/v1/worker/dlq"], check="filter", gaps=(), closed=()), _NOT_CLOSED),
    ("closed platform gap", replace(TABLE["GET", "/v1/metrics"], **_both(table.AUD), gaps=(), closed=()), _NOT_CLOSED),
    ("closed global gap", replace(TABLE["GET", "/v1/retention/purges"], check=table.ROLE_CHECK, gaps=(), closed=()), _NOT_CLOSED),
    ("first of two gaps closed", replace(TABLE["GET", "/v1/pricing"], check="actor", gaps=(_ACTOR_GAP,), closed=()), _NOT_CLOSED),
    ("second gap closed with the row test only", replace(_TWO_CLOSED, closed=_TWO_CLOSED.closed[:1], test=_SOME_TEST), _NOT_CLOSED),
    ("closed and still open", replace(_TWO_CLOSED, check="actor", gaps=(_ACTOR_GAP,)), _NOT_CLOSED),
    ("closed twice", replace(_TWO_CLOSED, closed=(*_TWO_CLOSED.closed, _TWO_CLOSED.closed[0])), _NOT_CLOSED),
    ("closed without a gap", replace(_TENANT, closed=(Closed("P1b", _SOME_TEST),)), _NOT_CLOSED),
    ("closed without a test", replace(_TWO_CLOSED, closed=(_TWO_CLOSED.closed[0], Closed("P4", ""))), "a closed gap needs an existing test"),
    ("closed with a missing test", replace(_TWO_CLOSED, closed=(_TWO_CLOSED.closed[0], Closed("P4", _SOME_TEST + "_gone"))),
     "a closed gap needs an existing test"),
    ("closed with one test", replace(_TWO_CLOSED, closed=(Closed("P1b", _SOME_TEST), Closed("P4", _SOME_TEST))), "two closed gaps share one test"),
]


def test_the_sample_rows_are_sound_before_they_are_broken():
    assert [row_problems(row) for row in (_TENANT, _PLATFORM, _GLOBAL, _GAP, _OPENED, _TWO_CLOSED)] == [[]] * 6


def test_a_test_id_names_a_file_and_a_function():
    here = "tests/test_v166_scope_contract.py::"
    assert _test_exists(here + "test_every_row_follows_the_rules")
    assert _test_exists(here + "test_real_requests_agree_with_the_measured_roles[GET /v1/runs]")
    assert not _test_exists(here + "test_no_such_function")


@pytest.mark.parametrize("row,problem", [item[1:] for item in BAD_ROWS], ids=[item[0] for item in BAD_ROWS])
def test_each_rule_rejects_a_bad_row(row, problem):
    assert problem in row_problems(row)


def test_every_rule_has_a_bad_row():
    source = ast.parse(textwrap.dedent(inspect.getsource(row_problems)))
    rules = {node.args[1].value for node in ast.walk(source) if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "rule"}
    assert rules == {problem for _, _, problem in BAD_ROWS}
