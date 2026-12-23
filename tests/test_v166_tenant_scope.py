"""v1.6.6 P1a: role classes and the single platform / tenant decision point in ``app/services/auth.py`` (D1, D2, D3),
and the AST contract that refuses a second copy of either."""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.common import _query_tenant
from app.services import auth
from app.services.auth import AuthContext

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


def _outcome(call) -> tuple:
    try:
        return ("ok", call())
    except HTTPException as error:
        return ("error", error.status_code, error.detail)


@pytest.mark.parametrize("target", [None, "", OWN, OTHER, "default"])
@pytest.mark.parametrize("tenant_id", [OWN, None])
@pytest.mark.parametrize("role", auth.API_KEY_ROLES)
def test_non_crossing_scope_answers_like_query_tenant(role, tenant_id, target):
    """D3 (a): ``_query_tenant`` is ``platform_may_cross=False, code="tenant_mismatch"``, for admin keys too."""
    for context in (_ctx(role, tenant_id), AuthContext(enabled=False, tenant_id=tenant_id, role=role)):
        new = _outcome(lambda: auth.require_tenant_scope(context, target, platform_may_cross=False, code="tenant_mismatch"))
        assert new == _outcome(lambda: _query_tenant(target, context))


# --- D1: no second copy (AST contract) ------------------------------------------------------------------------------

LITERAL = "platform_role_literal"  # (a) a set / tuple / list that is exactly {"admin", "super_admin"}
COMPARISON = "platform_role_comparison"  # (b) a role compared with "admin" / "super_admin"
TENANT_CHECK = "tenant_check"  # answers ``tenant_mismatch`` without require_tenant_scope()

SCOPE_DIRS = ("app/api",)
SCOPE_FILES = (
    "app/services/change_requests.py",
    "app/services/retention.py",
    "app/services/api_key_provenance.py",  # D1: imports PLATFORM_ROLES instead of keeping its own
)

# Files under app/ outside the scope of D1 that name platform roles -> reason. Exact: a new or a stale file fails.
OUT_OF_SCOPE: dict[str, str] = {
    "app/services/auth.py": "the one place that defines the platform roles and decides on them",
    "app/services/operations.py": "counts Dashboard accounts (DashboardUser.role), which are not API key roles",
}

# Today's second copies: (file, function, kind), one row per occurrence. P1a.2 replaces them and empties this list.
KNOWN_DUPLICATES: tuple[tuple[str, str, str], ...] = (
    ("app/api/common.py", "_query_tenant", TENANT_CHECK),
    ("app/api/routers/benchmark.py", "_is_admin", LITERAL),
    ("app/api/routers/change_requests.py", "_platform", LITERAL),
    ("app/api/routers/change_requests.py", "api_requester", COMPARISON),
    ("app/api/routers/change_requests.py", "list_change_requests", TENANT_CHECK),
    ("app/api/routers/evaluations.py", "_scoped_tenant", TENANT_CHECK),
    ("app/api/routers/retention.py", "hold_actor_role", COMPARISON),
    ("app/api/routers/tenants.py", "get_tenants", COMPARISON),
    ("app/services/api_key_provenance.py", "<module>", LITERAL),
    ("app/services/change_requests.py", "_prepare_hold_release", COMPARISON),
    ("app/services/retention.py", "release_hold", COMPARISON),
)

# ``tenant_mismatch`` answers that are not a copy of the query check -> reason. Exact, like OUT_OF_SCOPE.
OTHER_TENANT_CHECKS: dict[tuple[str, str], str] = {
    ("app/api/routes.py", "_request_with_tenant"): "checks the tenant in the request body, with its own error text, and "
    "fills in the default tenant when authentication is off",
}

ROLE_NAMES = {"role", "actor_role"}
COLLECTIONS = (ast.Set, ast.Tuple, ast.List)


