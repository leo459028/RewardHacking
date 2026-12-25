"""v1.6.6 P1a: role classes and the single platform / tenant decision point in ``app/services/auth.py`` (D1, D2, D3),
and the AST contract that refuses a second copy of either."""

from __future__ import annotations

import ast
import asyncio
import functools
import inspect
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.common import _query_tenant
from app.core.config import get_settings
from app.services import auth, change_requests, retention
from app.services.auth import AuthContext
from tests.v166_fixtures import World, world  # noqa: F401 - pytest fixture

ROOT = Path(__file__).resolve().parents[1]

OWN = "t-own"
OTHER = "t-other"
AUTH_OFF = AuthContext(enabled=False)
MISMATCH_TEXT = "Query tenant_id does not match API key tenant."
PLATFORM = {"admin", "super_admin"}
NOT_PLATFORM = [role for role in auth.API_KEY_ROLES if role not in PLATFORM]


def _ctx(role: str, tenant_id: str | None = OWN) -> AuthContext:
    return AuthContext(enabled=True, tenant_id=tenant_id, role=role, key_id="key_t", source="db")


# --- D1: role classes -----------------------------------------------------------------------------------------------


def _classification_problems() -> dict[str, int]:
    """Roles of ``API_KEY_ROLES`` (or of a class) that are not in exactly one class -> number of classes."""
    classes = (auth.PLATFORM_ROLES, auth.TENANT_DELEGABLE_ROLES, auth.PLATFORM_DOMAIN_ROLES)
    counts = {role: sum(role in members for members in classes) for role in auth.API_KEY_ROLES}
    counts.update({role: 0 for members in classes for role in members if role not in auth.API_KEY_ROLES})
    return {role: count for role, count in counts.items() if count != 1}


def test_role_classes_are_the_decided_ones():
    assert auth.PLATFORM_ROLES == ("admin", "super_admin")
    assert auth.TENANT_DELEGABLE_ROLES == ("viewer", "operator", "reviewer", "tenant_admin", "end_user")
    assert auth.PLATFORM_DOMAIN_ROLES == ("finops_admin", "auditor")


def test_every_api_key_role_is_in_exactly_one_class():
    assert _classification_problems() == {}, "classify the role in app/services/auth.py (a new role is not delegable)"


def test_an_unclassified_a_doubly_classified_and_a_removed_role_are_reported(monkeypatch):
    monkeypatch.setattr(auth, "API_KEY_ROLES", (*auth.API_KEY_ROLES, "brand_new"))
    assert _classification_problems() == {"brand_new": 0}
    monkeypatch.setattr(auth, "PLATFORM_DOMAIN_ROLES", (*auth.PLATFORM_DOMAIN_ROLES, "viewer"))
    assert _classification_problems() == {"brand_new": 0, "viewer": 2}
    monkeypatch.setattr(auth, "API_KEY_ROLES", tuple(r for r in auth.API_KEY_ROLES if r not in {"brand_new", "auditor"}))
    assert _classification_problems() == {"viewer": 2, "auditor": 0}


@pytest.mark.parametrize("name", ["PLATFORM_ROLES", "TENANT_DELEGABLE_ROLES", "PLATFORM_DOMAIN_ROLES"])
def test_role_classes_are_written_out_so_a_new_role_is_not_delegable_by_default(name):
    """A class computed from API_KEY_ROLES ("all but ...") would take in a new role without anyone deciding it."""
    tree = ast.parse(inspect.getsource(auth))
    values = [node.value for node in tree.body
              if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id == name]
    assert len(values) == 1 and isinstance(values[0], ast.Tuple)
    assert all(isinstance(item, ast.Constant) for item in values[0].elts)


# --- D2: is_platform_role, is_platform, service_role ----------------------------------------------------------------


@pytest.mark.parametrize("role", auth.API_KEY_ROLES)
def test_platform_decision_and_service_role_for_every_role(role):
    platform = role in PLATFORM
    assert auth.is_platform_role(role) is platform
    for tenant_id in (OWN, "default", None):
        assert auth.is_platform(_ctx(role, tenant_id)) is platform
        assert auth.service_role(_ctx(role, tenant_id)) == ("admin" if platform else role)


@pytest.mark.parametrize("role", ["", "Admin", "admin ", "approver", "platform_admin"])
def test_unknown_roles_are_never_platform(role):
    assert auth.is_platform_role(role) is False
    assert auth.is_platform(_ctx(role)) is False
    assert auth.service_role(_ctx(role)) == role


