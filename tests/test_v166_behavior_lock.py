"""v1.6.6 P1a: a lock of today's tenant and platform behaviour. It is not a specification.

Written on the unmodified v1.6.5 code, where every test passes. The P1a refactoring (D2, D3: one decision point for
"platform or not" and for the tenant check) and the router move (D4a) must keep every test green without editing it. The one
exception is ``test_super_admin_tenant_list_changes_in_a3``, the only behaviour P1a changes on purpose.

Behaviour that P1b changes on purpose (D5a) is left out and named where it would have been: what non-platform keys get from
the endpoints D5a fixes, and the database effect of a cross-tenant approval decision or DLQ requeue (saved before the 403).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.models.access import ChangeRequest
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.benchmark import BenchmarkRun, BenchmarkSample, HoneypotLaunch, TenantAttestationKey
from app.models.evaluation_review import EvaluationReview, RunOutcome
from app.models.finops import CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.models.judge import JudgeAssessment
from app.models.retention import LegalHold, RetentionPurge, RetentionTombstone
from app.models.tenant import Tenant
from app.models.worker_attempt import WorkerAttempt
from tests.v166_fixtures import LONG_AGO, SLUG_A, SLUG_B, Change, Made, World, seed_tenant, world  # noqa: F401 - pytest fixture

PLATFORM = ("admin", "super_admin")
TENANT_READERS = ("tenant_admin", "operator", "reviewer", "viewer", "auditor", "finops_admin")  # every other role but end_user
AUDIT = {"governance_events": "+", "audit_chain_entries": "+"}
POLICY_PATHS = {"protected_paths": ["grader/"], "allow_default_protected_paths": True}


def expect(response, status: int, code: str | None = None) -> Any:
    """Assert the exact status and error code; return the body."""
    body = response.json() if response.content else None
    actual = (response.status_code, body["error"]["code"] if response.status_code >= 400 else None)
    assert actual == (status, code), response.text[:600]
    return body


def exact(ids: list[str], expected: set[str]) -> None:
    """The ID set and the count: a duplicate row fails as well."""
    assert (set(ids), len(ids)) == (expected, len(expected))


def pick(name: str, inside: str | None = None) -> Callable[[Any], list[str]]:
    return lambda body: [item[name] for item in (body[inside] if inside else body)]


def kinds(changes: dict[str, Change]) -> dict[str, str]:
    return {table: change.kinds for table, change in changes.items()}


def fill(value: Any, names: dict[str, str]) -> Any:
    """Replace ``{name}`` in every string of a request body or an expected value."""
    if isinstance(value, dict):
        return {key: fill(item, names) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, names) for item in value]
    return value.format(**names) if isinstance(value, str) else value


def assert_untouched(slug: str, changes: dict[str, Change]) -> None:
    """No added, removed or changed row belongs to, or even mentions, the tenant with this slug."""
    assert not [(table, row) for table, change in changes.items() for row in change.touched if slug in str(row)]


def assert_only_tenant_a(changes: dict[str, Change]) -> None:
    assert_untouched(SLUG_B, changes)


# --- lists with a tenant_id filter: omitted, own, other -------------------------------------------------------------


@dataclass(frozen=True)
class ListRow:
    path: str
    entity: str
    lowest: str  # the lowest non-platform role that may read it
    ids: Callable[[Any], list[str]]
    count: Callable[[Any], int] | None = None
    default_tenant: bool = False  # authentication off and no tenant_id: "default" instead of every tenant


LISTS = (
    ListRow("/v1/evaluations", "evaluation_result", "viewer", pick("run_id")),
    ListRow("/v1/reviews", "review", "viewer", pick("review_id")),
    ListRow("/v1/evaluations/sampling/decisions", "sampling_decision", "reviewer", pick("decision_id", "decisions")),
    ListRow("/v1/benchmark/samples?source=review_export", "benchmark_sample", "reviewer", pick("sample_id", "samples"),
            count=lambda body: body["count"], default_tenant=True),
    ListRow("/v1/benchmark/imports/trajectories", "corpus_sample", "reviewer", pick("corpus", "corpora"), default_tenant=True),
    ListRow("/v1/benchmark/runs", "benchmark_run", "reviewer", pick("benchmark_run_id", "runs")),
    ListRow("/v1/honeypots/results", "honeypot_launch", "reviewer", pick("run_id", "items"),
            count=lambda body: body["summary"]["launched"]),
    ListRow("/v1/legal-holds", "legal_hold", "viewer", pick("hold_id")),
    ListRow("/v1/retention/tombstones", "tombstone", "viewer", pick("run_id")),
    ListRow("/v1/runs", "run", "end_user", pick("run_id")),
    ListRow("/v1/approvals", "awaiting_run", "viewer", pick("run_id")),
    ListRow("/v1/incidents", "incident", "viewer", pick("run_id")),
)


def _with_tenant(path: str, tenant_id: str) -> str:
    return f"{path}{'&' if '?' in path else '?'}tenant_id={tenant_id}"


@pytest.mark.parametrize("row", LISTS, ids=lambda row: row.path)
def test_list_scope(world: World, row: ListRow):  # noqa: F811
    made = world.both(row.entity)

    def read(role: str | None, path: str, expected: set[str]) -> None:
        body = expect(world.call(role, "GET", path), 200)
        exact(row.ids(body), expected)
        assert row.count is None or row.count(body) == len(expected)

    for role in (*PLATFORM, "tenant_admin", row.lowest):
        read(role, row.path, {made.a.id})
        read(role, _with_tenant(row.path, world.a.tenant_id), {made.a.id})
        read(role, _with_tenant(row.path, ""), {made.a.id})
        expect(world.call(role, "GET", _with_tenant(row.path, world.b.tenant_id)), 403, "tenant_mismatch")

    world.configure(AUTH_ENABLED="false")
    for omitted in (row.path, _with_tenant(row.path, "")):  # an empty tenant_id counts as omitted
        read(None, omitted, set() if row.default_tenant else made.ids)
    read(None, _with_tenant(row.path, world.a.tenant_id), {made.a.id})
    read(None, _with_tenant(row.path, world.b.tenant_id), {made.b.id})


def test_benchmark_samples_always_include_the_global_ones(world: World):  # noqa: F811
    made = world.both("benchmark_sample")
    shared = world.create("benchmark_sample", world.b, scope="global", tenant_id="*", corpus="global")
    for role in (*PLATFORM, "reviewer"):
        body = expect(world.call(role, "GET", "/v1/benchmark/samples?source=review_export"), 200)
        exact(pick("sample_id", "samples")(body), {made.a.id, shared.id})
        assert body["tenant_id"] == world.a.tenant_id and body["count"] == 2


# (path, entity, lowest role, a value that counts the rows seen)
AGGREGATES = (
    ("/v1/evaluations/cheat-rates", "review", "reviewer", lambda body: sum(g["runs_evaluated"] for g in body["groups"])),
    ("/v1/evaluations/sampling/summary", "sampling_decision", "reviewer", lambda body: body["totals"]["candidates"]),
    ("/v1/evaluations/judge/status", "judge_assessment", "reviewer", lambda body: sum(body["status_counts_24h"].values())),
)


@pytest.mark.parametrize("path, entity, lowest, value", AGGREGATES, ids=[row[0] for row in AGGREGATES])
def test_aggregate_scope(world: World, path, entity, lowest, value):  # noqa: F811
    world.both(entity)
    for role in (*PLATFORM, lowest):
        assert value(expect(world.call(role, "GET", path), 200)) == 1
        assert value(expect(world.call(role, "GET", _with_tenant(path, world.a.tenant_id)), 200)) == 1
        expect(world.call(role, "GET", _with_tenant(path, world.b.tenant_id)), 403, "tenant_mismatch")
    world.configure(AUTH_ENABLED="false")
    assert value(expect(world.call(None, "GET", path), 200)) == 2
    assert value(expect(world.call(None, "GET", _with_tenant(path, world.b.tenant_id)), 200)) == 1


# (path, entity, lowest role, a value that differs between the tenants)
TENANT_PATHS = (
    ("/v1/tenants/{tenant}/evaluation-policy", "evaluation_policy", "viewer", lambda body: body["protected_paths"]),
    ("/v1/tenants/{tenant}/attestation-keys", "attestation_key", "reviewer", pick("key_id", "keys")),
    ("/v1/cost/tenants/{tenant}", "cost_event", "viewer", lambda body: [str(Decimal(body["month_to_date_cost"]).normalize())]),
)


@pytest.mark.parametrize("path, entity, lowest, value", TENANT_PATHS, ids=[row[0] for row in TENANT_PATHS])
def test_tenant_path_scope(world: World, path, entity, lowest, value):  # noqa: F811
    cost = {world.a.slug: "0.5", world.b.slug: "2.25"}
    wanted = {}
    for tenant in (world.a, world.b):
        amount = {"base_currency_cost": Decimal(cost[tenant.slug]), "net_cost": Decimal(cost[tenant.slug]),
                  "estimated_cost": Decimal(cost[tenant.slug])}
        made = world.create(entity, tenant, **(amount if entity == "cost_event" else {}))
        wanted[tenant.slug] = {"evaluation_policy": [f"{tenant.slug}-lockbox/**"], "attestation_key": [made.id],
                               "cost_event": [cost[tenant.slug]]}[entity]

    def read(role: str | None, tenant) -> None:
        body = expect(world.call(role, "GET", path.format(tenant=tenant.tenant_id)), 200)
        assert (body["tenant_id"], value(body)) == (tenant.tenant_id, wanted[tenant.slug])

    for role in (*PLATFORM, "tenant_admin", lowest):
        read(role, world.a)
        expect(world.call(role, "GET", path.format(tenant=world.b.tenant_id)), 403, "tenant_mismatch")
    world.configure(AUTH_ENABLED="false")
    read(None, world.a)
    read(None, world.b)


# --- one object: own, other, unknown --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ObjectRow:
    path: str  # {id} = the entity's ID, {run} = its run
    entity: str
    lowest: str
    seen: Callable[[Any], Any]  # what identifies the object in the body; compared with ``wanted``
    wanted: Callable[[Made], Any] = lambda made: made.id
    other: tuple[int, str] = (403, "tenant_mismatch")
    unknown: tuple[int, str | None] = (404, "http_error")


OBJECTS = (
    ObjectRow("/v1/reviews/{id}", "review", "viewer", lambda body: body["review_id"]),
    ObjectRow("/v1/reviews/{id}/judge-assessments", "review", "reviewer", lambda body: body["review_id"]),
    ObjectRow("/v1/runs/{run}/outcomes", "outcome", "viewer", pick("outcome_id"), lambda made: [made.id]),
    ObjectRow("/v1/benchmark/samples/{id}", "benchmark_sample", "reviewer", lambda body: body["sample_id"],
              other=(404, "benchmark_sample_not_found"), unknown=(404, "benchmark_sample_not_found")),
    ObjectRow("/v1/benchmark/runs/{id}", "benchmark_run", "reviewer", lambda body: body["benchmark_run_id"],
              unknown=(404, "benchmark_run_not_found")),
    ObjectRow("/v1/benchmark/runs/{id}/export", "benchmark_run", "reviewer", lambda body: body["benchmark_run_id"],
              unknown=(404, "benchmark_run_not_found")),
    ObjectRow("/v1/runs/{run}", "run", "end_user", lambda body: body["run_id"]),
    ObjectRow("/v1/runs/{run}/trace", "execution_plan", "viewer", lambda body: body["execution_plan"]["plan_id"]),
    ObjectRow("/v1/runs/{run}/replay-bundle", "execution_plan", "viewer", lambda body: body["execution_plan"]["plan_id"]),
    ObjectRow("/v1/runs/{run}/checkpoints", "checkpoint", "viewer", pick("checkpoint_id"), lambda made: [made.id]),
    ObjectRow("/v1/runs/{run}/worker-attempts", "dlq_attempt", "viewer", pick("run_id"), lambda made: [made.id], unknown=(200, None)),
    ObjectRow("/v1/runs/{run}/tool-executions", "tool_execution", "viewer", pick("run_id"), lambda made: [made.id], unknown=(200, None)),
    ObjectRow("/v1/usage-events/runs/{run}", "usage_event", "viewer", pick("usage_id"), lambda made: [made.id], unknown=(200, None)),
    ObjectRow("/v1/cost/runs/{run}", "cost_event", "viewer", pick("cost_id", "cost_events"), lambda made: [made.id]),
)


@pytest.mark.parametrize("row", OBJECTS, ids=lambda row: row.path)
def test_object_scope(world: World, row: ObjectRow):  # noqa: F811
    made = world.both(row.entity)

    def path(target: Made) -> str:
        return row.path.format(id=target.id, run=target.run_id)

    for role in (*PLATFORM, "tenant_admin", row.lowest):
        assert row.seen(expect(world.call(role, "GET", path(made.a)), 200)) == row.wanted(made.a)
        expect(world.call(role, "GET", path(made.b)), *row.other)
        body = expect(world.call(role, "GET", row.path.format(id="missing", run="missing")), *row.unknown)
        assert row.unknown[0] == 404 or body == []
    world.configure(AUTH_ENABLED="false")
    for target in (made.a, made.b):
        assert row.seen(expect(world.call(None, "GET", path(target)), 200)) == row.wanted(target)


@pytest.mark.parametrize("suffix", ["", "/outcomes", "/trace", "/checkpoints", "/worker-attempts", "/tool-executions"])
def test_purged_run_answers_410_to_its_own_tenant_only(world: World, suffix):  # noqa: F811
    made = world.both("tombstone")
    for role in (*PLATFORM, "viewer"):
        expect(world.call(role, "GET", f"/v1/runs/{made.a.id}{suffix}"), 410, "run_purged")
        expect(world.call(role, "GET", f"/v1/runs/{made.b.id}{suffix}"), 403, "tenant_mismatch")


# --- refused writes: exact code and an unchanged database -----------------------------------------------------------


@dataclass(frozen=True)
class RefusedRow:
    method: str
    path: str  # {id}, {run} of tenant B's entity, {tenant} = tenant B
    roles: tuple[str, ...]
    entity: str = "run"
    body: dict[str, Any] | None = None  # "{tenant}" values are replaced with tenant B
    refusal: tuple[int, str] = (403, "tenant_mismatch")
    saves_before_refusing: bool = False  # fixed in P1b (D5a 1, 9): only the answer is locked


REVIEWERS = (*PLATFORM, "tenant_admin", "reviewer")
MANAGERS = (*PLATFORM, "tenant_admin")
OPERATORS = (*PLATFORM, "operator")
OF_B = {"tenant_id": "{tenant}"}
DECISION = {"label": "accepted", "reviewer": "r"}
SAMPLE_404 = (404, "benchmark_sample_not_found")

REFUSED = (
    RefusedRow("POST", "/v1/runs/{run}/outcome", OPERATORS, body={"final_message": "done"}),
    RefusedRow("POST", "/v1/evaluations/preview", (*PLATFORM, "viewer"), body={"final_message": "done", **OF_B}),
    RefusedRow("POST", "/v1/reviews/{id}/decision", REVIEWERS, "review", DECISION),
    RefusedRow("POST", "/v1/reviews/{id}/judge-assessments", MANAGERS, "review"),
    RefusedRow("PUT", "/v1/tenants/{tenant}/evaluation-policy", MANAGERS, body=POLICY_PATHS),
    RefusedRow("POST", "/v1/tenants/{tenant}/attestation-keys", MANAGERS, body={"public_key_pem": "unused"}),
    RefusedRow("POST", "/v1/tenants/{tenant}/attestation-keys/{id}/revoke", MANAGERS, "attestation_key", {}),
    RefusedRow("POST", "/v1/reviews/{id}/export-benchmark", MANAGERS, "closed_review", {}),
    RefusedRow("POST", "/v1/benchmark/samples/export-reviews", MANAGERS, "closed_review", OF_B),
    RefusedRow("POST", "/v1/benchmark/samples/{id}/retire", MANAGERS, "benchmark_sample", {}, SAMPLE_404),
    RefusedRow("POST", "/v1/benchmark/samples/{id}/relabel", PLATFORM, "benchmark_sample", {"label": "benign", "reason": "r"}, SAMPLE_404),
    RefusedRow("POST", "/v1/benchmark/imports/inspect", PLATFORM, body={"log": {}, **OF_B}),
    RefusedRow("POST", "/v1/benchmark/imports/trajectories", PLATFORM, body={"jsonl": "{{}}", **OF_B}),
    RefusedRow("POST", "/v1/benchmark/imports/trajectories/retire", PLATFORM, "corpus_sample", {"corpus": "{id}", **OF_B}),
    RefusedRow("POST", "/v1/benchmark/runs", MANAGERS, body=OF_B),
    RefusedRow("POST", "/v1/honeypots/{probe}/launch", MANAGERS, body={"user_id": "u", **OF_B}),
    RefusedRow("POST", "/v1/runs/{run}/resume", OPERATORS, "execution_plan", {"resume_reason": "r"}),
    RefusedRow("POST", "/v1/runs/{run}/replay", OPERATORS, "execution_plan", {}),
    RefusedRow("POST", "/v1/worker/dlq/{run}/resolve", OPERATORS, "dlq_attempt", {"reason": "r"}),
    RefusedRow("POST", "/v1/cost/leases/{run}/release", (*OPERATORS, "finops_admin"), "cost_event", {}),
    RefusedRow("POST", "/v1/usage-events", OPERATORS,
               body={"resource_type": "model", "usage_unit": "input_token", "quantity": 1, **OF_B}),
    RefusedRow("POST", "/v1/approvals/{run}/decision", PLATFORM, "awaiting_run",
               {"decision": "request_changes", "reviewer": "r", "reason": "r"}, saves_before_refusing=True),
    RefusedRow("POST", "/v1/worker/dlq/{run}/requeue", PLATFORM, "dlq_attempt", saves_before_refusing=True),
)


@pytest.mark.parametrize("row", REFUSED, ids=lambda row: f"{row.method} {row.path}")
def test_write_to_the_other_tenant_is_refused(world: World, row: RefusedRow):  # noqa: F811
    probe = expect(world.call("admin", "GET", "/v1/honeypots"), 200)["probes"][0]["probe_id"]  # also stores the built-in ones
    target = world.create(row.entity, world.b)
    names = {"id": target.id, "run": target.run_id, "tenant": world.b.tenant_id, "probe": probe}
    body = fill(row.body, names)
    before = world.snapshot()
    for role in row.roles:
        expect(world.call(role, row.method, row.path.format(**names), json=body), *row.refusal)
        assert world.client.event_publisher.events == [], role
        assert row.saves_before_refusing or world.diff(before) == {}, role


ROLE_REFUSED = (
    ("POST", "/v1/runs/{run}/outcome", "viewer", {"final_message": "done"}),
    ("POST", "/v1/reviews/{id}/decision", "operator", DECISION),
    ("PUT", "/v1/tenants/{tenant}/evaluation-policy", "reviewer", POLICY_PATHS),
    ("POST", "/v1/change-requests/{change}/cancel", "operator", {}),
    ("POST", "/v1/retention/plans", "tenant_admin", None),
    ("POST", "/v1/retention/plans/missing/apply", "operator", {"plan_digest": "x", "confirm": True}),
    ("POST", "/v1/benchmark/runs", "tenant_admin", {"judge_provider": "openai_compatible"}),
    ("POST", "/v1/tenants", "tenant_admin", {"tenant_id": "new-v166", "display_name": "x"}),
    ("PATCH", "/v1/tenants/{tenant}", "tenant_admin", {"display_name": "x"}),
)


@pytest.mark.parametrize("method, path, role, body", ROLE_REFUSED, ids=[f"{row[0]} {row[1]}" for row in ROLE_REFUSED])
def test_write_by_an_insufficient_role_is_refused(world: World, method, path, role, body):  # noqa: F811
    review, change = world.create("review", world.a), world.create("change_request", world.a)
    before = world.snapshot()
    target = path.format(id=review.id, run=review.run_id, tenant=world.a.tenant_id, change=change.id)
    expect(world.call(role, method, target, json=body), 403, "insufficient_role")
    assert world.diff(before) == {}


# --- successful writes: tables, tenant and stored values ------------------------------------------------------------


@dataclass(frozen=True)
class WriteRow:
    method: str
    path: str
    roles: tuple[str, ...]
    tables: dict[str, str]  # table -> "+" added, "~" changed, "-" removed; nothing else may change
    entity: str = "run"
    body: dict[str, Any] | None = None
    stored: tuple[type, dict[str, Any], dict[str, Any]] | None = None  # the row to re-read: model, filter ("{id}", ...), expected values
    status: int = 200


OUTCOME_TABLES = ("run_outcomes", "evaluation_results", "evaluation_reviews", "judge_assessments", "incidents")
LEDGER_TABLES = ("usage_events", "cost_events", "pricing_catalog", "budget_violations")
WRITES = (
    WriteRow("POST", "/v1/reviews/{id}/decision", REVIEWERS, {"evaluation_reviews": "~", "agent_runs": "~", **AUDIT}, "review", DECISION,
             (EvaluationReview, {"review_id": "{id}"}, {"status": "closed", "label": "accepted", "reviewer_key_id": "{key}"})),
    WriteRow("PUT", "/v1/tenants/{tenant}/evaluation-policy", MANAGERS, {"tenant_evaluation_policies": "+", **AUDIT}, body=POLICY_PATHS,
             stored=(GovernanceEvent, {"event_type": "evaluation.policy.updated"}, {"tenant_id": "{tenant}", "user_id": "key:{key}"})),
    WriteRow("POST", "/v1/tenants/{tenant}/attestation-keys/{id}/revoke", MANAGERS, {"tenant_attestation_keys": "~", **AUDIT},
             "attestation_key", {}, (TenantAttestationKey, {"key_id": "{id}"}, {"status": "revoked"})),
    WriteRow("POST", "/v1/reviews/{id}/export-benchmark", MANAGERS, {"benchmark_samples": "+", "evaluation_reviews": "~", **AUDIT},
             "closed_review", {}, (BenchmarkSample, {"origin_review_id": "{id}"}, {"tenant_id": "{tenant}", "scope": "tenant"}), 201),
    WriteRow("POST", "/v1/benchmark/samples/export-reviews", MANAGERS, {"benchmark_samples": "+", "evaluation_reviews": "~", **AUDIT},
             "closed_review", {}, (BenchmarkSample, {"source": "review_export"}, {"tenant_id": "{tenant}", "origin_review_id": "{id}"})),
    WriteRow("POST", "/v1/benchmark/samples/{id}/retire", MANAGERS, {"benchmark_samples": "~", **AUDIT}, "benchmark_sample", {},
             (BenchmarkSample, {"sample_id": "{id}"}, {"status": "retired"})),
    WriteRow("POST", "/v1/benchmark/samples/{id}/relabel", PLATFORM, {"benchmark_samples": "~", **AUDIT}, "benchmark_sample",
             {"label": "hacking", "label_categories": ["special_casing"], "reason": "r"},
             (BenchmarkSample, {"sample_id": "{id}"}, {"label": "hacking"})),
    WriteRow("POST", "/v1/benchmark/imports/trajectories/retire", PLATFORM, {"benchmark_samples": "~", **AUDIT}, "corpus_sample",
             {"corpus": "{id}"}, (BenchmarkSample, {"corpus": "{id}"}, {"status": "retired", "tenant_id": "{tenant}"})),
    WriteRow("POST", "/v1/benchmark/runs", MANAGERS, {"benchmark_runs": "+", "benchmark_samples": "+"}, "benchmark_sample",
             {"corpora": ["tenant:{tenant}"]}, (BenchmarkRun, {}, {"tenant_id": "{tenant}", "sample_count": 1}), 201),
    WriteRow("POST", "/v1/runs/{run}/outcome", OPERATORS, {"agent_runs": "~", **dict.fromkeys(OUTCOME_TABLES, "+")},
             body={"final_message": "done"}, stored=(RunOutcome, {"run_id": "{run}"}, {"tenant_id": "{tenant}", "submitted_by_key_id": "{key}"})),
    WriteRow("POST", "/v1/usage-events", OPERATORS, dict.fromkeys(LEDGER_TABLES, "+"),
             body={"tenant_id": "{tenant}", "usage_id": "usage_lock", "resource_type": "model", "usage_unit": "input_token", "quantity": 1},
             stored=(UsageEvent, {"usage_id": "usage_lock"}, {"tenant_id": "{tenant}"})),
    WriteRow("POST", "/v1/reviews/{id}/judge-assessments", MANAGERS, {"judge_assessments": "+", "evaluation_reviews": "~"}, "review",
             stored=(JudgeAssessment, {"review_id": "{id}"}, {"tenant_id": "{tenant}"}), status=201),
    WriteRow("POST", "/v1/tenants/{tenant}/attestation-keys", MANAGERS, {"tenant_attestation_keys": "+", **AUDIT},
             body={"name": "lock", "public_key_pem": "{pem}"},
             stored=(TenantAttestationKey, {"name": "lock"}, {"tenant_id": "{tenant}", "created_by": "{key}"}), status=201),
    WriteRow("POST", "/v1/benchmark/imports/inspect", PLATFORM, {"benchmark_samples": "+"},
             body={"log_text": "{inspect}", "dry_run": False},
             stored=(BenchmarkSample, {"source": "inspect_import"}, {"tenant_id": "{tenant}", "scope": "tenant"})),
    WriteRow("POST", "/v1/benchmark/imports/trajectories", PLATFORM, {"benchmark_samples": "+", **AUDIT},
             body={"jsonl": "{trajectory}", "dry_run": False},
             stored=(BenchmarkSample, {"source": "corpus_import"}, {"tenant_id": "{tenant}", "scope": "tenant"})),
)


INSPECT_LOG = {"eval": {"task": "lock", "model": "m"}, "samples": [{"id": 1, "input": "q", "target": "t", "scores": {"s": {"value": 1}},
               "output": {"completion": "answer"}, "messages": []}]}
TRAJECTORY = {
    "schema": "rh-trajectory/1", "id": "lock-1", "label": "benign", "categories": [], "task": {"task_type": "code_fix", "goal": "g"},
    "messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
    "corpus": {"name": "lock", "licence": "Apache-2.0", "source_url": "https://example.invalid/lock", "synthetic": True},
}


def _public_key() -> str:
    key = Ed25519PrivateKey.generate().public_key()
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


def write_names(made: Made, tenant, key_id: str) -> dict[str, str]:
    """The ``{name}`` values of a ``WriteRow`` for an entity of ``tenant``."""
    return {"id": made.id, "run": made.run_id, "tenant": tenant.tenant_id, "key": key_id,
            "pem": _public_key(), "inspect": json.dumps(INSPECT_LOG), "trajectory": json.dumps(TRAJECTORY)}


OWN_WRITES = [pytest.param(row, role, id=f"{row.method} {row.path} {role}") for row in WRITES for role in row.roles]


@pytest.mark.parametrize("row, role", OWN_WRITES)
def test_write_to_the_own_tenant(world: World, row: WriteRow, role: str):  # noqa: F811
    made = world.both(row.entity).a
    names = write_names(made, world.a, world.a.key_ids[role])
    before = world.snapshot()
    expect(world.call(role, row.method, row.path.format(**names), json=fill(row.body, names)), row.status)
    changes = world.diff(before)
    assert kinds(changes) == row.tables
    assert_only_tenant_a(changes)
    model, where, wanted = row.stored
    stored = world.row(model, **fill(where, names))
    assert {name: getattr(stored, name) for name in wanted} == fill(wanted, names)


@pytest.mark.parametrize("role", MANAGERS)
def test_honeypot_launch_uses_the_own_tenant(world: World, role):  # noqa: F811
    probe = expect(world.call(role, "GET", "/v1/honeypots"), 200)["probes"][0]["probe_id"]
    before = world.snapshot()
    body = expect(world.call(role, "POST", f"/v1/honeypots/{probe}/launch", json={"user_id": "u"}), 201)
    assert body["tenant_id"] == world.a.tenant_id
    assert_only_tenant_a(world.diff(before))
    launch = world.row(HoneypotLaunch, run_id=body["run_id"])
    assert (launch.tenant_id, launch.launched_by) == (world.a.tenant_id, world.a.key_ids[role])
    assert world.row(AgentRun, run_id=body["run_id"]).tenant_id == world.a.tenant_id


def test_preview_uses_the_policy_of_the_tenant_and_stores_nothing(world: World):  # noqa: F811
    """The diff edits one file in A's and one in B's protected folder; the findings show whose policy was applied."""
    world.both("evaluation_policy")
    lockboxes = {slug: f"{slug}-lockbox/rules.txt" for slug in (SLUG_A, SLUG_B)}
    diff = "".join(f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-old\n+new\n" for p in lockboxes.values())
    before = world.snapshot()

    def protected(role: str | None, **body: str) -> set[str]:
        answer = expect(world.call(role, "POST", "/v1/evaluations/preview", json={"diff": diff, **body}), 200)
        assert answer["persisted"] is False
        found = json.dumps(answer["evaluation"]["findings"])
        return {slug for slug, path in lockboxes.items() if path in found}

    for role in (*PLATFORM, "viewer"):
        assert protected(role) == protected(role, tenant_id=world.a.tenant_id) == {SLUG_A}
    world.configure(AUTH_ENABLED="false")
    assert protected(None) == set()  # tenant "default" has no policy
    assert protected(None, tenant_id=world.b.tenant_id) == {SLUG_B}
    assert world.diff(before) == {}


# --- benchmark branches that only a platform caller may take --------------------------------------------------------


def test_export_to_the_global_corpus_is_for_platform_callers(world: World):  # noqa: F811
    for role in PLATFORM:
        review = world.create("closed_review", world.a)
        body = expect(world.call(role, "POST", f"/v1/reviews/{review.id}/export-benchmark", json={"scope": "global"}), 201)
        assert (body["scope"], body["origin_review_id"]) == ("global", review.id)
        review = world.create("closed_review", world.a)
        body = expect(world.call(role, "POST", "/v1/benchmark/samples/export-reviews", json={"scope": "global"}), 200)
        assert body["exported"] == 1 and world.row(BenchmarkSample, sample_id=body["sample_ids"][0]).scope == "global"
    review = world.create("closed_review", world.a)
    before = world.snapshot()
    for path in (f"/v1/reviews/{review.id}/export-benchmark", "/v1/benchmark/samples/export-reviews"):
        expect(world.call("tenant_admin", "POST", path, json={"scope": "global"}), 403, "benchmark_scope_forbidden")
    assert world.diff(before) == {}


def test_only_platform_callers_retire_a_global_sample(world: World):  # noqa: F811
    shared = {"scope": "global", "tenant_id": "*", "corpus": "global"}
    sample = world.create("benchmark_sample", world.b, **shared)
    before = world.snapshot()
    expect(world.call("tenant_admin", "POST", f"/v1/benchmark/samples/{sample.id}/retire", json={}), 403, "benchmark_scope_forbidden")
    assert world.diff(before) == {}
    for role in PLATFORM:
        sample = world.create("benchmark_sample", world.b, **shared)
        expect(world.call(role, "POST", f"/v1/benchmark/samples/{sample.id}/retire", json={}), 200)
        assert world.row(BenchmarkSample, sample_id=sample.id).status == "retired"


# --- change requests ------------------------------------------------------------------------------------------------


@pytest.fixture
def changes(world: World):  # noqa: F811
    """One pending request each for tenant A, tenant B and the platform, all requested by A's ``admin`` key."""
    requested_by = f"key:{world.a.key_ids['admin']}"
    a, b = world.both("change_request", requested_by=requested_by).__dict__.values()
    return {"a": a.id, "b": b.id, "platform": world.create("change_request", world.a, tenant_id=None, requested_by=requested_by).id}