def _platform_literals(node: ast.AST) -> set[str]:
    """The platform roles a literal names, or nothing when it is not made of platform roles only."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and len(node.args) == 1:
        node = node.args[0]  # frozenset({...}), set((...)), tuple([...])
    items = node.elts if isinstance(node, COLLECTIONS) else [node]
    values = {item.value if isinstance(item, ast.Constant) and isinstance(item.value, str) else None for item in items}
    return values if values and values <= PLATFORM else set()


def _is_role(node: ast.AST) -> bool:
    """``x.role``, ``actor_role`` and thin wrappers: ``(x.role or "")``, ``x.role.lower()``, ``str(x.role)``, ``{x.role}``."""
    if isinstance(node, ast.Attribute):
        return node.attr in ROLE_NAMES
    if isinstance(node, ast.Name):
        return node.id in ROLE_NAMES
    if isinstance(node, ast.BoolOp):
        return any(_is_role(value) for value in node.values)
    if isinstance(node, COLLECTIONS):
        return any(_is_role(item) for item in node.elts)
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute):
            return _is_role(node.func.value)
        return isinstance(node.func, ast.Name) and node.func.id == "str" and any(_is_role(arg) for arg in node.args)
    return False


def _compares_role(node: ast.Compare) -> bool:
    operands = [node.left, *node.comparators]
    for left, op, right in zip(operands, node.ops, operands[1:]):
        if not isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn)):
            continue
        for role, literal in ((left, right), (right, left)):
            # Both roles in one collection is already a finding of kind LITERAL.
            if _is_role(role) and len(_platform_literals(literal)) == 1:
                return True
    return False


def find_copies(source: str) -> list[tuple[str, str]]:
    """``(qualified function name, kind)`` for every occurrence in ``source``, sorted."""
    found: list[tuple[str, str]] = []

    def visit(node: ast.AST, where: tuple[str, ...]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            where = (*where, node.name)
        place = ".".join(where) or "<module>"
        if isinstance(node, COLLECTIONS) and _platform_literals(node) == PLATFORM:
            found.append((place, LITERAL))
        elif isinstance(node, ast.Compare) and _compares_role(node):
            found.append((place, COMPARISON))
        elif isinstance(node, ast.Constant) and node.value == "tenant_mismatch":
            found.append((place, TENANT_CHECK))
        skipped = None
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "require_tenant_scope":
            skipped = next((keyword for keyword in node.keywords if keyword.arg == "code"), None)
        for child in ast.iter_child_nodes(node):
            if child is not skipped:
                visit(child, where)

    visit(ast.parse(source), ())
    return sorted(found)


def _in_scope(path: str) -> bool:
    return path in SCOPE_FILES or any(path.startswith(f"{folder}/") for folder in SCOPE_DIRS)


@pytest.fixture(scope="module")
def copies() -> list[tuple[str, str, str]]:
    """Every finding under app/, as ``(file, function, kind)``."""
    rows = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        rows.extend((name, where, kind) for where, kind in find_copies(path.read_text(encoding="utf-8")))
    return rows


def test_the_scope_of_the_contract_exists():
    """A renamed file or folder must not leave the contract unnoticed."""
    assert [name for name in SCOPE_FILES if not (ROOT / name).is_file()] == []
    for folder in SCOPE_DIRS:
        assert len(list((ROOT / folder).rglob("*.py"))) >= 18


def test_no_second_platform_or_tenant_decision(copies):
    found = [row for row in copies if _in_scope(row[0]) and (row[0], row[1]) not in OTHER_TENANT_CHECKS]
    assert sorted(found) == sorted(KNOWN_DUPLICATES), (
        "use is_platform_role() / is_platform() / service_role() / require_tenant_scope() of app.services.auth")


def test_other_tenant_mismatch_answers_are_exactly_the_listed_ones(copies):
    listed = [row for row in copies if (row[0], row[1]) in OTHER_TENANT_CHECKS]
    assert listed == [(path, where, TENANT_CHECK) for path, where in sorted(OTHER_TENANT_CHECKS)]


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
        'ok = c.role in PLATFORM_ROLES',
        'ok = c.name == "admin"',
        'ok = "admin" in roles',
        'ok = "admin" in PERMISSIONS[c.role]',
        'role = "admin"',
        'ok = is_platform_role(c.role)',
        'scope = require_tenant_scope(c, t, platform_may_cross=False, code="tenant_mismatch")',
        'scope = auth.require_tenant_scope(c, t, platform_may_cross=True, code="tenant_mismatch")',
        '"""c.role == "admin" answers tenant_mismatch"""',
        "EMPTY = ()",
    ],
)
def test_the_checker_leaves_alone(source):
    assert find_copies(source) == []