@pytest.mark.parametrize("role", auth.API_KEY_ROLES)
def test_authentication_off_is_platform_whatever_the_role(role):
    context = AuthContext(enabled=False, role=role)
    assert auth.is_platform(context) is True
    assert auth.service_role(context) == "admin"


# --- D2 / D3: require_tenant_scope ----------------------------------------------------------------------------------


def _refused(context: AuthContext, target: str | None, *, platform_may_cross: bool, code: str) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        auth.require_tenant_scope(context, target, platform_may_cross=platform_may_cross, code=code)
    return caught.value


def test_both_keywords_are_required_and_keyword_only():
    parameters = inspect.signature(auth.require_tenant_scope).parameters
    assert list(parameters) == ["ctx", "target_tenant_id", "platform_may_cross", "code"]
    for name in ("platform_may_cross", "code"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        auth.require_tenant_scope(AUTH_OFF, None, code="tenant_mismatch")
    with pytest.raises(TypeError):
        auth.require_tenant_scope(AUTH_OFF, None, platform_may_cross=True)


@pytest.mark.parametrize("target", [None, "", OWN, OTHER])
@pytest.mark.parametrize("cross", [True, False])
def test_scope_with_authentication_off_returns_the_target_unchanged(target, cross):
    assert auth.require_tenant_scope(AUTH_OFF, target, platform_may_cross=cross, code="tenant_mismatch") == target


@pytest.mark.parametrize("target", [None, "", OWN, OTHER])
@pytest.mark.parametrize("tenant_id", [OWN, None])
@pytest.mark.parametrize("role", sorted(PLATFORM))
def test_scope_of_a_crossing_platform_caller_is_the_target_unchanged(role, tenant_id, target):
    """``None`` stays ``None`` (every tenant): no default tenant is filled in here."""
    scope = auth.require_tenant_scope(_ctx(role, tenant_id), target, platform_may_cross=True, code="tenant_mismatch")
    assert scope == target


CONFINED = [(role, False) for role in auth.API_KEY_ROLES] + [(role, True) for role in NOT_PLATFORM]


@pytest.mark.parametrize(("role", "cross"), CONFINED)
def test_scope_of_every_other_caller_is_its_own_tenant(role, cross):
    for target in (None, "", OWN):
        assert auth.require_tenant_scope(_ctx(role), target, platform_may_cross=cross, code="tenant_mismatch") == OWN
    for target in (OTHER, "default", OWN.upper(), f"{OWN} "):
        error = _refused(_ctx(role), target, platform_may_cross=cross, code="tenant_mismatch")
        assert error.status_code == 403
        assert error.detail == {"code": "tenant_mismatch", "message": MISMATCH_TEXT}


@pytest.mark.parametrize("missing", [None, ""])
@pytest.mark.parametrize(("role", "cross"), CONFINED)
def test_scope_of_a_key_without_a_tenant_is_the_default_tenant(role, cross, missing):
    context = _ctx(role, missing)
    for target in (None, "", "default"):
        assert auth.require_tenant_scope(context, target, platform_may_cross=cross, code="tenant_mismatch") == "default"
    error = _refused(context, OTHER, platform_may_cross=cross, code="tenant_mismatch")
    assert (error.status_code, error.detail["code"]) == (403, "tenant_mismatch")


def test_scope_error_carries_the_code_of_the_call_site():
    error = _refused(_ctx("tenant_admin"), OTHER, platform_may_cross=True, code="cross_tenant_denied")
    assert (error.status_code, error.detail["code"]) == (403, "cross_tenant_denied")
    assert OTHER not in error.detail["message"] and OWN not in error.detail["message"]


def _query_tenant_v165(tenant_id: str | None, auth_context: AuthContext) -> str | None:
    """The reference: a verbatim copy of ``app.api.common._query_tenant`` before v1.6.6. Never edit it."""
    if auth_context.enabled:
        auth_tenant = auth_context.tenant_id or "default"
        if tenant_id and tenant_id != auth_tenant:
            raise auth.auth_error(403, "tenant_mismatch", "Query tenant_id does not match API key tenant.")
        return auth_tenant
    return tenant_id


def _outcome(call) -> tuple:
    try:
        return ("ok", call())
    except HTTPException as error:
        return ("error", error.status_code, error.detail)


@pytest.mark.parametrize("target", [None, "", OWN, OTHER, "default"])
@pytest.mark.parametrize("tenant_id", [OWN, None])
@pytest.mark.parametrize("role", auth.API_KEY_ROLES)
def test_query_tenant_and_the_non_crossing_scope_answer_as_before(role, tenant_id, target):
    """D3 (a): ``_query_tenant`` is ``platform_may_cross=False, code="tenant_mismatch"``, for admin keys too."""
    for context in (_ctx(role, tenant_id), AuthContext(enabled=False, tenant_id=tenant_id, role=role)):
        before = _outcome(lambda: _query_tenant_v165(target, context))
        scope = _outcome(lambda: auth.require_tenant_scope(context, target, platform_may_cross=False, code="tenant_mismatch"))
        assert scope == before
        assert _outcome(lambda: _query_tenant(target, context)) == before


# --- D3 (b): an empty ``?tenant_id=`` -------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["admin", "super_admin", None, "tenant_admin"])
def test_an_empty_tenant_id_never_lists_every_change_request(world: World, role):  # noqa: F811
    """``None`` means every request, ``""`` is a tenant nobody has. ``role=None``: authentication off."""
    of_a, of_b = (made.id for made in (world.create("change_request", world.a), world.create("change_request", world.b)))
    of_platform = world.create("change_request", world.a, tenant_id=None).id
    if role is None:
        world.configure(AUTH_ENABLED="false")

    def listed(query: str) -> tuple[int, list[str]]:
        response = world.call(role, "GET", f"/v1/change-requests{query}")
        assert response.status_code == 200, response.text
        body = response.json()
        return body["count"], sorted(row["change_id"] for row in body["change_requests"])

    if role == "tenant_admin":
        assert listed("?tenant_id=") == listed("") == (1, [of_a])
    else:
        assert listed("") == (3, sorted([of_a, of_b, of_platform]))
        assert listed("?tenant_id=") == (0, [])


# --- D2: an unmapped "super_admin" in the service layer --------------------------------------------------------------


def test_service_layer_result_for_a_raw_super_admin(session_factory):
    """The API maps ``super_admin`` to ``admin`` (``service_role``), so no caller passes it. Recorded, not desired: since D2
    releasing a hold accepts it (``is_platform_role``); creating one still refuses it (``HOLD_CREATE_ROLES``)."""

    async def create(actor_role: str, scope_id: str) -> str:
        async with session_factory() as session:
            hold = await retention.create_hold(
                session, scope_type="tenant", scope_id=scope_id, reason="case", actor="root", actor_role=actor_role)
            return hold.hold_id

    async def prepare(role: str, hold_id: str) -> change_requests.Prepared:
        requester = change_requests.Requester(actor="root", kind="api_key", role=role)
        async with session_factory() as session:
            return await change_requests._prepare_hold_release(
                session, get_settings(), {"hold_id": hold_id, "release_reason": "done"}, requester)

    async def release(actor_role: str, hold_id: str) -> None:
        async with session_factory() as session:
            await retention.release_hold(session, hold_id, actor="root", actor_role=actor_role, release_reason="done")

    async def stored() -> list[tuple[str, str]]:
        async with session_factory() as session:
            return [(hold.scope_id, hold.status) for hold in await retention.list_holds(session)]

    async def refused(call) -> None:
        with pytest.raises(retention.RetentionError) as caught:
            await call
        assert (caught.value.code, caught.value.status_code) == ("legal_hold_forbidden", 403)

    async def scenario() -> None:
        await refused(create("super_admin", OTHER))
        assert await stored() == []
        hold_id = await create("admin", OWN)
        await refused(prepare("tenant_admin", hold_id))
        await refused(release("tenant_admin", hold_id))
        assert await stored() == [(OWN, "active")]
        prepared = await prepare("super_admin", hold_id)
        assert (prepared.target_ref, prepared.tenant_id) == (f"hold:{hold_id}", OWN)
        await release("super_admin", hold_id)
        assert await stored() == [(OWN, "released")]

    asyncio.run(scenario())


# --- D1: no second copy (AST contract) ------------------------------------------------------------------------------

LITERAL = "platform_role_literal"  # (a) a set / tuple / list that is exactly {"admin", "super_admin"}
COMPARISON = "platform_role_comparison"  # (b) a role compared with "admin" / "super_admin"
ROLE_CLASS = "role_class_membership"  # a role looked up in PLATFORM_ROLES / TENANT_DELEGABLE_ROLES
TENANT_CHECK = "tenant_check"  # answers one of TENANT_CODES without require_tenant_scope()
TENANT_COMPARISON = "tenant_comparison"  # compares the caller's own tenant
TENANT_CODES = {"tenant_mismatch", "cross_tenant_denied"}
# Endpoints ask is_platform() and require_tenant_scope(). Services may use the role classes and hold tenant columns.
API_ONLY = {ROLE_CLASS, TENANT_COMPARISON}

SCOPE_DIRS = ("app/api",)
SCOPE_FILES = (
    "app/services/change_requests.py",
    "app/services/retention.py",
    "app/services/api_key_provenance.py",  # D1: imports PLATFORM_ROLES instead of keeping its own
)

# Files under app/ outside the scope of D1 that name platform roles -> reason. Exact: a new or a stale file fails.
OUT_OF_SCOPE: dict[str, str] = {
    "app/services/auth.py": "the one place that defines the platform roles and decides on them",
    "app/services/access/users.py": "counts and protects Dashboard admins (DashboardUser.role), which are not API key roles",
    "app/services/api_key_admin.py": "compares the role of the requested key, not the role of a caller",
    "app/services/operations.py": "counts Dashboard accounts (DashboardUser.role), which are not API key roles",
}

# Tenant checks that stay outside require_tenant_scope() -> reason. Exact: one occurrence per row, a stale row fails.
_BODY_TENANT = "checks the tenant in the request body, with its own error text, and fills in the default tenant when " \
    "authentication is off"
OTHER_TENANT_CHECKS: dict[tuple[str, str, str], str] = {
    ("app/api/routers/submit.py", "_request_with_tenant", TENANT_CHECK): _BODY_TENANT,
    ("app/api/routers/submit.py", "_request_with_tenant", TENANT_COMPARISON): _BODY_TENANT,
    ("app/api/routers/change_requests.py", "_ensure_visible", TENANT_COMPARISON): "answers 404, not 403: the caller must "
    "not learn that the request exists",
}

COLLECTIONS = (ast.Set, ast.Tuple, ast.List)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
ROLE_CLASSES = {"PLATFORM_ROLES", "TENANT_DELEGABLE_ROLES"}
CONTEXT_NAMES = frozenset({"auth_context", "ctx", "context", "auth"})  # besides every name annotated AuthContext


def _is_role_name(name: str) -> bool:
    return name == "role" or name.endswith("_role")


def _last_name(node: ast.AST) -> str:
    """``f`` for ``f`` and ``module.f``."""
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _getattr_name(node: ast.Call) -> object:
    """``"role"`` for ``getattr(x, "role", ...)``."""
    known = _last_name(node.func) == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
    return node.args[1].value if known else None


def _reaches(node: ast.AST, leaf: Callable[[ast.AST], bool]) -> bool:
    """``leaf`` holds for ``node`` or for a value it passes on: ``(x or "")``, ``x.lower()``, ``str(x)``, ``{x}``,
    ``x if c else y``, ``(n := x)``."""
    if leaf(node):
        return True
    inner: list[ast.AST] = []
    if isinstance(node, ast.BoolOp):
        inner = node.values
    elif isinstance(node, ast.IfExp):
        inner = [node.body, node.orelse]
    elif isinstance(node, ast.NamedExpr):
        inner = [node.value]
    elif isinstance(node, COLLECTIONS):
        inner = node.elts
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        inner = [node.func.value]
    elif isinstance(node, ast.Call) and _last_name(node.func) == "str":
        inner = node.args
    return any(_reaches(item, leaf) for item in inner)


def _assignments(body: list[ast.stmt]) -> list[tuple[str, ast.AST]]:
    """``(name, value)`` for every assignment in ``body``; nested functions and classes have their own."""
    pairs: list[tuple[str, ast.AST]] = []

    def pair(target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(target, ast.Name) and value is not None:
            pairs.append((target.id, value))
        elif isinstance(target, COLLECTIONS) and isinstance(value, COLLECTIONS) and len(target.elts) == len(value.elts):
            for item, part in zip(target.elts, value.elts):
                pair(item, part)

    todo: list[ast.AST] = list(body)
    while todo:
        node = todo.pop()
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            continue
        if isinstance(node, ast.Assign):
            for target in node.targets:
                pair(target, node.value)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)):
            pair(node.target, node.value)
        todo.extend(ast.iter_child_nodes(node))
    return pairs