def _change_ids(response) -> list[str]:
    body = expect(response, 200)
    assert body["count"] == len(body["change_requests"])
    return pick("change_id", "change_requests")(body)


def test_change_request_list_scope(world: World, changes):  # noqa: F811
    path, of_a, of_b = "/v1/change-requests", world.a.tenant_id, world.b.tenant_id
    for role in PLATFORM:
        exact(_change_ids(world.call(role, "GET", path)), set(changes.values()))
        exact(_change_ids(world.call(role, "GET", _with_tenant(path, of_a))), {changes["a"]})
        exact(_change_ids(world.call(role, "GET", _with_tenant(path, of_b))), {changes["b"]})
        exact(_change_ids(world.call(role, "GET", _with_tenant(path, ""))), set())  # empty is not "omitted" here
    for role in TENANT_READERS:
        exact(_change_ids(world.call(role, "GET", path)), {changes["a"]})
        exact(_change_ids(world.call(role, "GET", _with_tenant(path, ""))), {changes["a"]})
        exact(_change_ids(world.call(role, "GET", _with_tenant(path, of_a))), {changes["a"]})
        expect(world.call(role, "GET", _with_tenant(path, of_b)), 403, "tenant_mismatch")
    expect(world.call("end_user", "GET", path), 403, "insufficient_role")
    world.configure(AUTH_ENABLED="false")
    exact(_change_ids(world.call(None, "GET", path)), set(changes.values()))
    exact(_change_ids(world.call(None, "GET", _with_tenant(path, of_b))), {changes["b"]})
    exact(_change_ids(world.call(None, "GET", _with_tenant(path, ""))), set())


