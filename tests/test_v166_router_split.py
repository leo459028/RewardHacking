"""v1.6.6 D4a: approval, run, worker DLQ and monitoring endpoints moved out of the frozen ``app/api/routes.py``.

The move is pure: the same (method, path) pairs, the same ``agent`` tag, served by the domain routers. The complete
``/v1`` route set and the role checks are covered by ``test_v166_scope_contract``, the response shapes by the OpenAPI
baseline of ``test_v160_modularization``.
"""

from __future__ import annotations

import ast
from pathlib import Path

from app.main import app
from tests.openapi_contract import iter_routes
from tests.test_v166_scope_contract import ADDED_ENDPOINTS

ROOT = Path(__file__).resolve().parents[1]

# (method, path) -> (router module, handler name)
MOVED = {
    ("GET", "/v1/approvals"): ("approvals", "get_approvals"),
    ("POST", "/v1/approvals/{run_id}/decision"): ("approvals", "decide_approval"),
    ("POST", "/v1/approvals/expire-stale"): ("approvals", "post_expire_stale_approvals"),
    ("GET", "/v1/worker/dlq"): ("worker", "get_worker_dlq"),
    ("POST", "/v1/worker/dlq/{run_id}/requeue"): ("worker", "post_worker_dlq_requeue"),
    ("POST", "/v1/worker/dlq/{run_id}/resolve"): ("worker", "post_worker_dlq_resolve"),
    ("GET", "/v1/runs"): ("runs", "get_runs"),
    ("GET", "/v1/runs/{run_id}"): ("runs", "get_run_by_id"),
    ("GET", "/v1/runs/{run_id}/execution-plan"): ("runs", "get_run_execution_plan"),
    ("GET", "/v1/runs/{run_id}/trace"): ("runs", "get_run_trace"),
    ("GET", "/v1/runs/{run_id}/replay-bundle"): ("runs", "get_run_replay_bundle"),
    ("GET", "/v1/runs/{run_id}/checkpoints"): ("runs", "get_run_checkpoints"),
    ("POST", "/v1/runs/{run_id}/resume"): ("runs", "post_run_resume"),
    ("GET", "/v1/runs/{run_id}/worker-attempts"): ("runs", "get_run_worker_attempts"),
    ("GET", "/v1/runs/{run_id}/tool-executions"): ("runs", "get_run_tool_executions"),
    ("GET", "/v1/metrics"): ("monitoring", "metrics"),
    ("GET", "/v1/dashboard/summary"): ("monitoring", "get_dashboard_summary"),
}
MOVED_HELPERS = {"_execution_plan_record", "_execution_plan_step_record", "_checkpoint_record"}


def _registered() -> list[tuple[str, str, str, str]]:
    """(method, path, module, handler) of every registered route, duplicates included."""
    return [
        (method, route.path, route.endpoint.__module__, route.endpoint.__name__)
        for route in iter_routes(app.routes)
        for method in sorted(getattr(route, "methods", None) or [])
    ]


def _defined(path: str) -> set[str]:
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
    return {node.name for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def test_each_moved_endpoint_is_registered_once_by_its_domain_router():
    assert len(MOVED) == 17
    served = sorted(row for row in _registered() if (row[0], row[1]) in MOVED)
    assert served == sorted(
        (method, path, f"app.api.routers.{module}", name) for (method, path), (module, name) in MOVED.items()
    )


def test_the_new_routers_serve_nothing_else():
    modules = {f"app.api.routers.{module}" for module, _ in MOVED.values()}
    assert {(method, path) for method, path, module, _ in _registered() if module in modules} == set(MOVED)


def test_the_number_of_v1_endpoints_is_unchanged():
    keys = [(method, path) for method, path, _, _ in _registered() if path.startswith("/v1/")]
    assert len(keys) == len(set(keys))
    assert ADDED_ENDPOINTS <= set(keys) and len(set(keys) - ADDED_ENDPOINTS) == 162  # later endpoints are listed by name


def test_moved_functions_left_the_frozen_routes_module():
    names = {name for _, name in MOVED.values()} | MOVED_HELPERS
    assert _defined("app/api/routes.py") & names == set()
    assert MOVED_HELPERS <= _defined("app/api/routers/runs.py")
    source = (ROOT / "app/api/routes.py").read_text(encoding="utf-8")
    assert len(source.splitlines()) < 1050  # 1379 before the move


def test_moved_endpoints_keep_the_agent_tag():
    paths = app.openapi()["paths"]
    assert {key: paths[key[1]][key[0].lower()]["tags"] for key in MOVED} == {key: ["agent"] for key in MOVED}