def _strings(node: ast.AST, constant: Callable[[ast.AST], set[str | None]]) -> set[str | None]:
    """The strings an expression holds; ``None`` stands for anything else. ``constant`` looks up a name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, COLLECTIONS):
        return {value for item in node.elts for value in _strings(item, constant)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1:
        return _strings(node.args[0], constant)  # frozenset({...}), set((...)), tuple([...])
    return constant(node)


def _constants(body: list[ast.stmt]) -> dict[str, set[str | None]]:
    """Names in ``body`` that hold platform roles only."""
    found = {name: _strings(value, lambda _: {None}) for name, value in _assignments(body)}
    return {name: values for name, values in found.items() if values and values <= PLATFORM}


@functools.cache
def _app_constants() -> dict[str, set[str | None]]:
    """Module constants anywhere under app/ that hold platform roles only, by name, for ``from x import ADMIN``."""
    found: dict[str, set[str | None]] = {}
    for path in sorted((ROOT / "app").rglob("*.py")):
        found.update(_constants(ast.parse(path.read_text(encoding="utf-8")).body))
    return found


@dataclass(frozen=True)
class _Names:
    """What the names visible at one place stand for. Aliases are per function and ignore the order of statements."""

    imports: dict[str, str]  # local name -> imported name
    constants: dict[str, set[str | None]]
    roles: frozenset[str] = frozenset()  # local names that hold a role
    contexts: frozenset[str] = CONTEXT_NAMES
    tenants: frozenset[str] = frozenset()  # local names that hold the caller's tenant

    @classmethod
    def of_module(cls, tree: ast.Module) -> "_Names":
        imports = {alias.asname or alias.name: alias.name
                   for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
        constants = {name: _app_constants()[original] for name, original in imports.items() if original in _app_constants()}
        return cls(imports, constants | _constants(tree.body)).with_aliases(tree.body)

    def inside(self, function: ast.FunctionDef | ast.AsyncFunctionDef) -> "_Names":
        arguments = function.args
        parameters = [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
        names = {parameter.arg for parameter in parameters}
        contexts = {item.arg for item in parameters if item.annotation and "AuthContext" in ast.unparse(item.annotation)}
        return replace(
            self, roles=self.roles - names, tenants=self.tenants - names, contexts=self.contexts | contexts
        ).with_aliases(function.body)

    def with_aliases(self, body: list[ast.stmt]) -> "_Names":
        names, pairs = self, _assignments(body)
        while True:  # until nothing new: an alias of an alias
            found = replace(
                names,
                roles=names.roles | {name for name, value in pairs if names.is_role(value)},
                contexts=names.contexts | {name for name, value in pairs if names.is_context(value)},
                tenants=names.tenants | {name for name, value in pairs if names.is_own_tenant(value)},
            )
            if found == names:
                return names
            names = found

    def original(self, node: ast.AST) -> str:
        name = _last_name(node)
        return self.imports.get(name, name) if isinstance(node, ast.Name) else name

    def values(self, node: ast.AST) -> set[str | None]:
        def constant(item: ast.AST) -> set[str | None]:
            if isinstance(item, ast.Name):
                return self.constants.get(item.id, {None})
            if isinstance(item, ast.Attribute) and item.attr.isupper():
                return _app_constants().get(item.attr, {None})  # permissions.ADMIN
            return {None}

        return _strings(node, constant)

    def platform_values(self, node: ast.AST) -> set[str | None]:
        """The platform roles an expression names, or nothing when it is not made of platform roles only."""
        values = self.values(node)
        return values if values <= PLATFORM else set()

    def is_role(self, node: ast.AST) -> bool:
        def leaf(item: ast.AST) -> bool:
            if isinstance(item, ast.Call):
                return self.original(item.func) == "service_role" or _is_role_name(str(_getattr_name(item)))
            return _is_role_name(_last_name(item)) or (isinstance(item, ast.Name) and item.id in self.roles)

        return _reaches(node, leaf)

    def is_context(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr in CONTEXT_NAMES
        return isinstance(node, ast.Name) and node.id in self.contexts

    def is_own_tenant(self, node: ast.AST) -> bool:
        def leaf(item: ast.AST) -> bool:
            if isinstance(item, ast.Call):
                return _getattr_name(item) == "tenant_id" and self.is_context(item.args[0])
            if isinstance(item, ast.Attribute):
                return item.attr == "tenant_id" and self.is_context(item.value)
            return isinstance(item, ast.Name) and item.id in self.tenants

        return _reaches(node, leaf)

    def comparison_kinds(self, node: ast.Compare) -> set[str]:
        kinds: set[str] = set()
        operands = [node.left, *node.comparators]
        for left, op, right in zip(operands, node.ops, operands[1:]):
            if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
                continue
            for one, other in ((left, right), (right, left)):
                # Both roles in one collection is already a finding of kind LITERAL.
                if self.is_role(one) and len(self.platform_values(other)) == 1:
                    kinds.add(COMPARISON)
                if self.is_own_tenant(one):
                    kinds.add(TENANT_COMPARISON)
            looked_up = right.args[0] if isinstance(right, ast.Call) and len(right.args) == 1 else right
            if self.is_role(left) and self.original(looked_up) in ROLE_CLASSES:
                kinds.add(ROLE_CLASS)
        return kinds

    def match_kinds(self, node: ast.Match) -> list[str]:
        """``match x.role: case "admin"``: one finding for each case that accepts platform roles only."""

        def accepted(pattern: ast.pattern) -> set[str | None]:
            if isinstance(pattern, ast.MatchOr):
                return {value for option in pattern.patterns for value in accepted(option)}
            if isinstance(pattern, ast.MatchAs) and pattern.pattern is not None:
                return accepted(pattern.pattern)
            return self.values(pattern.value) if isinstance(pattern, ast.MatchValue) else {None}

        if not self.is_role(node.subject):
            return []
        values = [accepted(case.pattern) for case in node.cases]
        return [LITERAL if found == PLATFORM else COMPARISON for found in values if found <= PLATFORM]


def find_copies(source: str) -> list[tuple[str, str]]:
    """``(qualified function name, kind)`` for every occurrence in ``source``, sorted."""
    found: list[tuple[str, str]] = []

    def visit(node: ast.AST, where: tuple[str, ...], names: _Names) -> None:
        if isinstance(node, (*FUNCTIONS, ast.ClassDef)):
            where = (*where, node.name)
        if isinstance(node, FUNCTIONS):
            names = names.inside(node)
        place = ".".join(where) or "<module>"
        if isinstance(node, COLLECTIONS) and names.platform_values(node) == PLATFORM:
            found.append((place, LITERAL))
        elif isinstance(node, ast.Compare):
            found.extend((place, kind) for kind in names.comparison_kinds(node))
        elif isinstance(node, ast.Match):
            found.extend((place, kind) for kind in names.match_kinds(node))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in TENANT_CODES:
            found.append((place, TENANT_CHECK))
        skipped = None
        if isinstance(node, ast.Call) and _last_name(node.func) == "require_tenant_scope":
            skipped = next((keyword for keyword in node.keywords if keyword.arg == "code"), None)
        for child in ast.iter_child_nodes(node):
            if child is not skipped:
                visit(child, where, names)

    tree = ast.parse(source)
    visit(tree, (), _Names.of_module(tree))
    return sorted(found)


def _in_scope(path: str) -> bool:
    return path in SCOPE_FILES or _is_endpoint(path)


def _is_endpoint(path: str) -> bool:
    return any(path.startswith(f"{folder}/") for folder in SCOPE_DIRS)


def _rows(path: str, source: str) -> list[tuple[str, str, str]]:
    return [(path, where, kind) for where, kind in find_copies(source) if _is_endpoint(path) or kind not in API_ONLY]


@pytest.fixture(scope="module")
def copies() -> list[tuple[str, str, str]]:
    """Every finding under app/, as ``(file, function, kind)``."""
    rows = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        rows.extend(_rows(name, path.read_text(encoding="utf-8")))
    return rows


def test_the_scope_of_the_contract_exists():
    """A renamed file or folder must not leave the contract unnoticed."""
    assert [name for name in SCOPE_FILES if not (ROOT / name).is_file()] == []
    for folder in SCOPE_DIRS:
        assert len(list((ROOT / folder).rglob("*.py"))) >= 18


def test_no_second_platform_or_tenant_decision(copies):
    found = [row for row in copies if _in_scope(row[0]) and row not in OTHER_TENANT_CHECKS]
    assert found == [], (
        "use is_platform_role() / is_platform() / service_role() / require_tenant_scope() of app.services.auth")


def test_other_tenant_checks_are_exactly_the_listed_ones(copies):
    """A list, not a set: a second check in a listed function fails too."""
    assert sorted(row for row in copies if row in OTHER_TENANT_CHECKS) == sorted(OTHER_TENANT_CHECKS)


def test_role_classes_and_tenant_columns_are_refused_in_endpoints_only():
    source = "def f(ctx, row):\n    return ctx.role in PLATFORM_ROLES or row.tenant_id != ctx.tenant_id"
    endpoint = "app/api/routers/x.py"
    assert _rows(endpoint, source) == [(endpoint, "f", ROLE_CLASS), (endpoint, "f", TENANT_COMPARISON)]
    assert _rows("app/services/retention.py", source) == []


def test_platform_roles_outside_the_scope_are_exactly_the_excluded_files(copies):
    assert {row[0] for row in copies if not _in_scope(row[0])} == set(OUT_OF_SCOPE)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ('def f(c):\n    return c.role in {"admin", "super_admin"}', [("f", LITERAL)]),
        ('ROLES = ("super_admin", "admin")', [("<module>", LITERAL)]),
        ('ROLES = frozenset(["admin", "super_admin"])', [("<module>", LITERAL)]),
        ('def f(c):\n    require_role(c, *["admin", "super_admin"])', [("f", LITERAL)]),
        ('def f(c):\n    return c.role == "admin"', [("f", COMPARISON)]),
        ('async def f(c):\n    return "super_admin" != c.role', [("f", COMPARISON)]),
        ('def f(actor_role):\n    return actor_role != "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return c.actor_role == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    role = c.role\n    return role == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return c.role in ("admin",)', [("f", COMPARISON)]),
        ('def f(c):\n    return c.role not in frozenset({"super_admin"})', [("f", COMPARISON)]),
        ('def f(c):\n    return "admin" in (c.role,)', [("f", COMPARISON)]),
        ('def f(c):\n    return (c.role or "").lower() == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return str(c.role) == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return c.role == "admin" or c.role == "super_admin"', [("f", COMPARISON), ("f", COMPARISON)]),
        ('class A:\n    def f(self):\n        def g():\n            return self.role == "admin"', [("A.f.g", COMPARISON)]),
        ('def f():\n    raise auth_error(403, "tenant_mismatch", "x")', [("f", TENANT_CHECK)]),
        ('def f():\n    raise HTTPException(403, detail={"code": "tenant_mismatch"})', [("f", TENANT_CHECK)]),
        ('def f(c, t):\n    return other(c, t, code="tenant_mismatch")', [("f", TENANT_CHECK)]),
        ('def f():\n    raise auth_error(403, "cross_tenant_denied", "x")', [("f", TENANT_CHECK)]),
        ('def f(c, t):\n    return other(c, t, code="cross_tenant_denied")', [("f", TENANT_CHECK)]),
        ('def f(c):\n    match c.role:\n        case "admin":\n            return 1', [("f", COMPARISON)]),
        ('def f(c):\n    match (c.role or ""):\n        case "viewer":\n            return 0\n        case "super_admin" as r:\n'
         '            return r', [("f", COMPARISON)]),
        ('def f(role):\n    match role:\n        case "admin" | "super_admin":\n            return 1', [("f", LITERAL)]),
        # service_role()
        ('def f(c):\n    return service_role(c) == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return "admin" != auth.service_role(c)', [("f", COMPARISON)]),
        ('from app.services.auth import service_role as sr\ndef f(c):\n    return sr(c) == "admin"', [("f", COMPARISON)]),
        # names ending in _role, aliases
        ('def f(caller_role):\n    return caller_role == "admin"', [("f", COMPARISON)]),
        ('def f(x):\n    return x.requester_role in ("super_admin",)', [("f", COMPARISON)]),
        ('def f(c):\n    r = c.role\n    return r == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    r = c.role or ""\n    s: str = r.lower()\n    return s != "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    r, t = c.role, 1\n    return r == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return (r := c.role) == "viewer" or r == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    r = c.role\n    def g():\n        return r == "admin"\n    return g', [("f.g", COMPARISON)]),
        ('def f(c):\n    r = service_role(c)\n    return r == "admin"', [("f", COMPARISON)]),
        # constants
        ('ADMIN = "admin"\ndef f(c):\n    return c.role == ADMIN', [("f", COMPARISON)]),
        ('ONLY: tuple[str, ...] = ("admin",)\ndef f(c):\n    return c.role in ONLY', [("f", COMPARISON)]),
        ('A = "admin"\nS = "super_admin"\ndef f(c):\n    return c.role in {A, S}', [("f", LITERAL)]),
        ('from app.services.access.permissions import ADMIN as BOSS\ndef f(c):\n    return c.role == BOSS', [("f", COMPARISON)]),
        ('def f(c):\n    return c.role == permissions.ADMIN', [("f", COMPARISON)]),
        # getattr, conditional expression
        ('def f(c):\n    return getattr(c, "role", "") == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    return (c.role if c.enabled else "admin") == "admin"', [("f", COMPARISON)]),
        ('def f(c):\n    r = "admin" if not c.enabled else c.role\n    return r != "admin"', [("f", COMPARISON)]),
        # role classes
        ('def f(c):\n    return c.role in PLATFORM_ROLES', [("f", ROLE_CLASS)]),
        ('def f(c):\n    return c.role not in auth.TENANT_DELEGABLE_ROLES', [("f", ROLE_CLASS)]),
        ('def f(c):\n    return c.role in set(PLATFORM_ROLES)', [("f", ROLE_CLASS)]),
        ('from app.services.auth import PLATFORM_ROLES as P\ndef f(c):\n    r = c.role\n    return r in P', [("f", ROLE_CLASS)]),
        # the caller's own tenant
        ('def f(run, auth_context):\n    return run.tenant_id != auth_context.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    return (ctx.tenant_id or "default") == run.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, who: AuthContext):\n    return run.tenant_id == who.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, who: "AuthContext | None"):\n    return run.tenant_id == who.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    own = ctx.tenant_id or "default"\n    return run.tenant_id != own', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    c = ctx\n    return run.tenant_id != c.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    return run.tenant_id not in (None, ctx.tenant_id)', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    return getattr(ctx, "tenant_id", None) == run.tenant_id', [("f", TENANT_COMPARISON)]),
        ('def f(run, ctx):\n    return run.tenant_id == (ctx.tenant_id if ctx.enabled else None)', [("f", TENANT_COMPARISON)]),
    ],
)
def test_the_checker_finds(source, expected):
    assert find_copies(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        'require_role(c, "admin")',
        'READ_ROLES = ("operator", "admin")',
        'ROLES = {"admin", "super_admin", "finops_admin"}',
        'ROLES = {"admin", "super_admin", OTHER}',
        'ok = c.role in {"admin", "super_admin", "finops_admin"}',
        'ok = c.role in ("admin", "tenant_admin")',
        'ok = c.role == "tenant_admin"',
        'ok = c.name == "admin"',
        'ok = "admin" in roles',
        'ok = "admin" in PERMISSIONS[c.role]',
        'role = "admin"',
        'ok = is_platform_role(c.role)',
        'scope = require_tenant_scope(c, t, platform_may_cross=False, code="tenant_mismatch")',
        'scope = auth.require_tenant_scope(c, t, platform_may_cross=True, code="tenant_mismatch")',
        'scope = require_tenant_scope(c, t, platform_may_cross=True, code="cross_tenant_denied")',
        '"""c.role == "admin" answers tenant_mismatch"""',
        'match c.role:\n    case "tenant_admin":\n        ok = 1\n    case _:\n        ok = 0',
        'match c.role:\n    case "admin" | "tenant_admin":\n        ok = 1',
        'match c.name:\n    case "admin":\n        ok = 1',
        "EMPTY = ()",
        # service_role(), names ending in _role, aliases
        'ok = service_role(c) == "tenant_admin"',
        'hold = create(actor_role=service_role(c))',
        'def f(caller_role):\n    return caller_role == "reviewer"',
        'def f(roles):\n    return roles == "admin"',
        'def f(c):\n    r = c.name\n    return r == "admin"',
        'def f(c):\n    r = c.role\n    return r == "viewer"',
        'def f(c):\n    r = c.role\n    return r\ndef g(r):\n    return r == "admin"',
        'def f(c):\n    r = c.role\n    def g(r):\n        return r == "admin"\n    return g',
        # constants
        'ADMIN = "admin"\nok = c.name == ADMIN',
        'REVIEWER = "reviewer"\nok = c.role == REVIEWER',
        'WRITERS = ("admin", "tenant_admin")\nok = c.role in WRITERS',
        'from app.services.access.permissions import TENANT_ADMIN\nok = c.role == TENANT_ADMIN',
        # getattr, conditional expression
        'ok = getattr(c, "name", "") == "admin"',
        'ok = getattr(c, "role", "") == "viewer"',
        'ok = (c.role if c.enabled else "viewer") == "viewer"',
        'ok = (1 if c.role else 2) == "admin"',
        # role classes
        'ok = c.role in API_KEY_ROLES',
        'ok = c.name in PLATFORM_ROLES',
        'require_role(c, *PLATFORM_ROLES)',
        # tenants
        'def f(run, ctx):\n    own = require_tenant_scope(ctx, None, platform_may_cross=False, code="tenant_mismatch")\n'
        '    return run.tenant_id == own',
        'def f(run, ctx):\n    return _query_tenant(run.tenant_id, ctx)',
        'def f(run, other):\n    return run.tenant_id == other.tenant_id',
        'def f(ctx):\n    return ctx.key_id == "legacy"',
        'def f(ctx):\n    return f"tenant:{ctx.tenant_id or 1}"',
        'def f(ctx):\n    return ctx.tenant_id is None',
    ],
)
def test_the_checker_leaves_alone(source):
    assert find_copies(source) == []