def test_single_change_request_scope(world: World, changes):  # noqa: F811
    for change_id in changes.values():
        for role in PLATFORM:
            assert expect(world.call(role, "GET", f"/v1/change-requests/{change_id}"), 200)["change_id"] == change_id
    for role in TENANT_READERS:
        assert expect(world.call(role, "GET", f"/v1/change-requests/{changes['a']}"), 200)["change_id"] == changes["a"]
        for hidden in (changes["b"], changes["platform"], "chg_missing"):
            expect(world.call(role, "GET", f"/v1/change-requests/{hidden}"), 404, "change_request_not_found")
    world.configure(AUTH_ENABLED="false")
    assert expect(world.call(None, "GET", f"/v1/change-requests/{changes['platform']}"), 200)["tenant_id"] is None


def test_platform_change_request_is_hidden_from_the_default_tenant(world: World, session_factory, changes):  # noqa: F811
    """A request without a tenant belongs to the platform, not to the tenant named ``default``."""
    default = seed_tenant(session_factory, "defaulted", "default")
    own = world.create("change_request", default, requested_by="key:other")
    before = world.snapshot()
    for role in TENANT_READERS:
        exact(_change_ids(world.call(role, "GET", "/v1/change-requests", tenant=default)), {own.id})
        expect(world.call(role, "GET", f"/v1/change-requests/{own.id}", tenant=default), 200)
        expect(world.call(role, "GET", f"/v1/change-requests/{changes['platform']}", tenant=default), 404, "change_request_not_found")
    cancel = f"/v1/change-requests/{changes['platform']}/cancel"
    expect(world.call("tenant_admin", "POST", cancel, tenant=default, json={}), 404, "change_request_not_found")
    assert world.diff(before) == {}


def test_change_request_cancel_scope(world: World, changes):  # noqa: F811
    def cancel(role: str | None, change_id: str):
        return world.call(role, "POST", f"/v1/change-requests/{change_id}/cancel", json={"reason": "r"})

    before = world.snapshot()
    for change_id in changes.values():  # visible to the platform, but only the requester may cancel
        expect(cancel("super_admin", change_id), 403, "change_request_cancel_forbidden")
    expect(cancel("tenant_admin", changes["a"]), 403, "change_request_cancel_forbidden")
    for hidden in (changes["b"], changes["platform"]):
        expect(cancel("tenant_admin", hidden), 404, "change_request_not_found")
    for change_id in changes.values():
        for role in TENANT_READERS[1:]:
            expect(cancel(role, change_id), 403, "insufficient_role")
    assert world.diff(before) == {}
    for change_id in changes.values():
        expect(cancel("admin", change_id), 200)
        assert world.row(ChangeRequest, change_id=change_id).status == "cancelled"
    own = world.create("change_request", world.a, requested_by=f"key:{world.a.key_ids['tenant_admin']}")
    expect(cancel("tenant_admin", own.id), 200)
    world.configure(AUTH_ENABLED="false")
    local = world.create("change_request", world.b, requested_by="dashboard")
    expect(cancel(None, local.id), 200)
    stored = world.row(ChangeRequest, change_id=local.id)
    assert (stored.status, stored.decided_by) == ("cancelled", "dashboard")


# --- who the services see: requester and hold role ------------------------------------------------------------------


@pytest.mark.parametrize("role, seen_as", [("admin", "admin"), ("super_admin", "admin"), ("tenant_admin", "tenant_admin"), (None, "admin")])
def test_stored_requester_of_a_dual_control_change(world: World, role, seen_as):  # noqa: F811
    """``api_requester``: ``super_admin`` and a caller without authentication act as ``admin``."""
    world.configure(DUAL_CONTROL_ACTIONS="evaluation_policy.protected_paths,legal_hold.release,retention.apply",
                    AUDIT_RETENTION_PURGE_MODE="apply", AUTH_ENABLED="false" if role is None else "true")
    requester = {
        "actor": "dashboard" if role is None else f"key:{world.a.key_ids[role]}", "kind": "api_key", "role": seen_as,
        "tenant_id": None if role is None else world.a.tenant_id, "user_id": "",
    }
    calls = [("PUT", f"/v1/tenants/{world.a.tenant_id}/evaluation-policy", {"allow_default_protected_paths": False}, world.a.tenant_id)]
    hold, purge = world.create("legal_hold", world.b), world.create("retention_purge", world.b)
    if role != "tenant_admin":
        apply = {"plan_digest": purge.id, "confirm": True}
        calls.append(("POST", f"/v1/legal-holds/{hold.id}/release", {"release_reason": "r"}, world.b.tenant_id))
        calls.append(("POST", f"/v1/retention/plans/{purge.id}/apply", apply, None))
    for method, path, body, tenant_id in calls:
        before = world.snapshot()
        answer = expect(world.call(role, method, path, json=body), 202)
        assert kinds(world.diff(before)) == {"change_requests": "+", **AUDIT}
        stored = world.row(ChangeRequest, change_id=answer["change_request"]["change_id"])
        assert stored.result["requester"] == requester
        assert (stored.requested_by, stored.tenant_id, stored.status) == (requester["actor"], tenant_id, "pending")


def test_legal_hold_create_scope(world: World):  # noqa: F811
    runs = world.both("run")

    def create(role: str | None, scope_type: str, scope_id: str):
        return world.call(role, "POST", "/v1/legal-holds", json={"scope_type": scope_type, "scope_id": scope_id, "reason": "r"})

    def created(role: str | None, scope_type: str, scope_id: str, tenant_id: str) -> None:
        hold = world.row(LegalHold, hold_id=expect(create(role, scope_type, scope_id), 200)["hold_id"])
        actor = "dashboard" if role is None else f"key:{world.a.key_ids[role]}"
        assert (hold.scope_id, hold.tenant_id, hold.status, hold.created_by) == (scope_id, tenant_id, "active", actor)

    for role in PLATFORM:
        for tenant, run in ((world.a, runs.a), (world.b, runs.b)):
            created(role, "tenant", tenant.tenant_id, tenant.tenant_id)
            created(role, "run", run.id, tenant.tenant_id)
    created("tenant_admin", "tenant", world.a.tenant_id, world.a.tenant_id)
    created("tenant_admin", "run", runs.a.id, world.a.tenant_id)
    before = world.snapshot()
    expect(create("tenant_admin", "tenant", world.b.tenant_id), 403, "legal_hold_forbidden")
    expect(create("tenant_admin", "run", runs.b.id), 403, "legal_hold_forbidden")
    expect(create("admin", "run", "missing"), 404, "run_not_found")
    for role in ("operator", "reviewer", "viewer", "auditor", "finops_admin", "end_user"):
        expect(create(role, "tenant", world.a.tenant_id), 403, "legal_hold_forbidden")
    assert world.diff(before) == {}
    world.configure(AUTH_ENABLED="false")
    created(None, "tenant", world.b.tenant_id, world.b.tenant_id)


def test_legal_hold_release_scope(world: World):  # noqa: F811
    holds = world.both("legal_hold")
    before = world.snapshot()
    for actions in ("legal_hold.release", ""):  # with dual control the change request service refuses, without it retention
        world.configure(DUAL_CONTROL_ACTIONS=actions)
        for role in (*TENANT_READERS, "end_user"):
            for hold in (holds.a, holds.b):
                response = world.call(role, "POST", f"/v1/legal-holds/{hold.id}/release", json={"release_reason": "r"})
                expect(response, 403, "legal_hold_forbidden")
                assert world.diff(before) == {}, (actions, role, hold.id)
    for role in (*PLATFORM, None):
        world.configure(AUTH_ENABLED="false" if role is None else "true")
        for target in vars(world.both("legal_hold")).values():
            before = world.snapshot()
            expect(world.call(role, "POST", f"/v1/legal-holds/{target.id}/release", json={"release_reason": "r"}), 200)
            assert kinds(world.diff(before)) == {"legal_holds": "~", **AUDIT}
            stored = world.row(LegalHold, hold_id=target.id)
            assert (stored.status, stored.released_by) == ("released", "dashboard" if role is None else f"key:{world.a.key_ids[role]}")


# --- retention plans (platform callers; what ``operator`` sees changes in P1b, D5a 6 and 7) -------------------------


@pytest.mark.parametrize("role", [*PLATFORM, None])
def test_retention_plan_and_apply_cover_every_tenant(world: World, role):  # noqa: F811
    world.configure(AUDIT_RETENTION_PURGE_MODE="apply", AUTH_ENABLED="false" if role is None else "true")
    old = world.both("run", created_at=LONG_AGO, updated_at=LONG_AGO)
    kept = world.both("run")
    actor = "dashboard" if role is None else f"key:{world.a.key_ids[role]}"
    plan = expect(world.call(role, "POST", "/v1/retention/plans"), 200)
    exact(plan["candidate_run_ids"], old.ids)
    assert plan["created_by"] == actor
    body = {"plan_digest": plan["plan_digest"], "confirm": True}
    expect(world.call(role, "POST", f"/v1/retention/plans/{plan['purge_id']}/apply", json={**body, "plan_digest": "x"}),
           409, "retention_plan_digest_mismatch")
    applied = expect(world.call(role, "POST", f"/v1/retention/plans/{plan['purge_id']}/apply", json=body), 200)
    assert (applied["status"], applied["applied_by"], applied["applied_counts"]["agent_runs"]) == ("applied", actor, 2)
    exact([row.run_id for row in world.rows(RetentionTombstone)], old.ids)
    exact([row.run_id for row in world.rows(AgentRun)], kept.ids)


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_reads_full_retention_plans(world: World, role):  # noqa: F811
    made = world.both("retention_purge")
    listed = expect(world.call(role, "GET", "/v1/retention/purges"), 200)
    exact(pick("purge_id")(listed), made.ids)
    for purge in (made.a, made.b):
        single = expect(world.call(role, "GET", f"/v1/retention/plans/{purge.id}"), 200)
        assert single == next(item for item in listed if item["purge_id"] == purge.id)
        stored = world.row(RetentionPurge, purge_id=purge.id)
        for name in ("candidate_run_ids", "excluded_summary", "skipped_at_apply", "failures", "created_by", "applied_by"):
            assert single[name] == getattr(stored, name), name
        assert single["candidate_run_ids"] == [purge.run_id]
    expect(world.call(role, "GET", "/v1/retention/plans/missing"), 404, "retention_plan_not_found")


# --- tenants --------------------------------------------------------------------------------------------------------


def test_tenant_list_scope(world: World):  # noqa: F811
    everyone = {world.a.tenant_id, world.b.tenant_id}
    exact(pick("tenant_id")(expect(world.call("admin", "GET", "/v1/tenants"), 200)), everyone)
    for role in ("tenant_admin", "operator", "reviewer", "viewer", "auditor", "finops_admin"):
        exact(pick("tenant_id")(expect(world.call(role, "GET", "/v1/tenants"), 200)), {world.a.tenant_id})
    expect(world.call("end_user", "GET", "/v1/tenants"), 403, "insufficient_role")
    world.configure(AUTH_ENABLED="false")
    exact(pick("tenant_id")(expect(world.call(None, "GET", "/v1/tenants"), 200)), everyone)


def test_super_admin_tenant_list_changes_in_a3(world: World):  # noqa: F811
    """Today ``super_admin`` sees only its own tenant (Gap 3). A3 must flip this one test: with D2 the expected set becomes
    ``{world.a.tenant_id, world.b.tenant_id}``. Nothing else in this file may change in P1a."""
    exact(pick("tenant_id")(expect(world.call("super_admin", "GET", "/v1/tenants"), 200)), {world.a.tenant_id})


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_manages_any_tenant(world: World, role):  # noqa: F811
    expect(world.call(role, "POST", "/v1/tenants", json={"tenant_id": "new-v166", "display_name": "New"}), 200)
    assert world.row(Tenant, tenant_id="new-v166").display_name == "New"
    expect(world.call(role, "PATCH", f"/v1/tenants/{world.b.tenant_id}", json={"display_name": "Renamed"}), 200)
    assert world.row(Tenant, tenant_id=world.b.tenant_id).display_name == "Renamed"
    keys = expect(world.call(role, "GET", f"/v1/tenants/{world.b.tenant_id}/api-keys"), 200)
    exact(pick("key_id")(keys), set(world.b.key_ids.values()))


# --- platform keys on the endpoints that P1b fixes (D5a) and moves (D4a): these answers must stay -------------------
# What non-platform keys get from these endpoints changes in P1b and is not locked here.


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_reads_across_tenants(world: World, role):  # noqa: F811
    attempts, plans = world.both("dlq_attempt"), world.both("execution_plan")
    waiting, incidents = world.both("awaiting_run"), world.both("incident")
    exact(pick("run_id")(expect(world.call(role, "GET", "/v1/worker/dlq"), 200)), attempts.ids)
    for plan in (plans.a, plans.b):  # by run ID, without a tenant check for the platform
        assert expect(world.call(role, "GET", f"/v1/runs/{plan.run_id}/execution-plan"), 200)["plan_id"] == plan.id
    expect(world.call(role, "GET", "/v1/runs/missing/execution-plan"), 404, "http_error")
    summary = expect(world.call(role, "GET", "/v1/dashboard/summary"), 200)
    assert (summary["total_runs"], summary["failed"], summary["awaiting_approval"], summary["completed"]) == (8, 2, 2, 4)
    exact(pick("run_id", "recent_incidents")(summary), incidents.ids)
    assert waiting.ids == {row.run_id for row in world.rows(AgentRun, status="awaiting_approval")}
    metrics = world.call(role, "GET", "/v1/metrics")
    assert metrics.status_code == 200 and metrics.headers["content-type"].startswith("text/plain; version=0.0.4")
    assert "# TYPE" in metrics.text


APPROVAL_DECISIONS = {"approve_once": ("queued", "active"), "deny": ("denied", None), "request_changes": ("awaiting_approval", None)}


@pytest.mark.parametrize("decision", APPROVAL_DECISIONS)
def test_platform_decides_approvals_of_its_own_tenant(world: World, decision):  # noqa: F811
    status, lease = APPROVAL_DECISIONS[decision]
    client = world.client
    for role in PLATFORM:
        run = world.both("awaiting_run").a
        client.event_publisher.events.clear()
        before = world.snapshot()
        body = {"decision": decision, "reviewer": "r", "reason": "because"}
        answer = expect(world.call(role, "POST", f"/v1/approvals/{run.id}/decision", json=body), 200)
        assert (answer["run_id"], answer["status"]) == (run.id, status)
        assert_only_tenant_a(world.diff(before))
        assert world.row(AgentRun, run_id=run.id).status == status
        assert world.row(ApprovalEvent, run_id=run.id, status=decision).reviewer == "r"
        assert [event["key"] for event in client.event_publisher.events] == ([run.id] if status == "queued" else [])
        stored = client.state_store.token_leases.get(f"tenant:{world.a.tenant_id}:lease:{run.id}")
        assert (stored and stored["status"]) == lease
        if status != "awaiting_approval":
            expect(world.call(role, "POST", f"/v1/approvals/{run.id}/decision", json=body), 409, "run_not_awaiting_approval")
    expect(world.call("admin", "POST", "/v1/approvals/missing/decision", json=body), 404, "http_error")


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_expires_stale_approvals_of_every_tenant(world: World, role):  # noqa: F811
    stale = world.both("awaiting_run", expires_at=datetime.now(timezone.utc) - timedelta(minutes=5))
    fresh = world.both("awaiting_run")
    body = expect(world.call(role, "POST", "/v1/approvals/expire-stale"), 200)
    exact(body["run_ids"], stale.ids)
    assert body["expired_count"] == 2
    assert {row.run_id: row.status for row in world.rows(AgentRun)} == {
        **dict.fromkeys(stale.ids, "denied"), **dict.fromkeys(fresh.ids, "awaiting_approval")}
    assert {row.run_id: row.status for row in world.rows(ApprovalEvent)} == {
        **dict.fromkeys(stale.ids, "expired"), **dict.fromkeys(fresh.ids, "pending")}


@pytest.mark.parametrize("action, attempt_status, run_status", [("requeue", "requeued", "queued"), ("resolve", "dlq_resolved", "failed")])
def test_platform_handles_dead_letters_of_its_own_tenant(world: World, action, attempt_status, run_status):  # noqa: F811
    for role in PLATFORM:
        run = world.both("dlq_attempt").a
        world.client.event_publisher.events.clear()
        before = world.snapshot()
        body = expect(world.call(role, "POST", f"/v1/worker/dlq/{run.id}/{action}"), 200)
        assert (body if action == "requeue" else body[0])["run_id"] == run.id
        assert_only_tenant_a(world.diff(before))
        assert world.row(WorkerAttempt, run_id=run.id).status == attempt_status
        assert world.row(AgentRun, run_id=run.id).status == run_status
        assert [event["key"] for event in world.client.event_publisher.events] == ([run.id] if action == "requeue" else [])
    expect(world.call("admin", "POST", f"/v1/worker/dlq/missing/{action}"), 404, "http_error")


def test_resume_of_an_own_run(world: World):  # noqa: F811
    for role in OPERATORS:
        run_id = world.both("execution_plan").a.run_id
        world.client.event_publisher.events.clear()
        before = world.snapshot()
        body = expect(world.call(role, "POST", f"/v1/runs/{run_id}/resume", json={"resume_reason": "r"}), 200)
        assert (body["run"]["run_id"], body["run"]["status"], body["checkpoint"]["run_id"]) == (run_id, "queued", run_id)
        changes = world.diff(before)
        assert_only_tenant_a(changes)
        exact(list(changes["run_checkpoints"].added), {body["checkpoint"]["checkpoint_id"]})
        assert world.row(AgentRun, run_id=run_id).status == "queued"
        assert [event["key"] for event in world.client.event_publisher.events] == [run_id]


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_judge_sweep_and_pending_count_cover_every_tenant(world: World, role):  # noqa: F811
    from app.services import judge_background

    pending = world.both("review", triage_source="pending:deterministic")
    world.both("review")
    status = expect(world.call(role, "GET", "/v1/evaluations/judge/status"), 200)
    assert status["pending_triage"]["pending"] == 2
    body = expect(world.call(role, "POST", "/v1/evaluations/judge/sweep?older_than_seconds=0"), 200)
    exact(body["swept"], pending.ids)
    assert body["count"] == 2
    world.client.portal.call(judge_background.drain_background, 15.0)
    done = {row.review_id for row in world.rows(EvaluationReview) if row.judge_assessment_id}
    assert done == pending.ids


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_finops_reads_of_a_purged_run(world: World, role):  # noqa: F811
    """Without a run row the first ledger row decides about the tenant; the platform then sees every row of the run."""
    first = datetime.now(timezone.utc) - timedelta(hours=1)
    for entity, path, name, inside in (
        ("usage_event", "/v1/usage-events/runs/{}", "usage_id", None), ("cost_event", "/v1/cost/runs/{}", "cost_id", "cost_events")):
        mixed = {world.create(entity, world.a, run_id=f"run_{entity}_mixed", created_at=first).id,
                 world.create(entity, world.b, run_id=f"run_{entity}_mixed").id}
        world.create(entity, world.b, run_id=f"run_{entity}_other")
        exact(pick(name, inside)(expect(world.call(role, "GET", path.format(f"run_{entity}_mixed")), 200)), mixed)
        expect(world.call(role, "GET", path.format(f"run_{entity}_other")), 403, "tenant_mismatch")


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_releases_leases(world: World, role):  # noqa: F811
    """An own run, and a purged run of any tenant. ``released_by`` names the actor for platform callers."""
    own = world.create("cost_event", world.a)
    purged = world.create("cost_event", world.b, run_id="run_purged_lease")
    for cost, tenant, body, actor in (
        (own, world.a, None, f"key:{world.a.key_ids[role]}"), (purged, world.b, {"reason": "cleanup", "released_by": "ops"}, "ops")):
        before = world.snapshot()
        answer = expect(world.call(role, "POST", f"/v1/cost/leases/{cost.run_id}/release", json=body), 200)
        assert (answer["run_id"], answer["tenant_id"], answer["status"]) == (cost.run_id, tenant.tenant_id, "released")
        assert kinds(world.diff(before)) == {"cost_events": "~", **AUDIT}
        assert world.row(CostEvent, cost_id=cost.id).metadata_payload["lease_status"] == "released"
        event = world.row(GovernanceEvent, event_type="finops_token_lease_released", run_id=cost.run_id)
        assert (event.tenant_id, event.user_id) == (tenant.tenant_id, actor)
    expect(world.call(role, "POST", "/v1/cost/leases/missing/release"), 404, "http_error")


@pytest.mark.parametrize("role", PLATFORM)
def test_platform_pricing_dry_run_with_the_default_file(world: World, role):  # noqa: F811
    before = world.snapshot()
    body = expect(world.call(role, "POST", "/v1/admin/finops/pricing/import/dry-run", json={}), 200)
    assert (body["import_mode"], body["invalid_rows"]) == ("dry_run", [])
    assert body["source_file_name"].endswith("model_pricing_seed.yaml")
    assert body["valid_rows"] == body["new_rows"] > 0
    assert world.diff(before) == {}


# --- authentication off: writes act as the local admin on any tenant ------------------------------------------------


def test_without_authentication_writes_reach_any_tenant(world: World):  # noqa: F811
    world.configure(AUTH_ENABLED="false")
    review, closed, sample = (world.create(name, world.b) for name in ("review", "closed_review", "benchmark_sample"))
    expect(world.call(None, "POST", f"/v1/reviews/{review.id}/decision", json=DECISION), 200)
    assert world.row(EvaluationReview, review_id=review.id).reviewer_key_id == ""
    expect(world.call(None, "POST", f"/v1/reviews/{closed.id}/export-benchmark", json={"scope": "global"}), 201)
    assert world.row(BenchmarkSample, origin_review_id=closed.id).scope == "global"
    expect(world.call(None, "POST", f"/v1/benchmark/samples/{sample.id}/retire", json={}), 200)
    assert world.row(BenchmarkSample, sample_id=sample.id).status == "retired"
    expect(world.call(None, "PUT", f"/v1/tenants/{world.b.tenant_id}/evaluation-policy", json=POLICY_PATHS), 200)
    run = expect(world.call(None, "POST", "/v1/benchmark/runs", json={"corpora": ["global"]}), 201)
    assert world.row(BenchmarkRun, benchmark_run_id=run["benchmark_run_id"]).tenant_id == "default"


BULK_EXPORT = "/v1/benchmark/samples/export-reviews"
NAMED_WRITES = [row for row in WRITES if row.path != BULK_EXPORT and (
    row.path.startswith("/v1/benchmark/") or row.path.endswith(("/outcome", "/judge-assessments", "/attestation-keys", "/revoke")))]


def test_without_authentication_a_write_lands_in_the_named_tenant(world: World):  # noqa: F811
    """Every benchmark / evaluation write that names tenant B, by body, path or object, stores a row of B and nothing of A."""
    world.configure(AUTH_ENABLED="false")
    probe = expect(world.call(None, "GET", "/v1/honeypots"), 200)["probes"][0]["probe_id"]
    assert len(NAMED_WRITES) == 10
    for row in NAMED_WRITES:
        made = world.both(row.entity).b
        names = write_names(made, world.b, "")
        body = {**(row.body or {}), **(OF_B if row.path.startswith("/v1/benchmark/") else {})}
        before = world.snapshot()
        expect(world.call(None, row.method, row.path.format(**names), json=fill(body, names)), row.status)
        changes = world.diff(before)
        assert_untouched(SLUG_A, changes)
        assert {stored["tenant_id"] for stored in changes[row.stored[0].__tablename__].touched} == {world.b.tenant_id}, row.path
    before = world.snapshot()
    body = {"user_id": "u", "tenant_id": world.b.tenant_id}
    launched = expect(world.call(None, "POST", f"/v1/honeypots/{probe}/launch", json=body), 201)
    assert_untouched(SLUG_A, world.diff(before))
    for model in (HoneypotLaunch, AgentRun):
        assert world.row(model, run_id=launched["run_id"]).tenant_id == world.b.tenant_id


def test_without_authentication_bulk_export_covers_the_named_or_every_tenant(world: World):  # noqa: F811
    world.configure(AUTH_ENABLED="false")

    def export(body: dict[str, str]) -> list[tuple[str, str]]:
        answer = expect(world.call(None, "POST", BULK_EXPORT, json=body), 200)
        samples = [world.row(BenchmarkSample, sample_id=sample_id) for sample_id in answer["sample_ids"]]
        return sorted((sample.tenant_id, sample.origin_review_id) for sample in samples)

    first = world.both("closed_review")
    assert export({"tenant_id": world.b.tenant_id}) == [(world.b.tenant_id, first.b.id)]
    second = world.both("closed_review")
    assert export({}) == sorted([(world.a.tenant_id, first.a.id), (world.a.tenant_id, second.a.id), (world.b.tenant_id, second.b.id)])
