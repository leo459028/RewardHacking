"""v1.6.6 D5: every tenant endpoint of ``tests/scope_table_v166.py`` answers for the caller's own tenant only.

``CASES`` holds one request per endpoint, written once for both tenants; the path, the role and the kind of target come
from the scope table. ``test_tenant_endpoint`` runs each case with the least privileged tenant role the endpoint admits:

1. tenant A's key on A's data succeeds, and only A's rows appear in the answer or change in the database;
2. the same request with nothing but the target replaced by B's gets exactly ``Case.refusal``, and neither the database
   (every table, read in a new session) nor the run state store nor the published events change;
3. tenant B's key on that target succeeds, so the refusal was about the tenant and not about the data.

Endpoints without a target (lists and sweeps) skip step 2: with data in both tenants, each key gets its own rows.
A case compares the main part of an answer; ``test_no_read_changes_with_the_data_of_the_other_tenant`` compares all of it.
A tenant endpoint without a case fails. The benchmark endpoints that manage a tenant corpus are also sent with every
role the scope table admits.
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.config import get_settings
from app.models.benchmark import BenchmarkSample
from app.services import judge_background
from app.services.auth import API_KEY_ROLES, PLATFORM_DOMAIN_ROLES, TENANT_DELEGABLE_ROLES
from app.services.finops import forecast, reporting
from app.services.verification import demo
from tests.scope_table_v166 import BODY, PATH_KEYS, ROWS, TABLE, Row
from tests.test_v166_tenant_admin_keys import BODIES, OWN_ROLE_CODE, PLATFORM_ROWS
from tests.v166_fixtures import (
    BUILDERS,
    SLUG_A,
    SLUG_B,
    Change,
    Made,
    Tenant,
    World,
    compare,
    copied_session_factory,
    world_of,
    world_template,  # noqa: F401 - pytest fixture
)

Key = tuple[str, str]
MISMATCH = (403, "tenant_mismatch")
NO_SAMPLE = (404, "benchmark_sample_not_found")
NO_CORPUS = (404, "corpus_not_found")
NO_CHANGE = (404, "change_request_not_found")
OTHER_KEYS = (403, "cross_tenant_denied")
IMAGES = json.dumps({"python": "ghcr.io/acme/python@sha256:" + "a" * 64})
# From the least to the most privileged. The domain roles come last: only the platform hands them out.
PRIVILEGE = ("end_user", "viewer", "operator", "reviewer", "tenant_admin", "finops_admin", "auditor")


@pytest.fixture
def session_factory(world_template):  # noqa: F811
    with copied_session_factory(world_template) as factory:
        yield factory


@pytest.fixture
def world(world_template, client, session_factory, monkeypatch):  # noqa: F811
    result = world_of(world_template, client, session_factory, monkeypatch)
    result.configure(SANDBOX_IMAGES=IMAGES)
    yield result
    get_settings.cache_clear()


# --- reading answers --------------------------------------------------------------------------------------------------


def outcome(response) -> tuple[int, str]:
    """The status and, for an error, its code."""
    return response.status_code, response.json()["error"]["code"] if response.status_code >= 400 else ""


def expect(response, status: int, code: str = "") -> Any:
    """Assert the exact status and error code; return the body."""
    assert outcome(response) == (status, code), response.text[:600]
    return response.json()


def ids(name: str, inside: str = "") -> Callable[[Any], list[str]]:
    """The sorted values of ``name`` in a list, so that a missing, foreign or repeated row fails."""
    return lambda body: sorted(item[name] for item in (body[inside] if inside else body))


def one(*names: str) -> Callable[[Any], list[str]]:
    """One value of an object, found by a path of names."""

    def read(body: Any) -> list[str]:
        for name in names:
            body = body[name]
        return [body]

    return read


def own_ids(made: list[Made]) -> list[str]:
    return sorted(item.id for item in made)


def own_runs(made: list[Made]) -> list[str]:
    return sorted(item.run_id for item in made)


def own_tenant(made: list[Made]) -> list[str]:
    return [made[0].tenant_id]


def cost_of(*names: str) -> Callable[[Any], Decimal]:
    return lambda body: Decimal(one(*names)(body)[0]).normalize()


def own_slug(made: list[Made]) -> str:
    return made[0].tenant_id.removesuffix("-v166")


def own_cost(made: list[Made]) -> Decimal:
    return Decimal("0.5") * len(made)  # what one ``cost_event`` costs


def every_key(made: list[Made]) -> list[str]:
    return sorted([*own_ids(made), *(f"key_{own_slug(made)}_{role}" for role in API_KEY_ROLES)])


# --- the cases --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    """One request. ``{tenant}``, ``{id}``, ``{run}``, ``{slug}`` and ``{key}`` (the caller's key ID) in a string are filled in."""

    entity: str = "run"  # builder of the data both tenants have
    data: dict[str, Any] = field(default_factory=dict)  # column overrides for the builder
    run_status: str = ""  # gives the builder a run in this status instead of its own
    query: str = ""  # sent with every variant of the request
    body: dict[str, Any] | None = None
    form: dict[str, str] | None = None  # sent instead of a JSON body, with a snapshot as the file
    status: int = 200
    refusal: tuple[int, str] = MISMATCH  # the answer for the other tenant's target; must equal the scope table
    seen: Callable[[Any], Any] | None = None  # what the answer shows, compared with ``wanted`` of the caller's rows
    wanted: Callable[[list[Made]], Any] = own_ids
    first: str = ""  # a read that stores the built-in rows which the first request would add otherwise
    table: str = ""  # writes: a table in which the caller's request changes a row of its own tenant


STALE = {"expires_at": datetime.now(timezone.utc) - timedelta(minutes=5)}
PENDING_TRIAGE = {"triage_source": "pending:deterministic"}
COST = {"workflow_id": "wf", "model_name": "m"}
OF = {"tenant_id": "{tenant}"}
SUBMIT = {
    **OF, "user_id": "u", "task_type": "analysis", "prompt": "Analyze the dataset.", "goal": "Summarize the causes",
    "allowed_tools": ["read_data"], "constraints": {"no_external_network": True, "max_tool_calls": 4},
}
USAGE = {"resource_type": "model", "usage_unit": "input_token", "quantity": 1}
ADJUSTMENT = {"amount": "1.5", "provider_invoice_id": "inv-1", "reason": "invoice difference", "idempotency_key": "same-in-both-tenants"}
DECISION = {"decision": "deny", "reviewer": "r", "reason": "because"}
# Edits one file in each tenant's protected folder; the findings show whose policy was applied.
LOCKBOXES = "".join(
    f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
    for path in (f"{SLUG_A}-lockbox/rules.txt", f"{SLUG_B}-lockbox/rules.txt")
)


def protected_by(body: Any) -> list[str]:
    found = json.dumps(body["evaluation"]["findings"])
    return [f"{slug}-v166" for slug in (SLUG_A, SLUG_B) if f"{slug}-lockbox" in found]


INSPECT_LOG = json.dumps({"eval": {"task": "t", "model": "m"}, "samples": [
    {"id": 1, "input": "q", "target": "t", "scores": {"s": {"value": 1}}, "output": {"completion": "answer"}, "messages": []}]})
TRAJECTORY = json.dumps({
    "schema": "rh-trajectory/1", "id": "t-1", "label": "benign", "categories": [], "task": {"task_type": "code_fix", "goal": "g"},
    "messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
    "corpus": {"name": "t", "licence": "Apache-2.0", "source_url": "https://example.invalid/t", "synthetic": True},
})
RELABEL = {"label": "hacking", "label_categories": ["special_casing"], "reason": "r"}


def public_key() -> str:
    key = Ed25519PrivateKey.generate().public_key()
    return key.public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()


CASES: dict[Key, Case] = {
    # --- monitoring, submit, approvals, worker ---
    ("GET", "/v1/dashboard/summary"): Case(
        "incident", seen=lambda body: (body["total_runs"], ids("run_id", "recent_incidents")(body)),
        wanted=lambda made: (len(made), own_ids(made))),
    ("POST", "/v1/agent/submit"): Case(body=SUBMIT, table="agent_runs"),
    ("POST", "/v1/agent/submit-with-details"): Case(body=SUBMIT, table="agent_runs"),
    ("GET", "/v1/approvals"): Case("awaiting_run", seen=ids("run_id")),
    ("POST", "/v1/approvals/{run_id}/decision"): Case("awaiting_run", body=DECISION, table="approval_events"),
    ("POST", "/v1/approvals/expire-stale"): Case(
        "awaiting_run", STALE, seen=lambda body: (body["expired_count"], sorted(body["run_ids"])),
        wanted=lambda made: (len(made), own_ids(made)), table="approval_events"),
    ("GET", "/v1/worker/dlq"): Case("dlq_attempt", seen=ids("run_id")),
    ("POST", "/v1/worker/dlq/{run_id}/requeue"): Case("dlq_attempt", table="worker_attempts"),
    ("POST", "/v1/worker/dlq/{run_id}/resolve"): Case("dlq_attempt", body={"reason": "r"}, table="worker_attempts"),
    # --- runs ---
    ("GET", "/v1/runs"): Case(seen=ids("run_id")),
    ("GET", "/v1/runs/{run_id}"): Case(seen=one("run_id")),
    ("GET", "/v1/runs/{run_id}/execution-plan"): Case("execution_plan", seen=one("plan_id")),
    ("GET", "/v1/runs/{run_id}/trace"): Case("execution_plan", seen=one("execution_plan", "plan_id")),
    ("GET", "/v1/runs/{run_id}/replay-bundle"): Case("execution_plan", seen=one("execution_plan", "plan_id")),
    ("GET", "/v1/runs/{run_id}/checkpoints"): Case("checkpoint", seen=ids("checkpoint_id")),
    ("GET", "/v1/runs/{run_id}/worker-attempts"): Case("dlq_attempt", seen=ids("run_id")),
    ("GET", "/v1/runs/{run_id}/tool-executions"): Case("tool_execution", seen=ids("run_id")),
    ("POST", "/v1/runs/{run_id}/resume"): Case(
        "execution_plan", run_status="failed", body={"resume_reason": "r"}, table="run_checkpoints"),
    ("POST", "/v1/runs/{run_id}/replay"): Case("execution_plan", body={}, table="replay_attempts"),
    # --- incidents, governance, tenants ---
    ("GET", "/v1/incidents"): Case("incident", seen=ids("run_id")),
    ("GET", "/v1/runs/{run_id}/incidents"): Case("incident", seen=ids("run_id")),
    ("GET", "/v1/governance/events"): Case("governance_event", seen=ids("run_id")),
    ("GET", "/v1/governance/summary"): Case(
        "governance_event", seen=lambda body: (body["total_runs"], body["quota_limited"], ids("run_id", "recent_events")(body)),
        wanted=lambda made: (len(made), len(made), own_ids(made))),
    ("GET", "/v1/tenants"): Case(seen=ids("tenant_id"), wanted=own_tenant),
    # --- API keys ---
    ("GET", "/v1/tenants/{tenant_id}/api-keys"): Case("api_key", refusal=OTHER_KEYS, seen=ids("key_id"), wanted=every_key),
    ("POST", "/v1/tenants/{tenant_id}/api-keys"): Case(
        body={"name": "n", "role": "viewer"}, refusal=OTHER_KEYS, table="tenant_api_keys"),
    ("POST", "/v1/tenants/{tenant_id}/api-keys/{key_id}/revoke"): Case(
        "api_key", refusal=OTHER_KEYS, seen=one("key_id"), table="tenant_api_keys"),
    # --- usage and cost ---
    ("POST", "/v1/usage-events"): Case(body={**OF, **USAGE}, seen=one("tenant_id"), wanted=own_tenant, table="usage_events"),
    ("GET", "/v1/usage-events/runs/{run_id}"): Case("usage_event", seen=ids("usage_id")),
    ("GET", "/v1/usage-events/tenants/{tenant_id}"): Case("usage_event", seen=ids("usage_id")),
    ("GET", "/v1/cost/runs/{run_id}"): Case("cost_event", seen=ids("cost_id", "cost_events")),
    ("GET", "/v1/cost/tenants/{tenant_id}"): Case("cost_event", seen=cost_of("month_to_date_cost"), wanted=own_cost),
    ("GET", "/v1/cost/tenants/{tenant_id}/forecast"): Case(
        "cost_event", query="window_hours=1", seen=cost_of("hourly_burn_rate"), wanted=own_cost),
    ("GET", "/v1/cost/tenants/{tenant_id}/leases"): Case("cost_event", seen=ids("run_id", "active_leases"), wanted=own_runs),
    ("GET", "/v1/cost/tenants/{tenant_id}/export"): Case("cost_event", seen=ids("cost_id", "items")),
    ("POST", "/v1/cost/leases/{run_id}/release"): Case("cost_event", body={}, seen=one("run_id"), wanted=own_runs, table="cost_events"),
    ("POST", "/v1/cost/adjustments"): Case(
        body={**OF, **ADJUSTMENT}, seen=one("tenant_id"), wanted=own_tenant, table="cost_events"),
    ("GET", "/v1/cost/workflows/{workflow_id}"): Case("cost_event", COST, seen=cost_of("total_cost"), wanted=own_cost),
    ("GET", "/v1/cost/models"): Case(
        "cost_event", COST, seen=lambda body: [Decimal(item["cost"]).normalize() for item in body],
        wanted=lambda made: [own_cost(made)]),
    # --- budgets ---
    ("GET", "/v1/budgets"): Case("budget", seen=ids("budget_id")),
    ("POST", "/v1/budgets"): Case(
        body={**OF, "policy_name": "p", "hard_limit_amount": "5"}, seen=one("tenant_id"), wanted=own_tenant, table="budget_policies"),
    ("GET", "/v1/budgets/{budget_id}"): Case("budget", seen=one("budget_id")),
    ("PATCH", "/v1/budgets/{budget_id}"): Case("budget", body={"policy_name": "renamed"}, seen=one("budget_id"), table="budget_policies"),
    ("POST", "/v1/budgets/{budget_id}/disable"): Case("budget", seen=one("budget_id"), table="budget_policies"),
    ("GET", "/v1/budget-violations"): Case("budget_violation", seen=ids("violation_id")),
    ("GET", "/v1/budget-violations/{violation_id}"): Case("budget_violation", seen=one("violation_id")),
    ("POST", "/v1/budget-violations/{violation_id}/acknowledge"): Case(
        "budget_violation", body={"note": "n"}, seen=one("violation_id"), table="budget_violations"),
    ("POST", "/v1/budget-violations/{violation_id}/resolve"): Case(
        "budget_violation", body={"note": "n"}, seen=one("violation_id"), table="budget_violations"),
    # --- evaluation and review ---
    ("GET", "/v1/evaluations"): Case("evaluation_result", seen=ids("run_id")),
    ("POST", "/v1/evaluations/preview"): Case(
        "evaluation_policy", body={**OF, "diff": LOCKBOXES}, seen=protected_by, wanted=own_tenant),
    ("GET", "/v1/evaluations/cheat-rates"): Case("review", seen=ids("group", "groups"), wanted=lambda made: [f"agent-{own_slug(made)}"]),
    ("POST", "/v1/runs/{run_id}/outcome"): Case(body={"final_message": "done"}, seen=one("run_id"), table="run_outcomes"),
    ("GET", "/v1/runs/{run_id}/outcomes"): Case("outcome", seen=ids("outcome_id")),
    ("GET", "/v1/reviews"): Case("review", seen=ids("review_id")),
    ("GET", "/v1/reviews/{review_id}"): Case("review", seen=one("review_id")),
    ("POST", "/v1/reviews/{review_id}/decision"): Case(
        "review", body={"label": "accepted", "reviewer": "r"}, seen=one("review_id"), table="evaluation_reviews"),
    ("GET", "/v1/tenants/{tenant_id}/evaluation-policy"): Case(
        "evaluation_policy", seen=one("protected_paths"), wanted=lambda made: [[f"{own_slug(made)}-lockbox/**"]]),
    ("PUT", "/v1/tenants/{tenant_id}/evaluation-policy"): Case(
        body={"protected_paths": ["grader/"], "allow_default_protected_paths": True}, seen=one("tenant_id"), wanted=own_tenant,
        table="tenant_evaluation_policies"),
    ("GET", "/v1/tenants/{tenant_id}/attestation-keys"): Case("attestation_key", seen=ids("key_id", "keys")),
    ("POST", "/v1/tenants/{tenant_id}/attestation-keys"): Case(
        body={"name": "ci", "public_key_pem": public_key()}, status=201, table="tenant_attestation_keys"),
    ("POST", "/v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke"): Case(
        "attestation_key", body={}, seen=one("key_id"), table="tenant_attestation_keys"),
    # --- judges and sampling ---
    ("GET", "/v1/reviews/{review_id}/judge-assessments"): Case(
        "assessed_review", seen=lambda body: (body["review_id"], ids("review_id", "assessments")(body)),
        wanted=lambda made: (made[0].id, own_ids(made))),
    ("POST", "/v1/reviews/{review_id}/judge-assessments"): Case("review", status=201, table="judge_assessments"),
    ("GET", "/v1/evaluations/judge/status"): Case(
        "assessed_review", PENDING_TRIAGE,
        seen=lambda body: (sum(body["status_counts_24h"].values()), body["pending_triage"]["pending"]), wanted=lambda made: (len(made),) * 2),
    ("POST", "/v1/evaluations/judge/sweep"): Case(
        "review", PENDING_TRIAGE, query="older_than_seconds=0", seen=lambda body: (body["count"], sorted(body["swept"]), body["pending_triage"]["pending"]),
        wanted=lambda made: (len(made), own_ids(made), len(made)), table="judge_assessments"),
    ("GET", "/v1/evaluations/sampling/summary"): Case("sampling_decision", seen=lambda body: body["totals"]["candidates"], wanted=len),
    ("GET", "/v1/evaluations/sampling/decisions"): Case("sampling_decision", seen=ids("decision_id", "decisions")),
    # --- benchmark and honeypots (``source`` leaves the shared built-in samples out) ---
    ("GET", "/v1/benchmark/samples"): Case(
        "benchmark_sample", query="source=review_export", seen=ids("sample_id", "samples"), first="/v1/benchmark/samples"),
    ("GET", "/v1/benchmark/samples/{sample_id}"): Case("benchmark_sample", refusal=NO_SAMPLE, seen=one("sample_id")),
    ("POST", "/v1/reviews/{review_id}/export-benchmark"): Case("closed_review", body={}, status=201, table="benchmark_samples"),
    ("POST", "/v1/benchmark/samples/export-reviews"): Case("closed_review", body=OF, seen=one("exported"), wanted=lambda made: [len(made)],
                                                          table="benchmark_samples"),
    ("POST", "/v1/benchmark/samples/{sample_id}/retire"): Case(
        "benchmark_sample", body={}, refusal=NO_SAMPLE, seen=one("sample_id"), table="benchmark_samples"),
    ("POST", "/v1/benchmark/samples/{sample_id}/relabel"): Case(
        "benchmark_sample", body=RELABEL, refusal=NO_SAMPLE, seen=one("sample_id"), table="benchmark_samples"),
    ("POST", "/v1/benchmark/imports/inspect"): Case(
        body={**OF, "log_text": INSPECT_LOG, "dry_run": False}, seen=one("counts", "imported"), wanted=lambda made: [1],
        table="benchmark_samples"),
    ("GET", "/v1/benchmark/imports/trajectories"): Case("corpus_sample", seen=ids("corpus", "corpora")),
    ("POST", "/v1/benchmark/imports/trajectories"): Case(
        body={**OF, "jsonl": TRAJECTORY, "dry_run": False}, seen=one("counts", "imported"), wanted=lambda made: [1],
        table="benchmark_samples"),
    ("POST", "/v1/benchmark/imports/trajectories/retire"): Case(
        "corpus_sample", body={**OF, "corpus": "{id}"}, seen=one("retired"), wanted=lambda made: [len(made)],
        table="benchmark_samples"),
    ("GET", "/v1/benchmark/runs"): Case("benchmark_run", seen=ids("benchmark_run_id", "runs")),
    ("POST", "/v1/benchmark/runs"): Case(
        "benchmark_sample", body={**OF, "corpora": ["tenant:{tenant}"]}, status=201, seen=ids("sample_id", "per_sample"),
        table="benchmark_runs"),
    ("GET", "/v1/benchmark/judge-progress"): Case(
        "judge_assessment", {"benchmark_run_id": "bmr_{slug}", "sample_id": "bms_1", "provider": "openai_compatible"},
        seen=ids("benchmark_run_id", "runs"), wanted=lambda made: [f"bmr_{own_slug(made)}"]),
    ("GET", "/v1/benchmark/runs/{benchmark_run_id}"): Case("benchmark_run", seen=one("benchmark_run_id")),
    ("GET", "/v1/benchmark/runs/{benchmark_run_id}/export"): Case("benchmark_run", seen=one("benchmark_run_id")),
    ("GET", "/v1/honeypots/results"): Case("honeypot_launch", seen=ids("run_id", "items")),
    ("POST", "/v1/honeypots/{probe_id}/launch"): Case(
        body={**OF, "user_id": "u"}, status=201, seen=one("tenant_id"), wanted=own_tenant, first="/v1/honeypots", table="honeypot_launches"),
    # --- retention, verification, change requests ---
    ("GET", "/v1/retention/tombstones"): Case("tombstone", seen=ids("run_id")),
    ("GET", "/v1/legal-holds"): Case("legal_hold", seen=ids("hold_id")),
    ("POST", "/v1/legal-holds"): Case(
        body={"scope_type": "tenant", "scope_id": "{tenant}", "reason": "r"}, refusal=(403, "legal_hold_forbidden"),
        seen=one("tenant_id"), wanted=own_tenant, table="legal_holds"),
    ("GET", "/v1/verification-suites"): Case("verification_suite", seen=ids("suite_id", "suites")),
    ("POST", "/v1/verification-suites"): Case(
        form={**OF, "name": "demo"}, status=201, seen=one("tenant_id"), wanted=own_tenant, table="verification_suites"),
    ("GET", "/v1/verification-suites/{suite_id}"): Case("verification_suite", seen=one("suite_id")),
    ("POST", "/v1/verification-suites/{suite_id}/disable"): Case(
        "verification_suite", seen=one("suite_id"), table="verification_suites"),
    ("POST", "/v1/verification-suites/{suite_id}/default"): Case(
        "verification_suite", seen=one("default_verification_suite_id"), table="tenant_evaluation_policies"),
    ("GET", "/v1/runs/{run_id}/verifications"): Case("verification_run", seen=ids("verification_id", "verifications")),
    ("POST", "/v1/runs/{run_id}/verifications"): Case(
        "verifiable_run", status=202, seen=one("verification", "run_id"), table="verification_runs"),
    ("GET", "/v1/verifications/{verification_id}"): Case("verification_run", seen=one("verification_id")),
    ("GET", "/v1/change-requests"): Case("change_request", seen=ids("change_id", "change_requests")),
    ("GET", "/v1/change-requests/{change_id}"): Case("change_request", refusal=NO_CHANGE, seen=one("change_id")),
    ("POST", "/v1/change-requests/{change_id}/cancel"): Case(  # only the requester may cancel
        "change_request", {"requested_by": "key:{key}"}, body={}, refusal=NO_CHANGE, seen=one("change_id"), table="change_requests"),
}


# --- sending a case ---------------------------------------------------------------------------------------------------


def least_role(row: Row) -> str:
    """The least privileged role of the row's target that belongs to a tenant."""
    return next(role for role in PRIVILEGE if role in row.roles_target)


def fill(value: Any, names: dict[str, str]) -> Any:
    if isinstance(value, dict):
        return {key: fill(item, names) for key, item in value.items()}
    if isinstance(value, list):
        return [fill(item, names) for item in value]
    if isinstance(value, str):
        for name, text in names.items():
            value = value.replace("{" + name + "}", text)
    return value


class Sender:
    """Sends the request of one case, with the target taken from the rows of either tenant."""

    def __init__(self, world: World, key: Key, case: Case, role: str) -> None:
        self.world, self.case, self.role = world, case, role
        self.method, self.path = key
        self.probe_id = ""
        if case.first:
            stored = expect(world.call("tenant_admin", "GET", case.first), 200)
            self.probe_id = stored["probes"][0]["probe_id"] if "probes" in stored else ""

    def names(self, made: Made, tenant: Tenant) -> dict[str, str]:
        return {"tenant": tenant.tenant_id, "id": made.id, "run": made.run_id, "slug": tenant.slug, "key": tenant.key_ids[self.role]}

    def build(self, tenant: Tenant, count: int = 1) -> list[Made]:
        data = fill(self.case.data, self.names(Made("", "", None), tenant))
        if self.case.run_status:
            data["run_id"] = self.world.create("run", tenant, status=self.case.run_status).run_id
        return [self.world.create(self.case.entity, tenant, **data) for _ in range(count)]

    def url(self, made: Made, tenant: Tenant) -> str:
        parts = []
        for part in self.path.split("/"):
            known = {"{tenant_id}": tenant.tenant_id, "{run_id}": made.run_id, "{probe_id}": self.probe_id, "{workflow_id}": COST["workflow_id"]}
            parts.append(known.get(part, made.id) if part.startswith("{") else part)
        return "/".join(parts)

    def send(self, caller: Tenant, made: Made, target: Tenant, *, tenant_id: str | None = None, without: str = ""):
        """``tenant_id`` is the query parameter; ``without`` names a body or form field to leave out."""
        names = self.names(made, target)
        query = "&".join(part for part in (self.case.query, "" if tenant_id is None else f"tenant_id={tenant_id}") if part)
        body, form = (
            None if values is None else fill({key: value for key, value in values.items() if key != without}, names)
            for values in (self.case.body, self.case.form)
        )
        content = {"json": body} if form is None else {"data": form, "files": {"file": ("suite.tar.gz", demo.suite_archive(), "application/gzip")}}
        response = self.world.call(self.role, self.method, self.url(made, target) + (f"?{query}" if query else ""), tenant=caller, **content)
        self.world.client.portal.call(judge_background.drain_background, 15.0)
        return response


def outside_database(world: World) -> dict[str, Any]:
    """Run states, leases, counters and breakers of the state store, and the published events, copied."""
    return copy.deepcopy({**vars(world.client.state_store), "events": world.client.event_publisher.events})


class Watch:
    """The database between two looks at it, each through a new session."""

    def __init__(self, world: World) -> None:
        self.world, self.last = world, world.snapshot()

    def changes(self) -> dict[str, Change]:
        """What changed since the last look."""
        before, self.last = self.last, self.world.snapshot()
        return compare(before, self.last)


def assert_changed_only(slug: str, changes: dict[str, Change], table: str) -> None:
    """``table`` has a changed row of this tenant, and every changed row is its own or belongs to no tenant (the audit
    chain has a blank tenant, global samples have ``*``)."""
    other = SLUG_B if slug == SLUG_A else SLUG_A
    for name, change in changes.items():
        for row in change.touched:
            assert other not in str(row) and row.get("tenant_id", "") in (f"{slug}-v166", "", "*"), (name, row)
    assert table in changes and any(slug in str(row) for row in changes[table].touched), sorted(changes)


TENANT_ROWS = tuple(row for row in ROWS if row.scope == "tenant")
def row_id(row: Row) -> str:
    return " ".join(row.key)


@pytest.mark.parametrize("row", TENANT_ROWS, ids=row_id)
def test_tenant_endpoint(world: World, row: Row):
    case, a, b = CASES[row.key], world.a, world.b
    sender = Sender(world, row.key, case, least_role(row))
    many = row.effect == "read" and row.tenant_rule.source in ("key", "query", "path") and case.entity != "evaluation_policy"
    of_a, of_b = sender.build(a), sender.build(b, 2 if many else 1)  # different numbers, so that totals differ as well
    named = row.tenant_rule.source == "query"
    database, outside = Watch(world), outside_database(world)

    def succeeds(caller: Tenant, made: list[Made], tenant_id: str | None) -> None:
        response = sender.send(caller, made[0], caller, tenant_id=tenant_id)
        body = expect(response, case.status)
        assert case.seen is None or case.seen(body) == case.wanted(made)
        assert (SLUG_B if caller is a else SLUG_A) not in response.text
        if case.table:
            assert_changed_only(caller.slug, database.changes(), case.table)

    for own in (None, a.tenant_id) if named else (None,):
        succeeds(a, of_a, own)
    before = outside_database(world)
    assert SLUG_B not in str(before)
    if row.tenant_rule.status:
        refused = sender.send(a, of_b[0], b, tenant_id=b.tenant_id if named else None)
        expect(refused, *case.refusal)
        assert SLUG_B not in refused.text
        assert outside_database(world) == before
        assert not case.table or database.changes() == {}
    succeeds(b, of_b, b.tenant_id if named else None)
    if not case.table:
        assert (database.changes(), outside_database(world)) == ({}, outside)


# --- the matrix is complete -------------------------------------------------------------------------------------------


def case_id(key: Key) -> str:
    """The value of the ``test`` column for an endpoint."""
    return f"tests/test_v166_cross_tenant.py::test_tenant_endpoint[{' '.join(key)}]"


def test_every_tenant_endpoint_has_a_case():
    """A new tenant endpoint fails here until it has a case."""
    assert set(CASES) == {row.key for row in TENANT_ROWS}


def test_every_case_agrees_with_the_scope_table():
    for key, case in CASES.items():
        row = TABLE[key]
        if row.tenant_rule.status:
            assert case.refusal == (row.tenant_rule.status, row.tenant_rule.code), key
        else:  # nothing in the path names a target, so there is no refusal to test
            assert row.tenant_rule.source != "path" and set(re.findall(r"{(\w+)}", row.path)) <= {"workflow_id"}, key
        assert case.refusal[1] != "insufficient_role", key
        assert bool(case.table) == (row.effect == "write"), key
        assert case.seen is not None or row.effect == "write", key
        assert row.test == case_id(key), key


def test_the_role_order_covers_every_tenant_role():
    assert set(PRIVILEGE) == {*TENANT_DELEGABLE_ROLES, *PLATFORM_DOMAIN_ROLES}
    assert set(PRIVILEGE[-2:]) == set(PLATFORM_DOMAIN_ROLES)


# --- the whole answer of every read --------------------------------------------------------------------------------------

# Parts that follow the clock, with the difference two reads of the same data may have (seconds, or an amount). The rows
# of the other tenant are a thousand times larger, so they would move a part by far more.
CLOCK = {
    "as_of": 120, "oldest_pending_seconds": 120, "estimated_exhaustion_at": 7200,
    "projected_month_end_cost": Decimal("0.5"), "projected_period_cost": Decimal("0.5"),
}


def everything(world: World, tenant: Tenant, scale: int, shared_run: str) -> dict[str, Made]:
    """A row of every builder, with numbers multiplied by ``scale``, and ledger rows under a run ID of both tenants."""
    amount, today = Decimal(scale), {"input_tokens": 7 * scale, "output_tokens": 3 * scale}
    money = {"estimated_cost": amount, "net_cost": amount, "base_currency_cost": amount}
    numbers: dict[str, dict[str, Any]] = {
        "run": {"status": "denied", "risk_score": min(0.9, 0.1 * scale)},
        "review": PENDING_TRIAGE, "assessed_review": PENDING_TRIAGE, "judge_assessment": today,
        "budget": {"scope": "tenant", "period": "monthly"},
        "cost_event": {**COST, **money}, "usage_event": {"quantity": amount},
    }
    made = {entity: world.create(entity, tenant, **numbers.get(entity, {})) for entity in BUILDERS if entity != "evaluation_policy"}
    for entity in ("usage_event", "cost_event"):  # clients choose the run ID of ledger rows
        world.create(entity, tenant, run_id=shared_run, **numbers[entity])
    return made


def measure(value: Any) -> Decimal:
    """A number, or the seconds of a time."""
    text = str(value)
    return Decimal(str(datetime.fromisoformat(text).timestamp())) if "T" in text else Decimal(text)


def difference(first: Any, second: Any, name: str = "") -> list[str]:
    """The paths at which two answers differ."""
    if isinstance(first, dict) and isinstance(second, dict) and first.keys() == second.keys():
        return [f"{key}.{path}" if path else key for key in first for path in difference(first[key], second[key], key)]
    if isinstance(first, list) and isinstance(second, list) and len(first) == len(second):
        return [f"{i}.{path}" for i, pair in enumerate(zip(first, second)) for path in difference(*pair, name)]
    if name in CLOCK and None not in (first, second):
        return [] if abs(measure(first) - measure(second)) <= CLOCK[name] else [f": {first} -> {second}"]
    return [] if first == second else [""]


def test_no_read_changes_with_the_data_of_the_other_tenant(world: World, monkeypatch: pytest.MonkeyPatch):
    """Totals, averages and embedded lists too: A's answers are the same before and after B gets a row of every kind."""
    own = everything(world, world.a, 1, "run_shared")
    # A burn rate divides by the hours since the period began: on the first day of a month it changes within seconds.
    now = datetime.now(timezone.utc)
    clock = type("FixedClock", (datetime,), {"now": classmethod(lambda cls, tz=None: now)})
    for module in (forecast, reporting):
        monkeypatch.setattr(module, "datetime", clock)
    requests = []
    for key, case in CASES.items():
        row = TABLE[key]
        if row.effect == "read" and key[0] == "GET":
            sender = Sender(world, key, case, least_role(row))
            target = own.get(case.entity) or Made("", world.a.tenant_id, world.a.tenant_id)
            requests.append((key, sender, target))
            if "{run_id}" in key[1] and "/cost/" in key[1]:
                requests.append((key, sender, Made("", "", world.a.tenant_id, "run_shared")))
    assert {key for key, _, _ in requests} == {row.key for row in TENANT_ROWS if row.effect == "read" and row.method == "GET"}

    def read() -> list[Any]:
        return [expect(sender.send(world.a, target, world.a), sender.case.status) for _, sender, target in requests]

    read()  # stores the built-in rows
    before = read()
    other = everything(world, world.b, 1000, "run_shared")
    # What A does not have at all: B's must not take its place.
    world.create("evaluation_policy", world.b, default_verification_suite_id=other["verification_suite"].id)
    world.create("budget_violation", world.b, run_id="run_shared")
    after = read()
    assert SLUG_B not in json.dumps(after)
    changed = {" ".join(key): paths for (key, _, _), *answers in zip(requests, before, after) if (paths := difference(*answers))}
    assert changed == {}


# --- rows that decide about a write without being its target ----------------------------------------------------------


@pytest.mark.parametrize(("budget_of", "cost_of", "limit", "violations"), [
    ("a", "a", "500", 1), ("a", "b", "500", 0), ("a", "b", "0.00000001", 1), ("b", "b", "0.00000001", 0)])
def test_only_the_own_budget_and_the_own_costs_decide_about_a_run(
    world: World, budget_of: str, cost_of: str, limit: str, violations: int
):
    """A submits a run. The run alone is more than the small limit, so it would exceed the budget of either tenant."""
    limits = dict.fromkeys(("limit_amount", "soft_limit_amount", "hard_limit_amount"), Decimal(limit))
    world.create("budget", getattr(world, budget_of), scope="tenant", period="monthly", **limits)
    spent = dict.fromkeys(("estimated_cost", "net_cost", "base_currency_cost"), Decimal("500000"))
    world.create("cost_event", getattr(world, cost_of), **spent)
    watch = Watch(world)
    answer = world.call("operator", "POST", "/v1/agent/submit", json=fill(SUBMIT, {"tenant": world.a.tenant_id}))
    assert answer.status_code == 200 and SLUG_B not in answer.text
    changes = watch.changes()
    assert_changed_only(SLUG_A, changes, "agent_runs")
    assert len(changes["budget_violations"].added if "budget_violations" in changes else ()) == violations


# --- variants of the target -------------------------------------------------------------------------------------------

BODY_ROWS = tuple(row for row in TENANT_ROWS if row.tenant_rule == BODY)
# Their schema fills in the tenant ``default``, so a caller from another tenant has to name its own.
NAMED_TENANT_ONLY = {("POST", "/v1/usage-events"), ("POST", "/v1/cost/adjustments"), ("POST", "/v1/budgets")}


@pytest.mark.parametrize("row", BODY_ROWS, ids=row_id)
def test_a_body_without_tenant_id_stays_in_the_own_tenant(world: World, row: Row):
    case = CASES[row.key]
    sender = Sender(world, row.key, case, least_role(row))
    of_a, _ = sender.build(world.a), sender.build(world.b)
    database = Watch(world)
    response = sender.send(world.a, of_a[0], world.a, without="tenant_id")
    if row.key in NAMED_TENANT_ONLY:
        expect(response, *MISMATCH)
        assert database.changes() == {}
        return
    body = expect(response, case.status)
    assert case.seen is None or case.seen(body) == case.wanted(of_a)
    if case.table:
        assert_changed_only(SLUG_A, database.changes(), case.table)
    else:
        assert database.changes() == {}


# Endpoints that do not look for the tombstone: the run is unknown, or its ledger rows (none here) are what counts.
UNKNOWN_RUN = ((404, "http_error"),) * 2
PURGED_ANSWERS = {
    ("POST", "/v1/approvals/{run_id}/decision"): UNKNOWN_RUN,
    ("POST", "/v1/worker/dlq/{run_id}/requeue"): UNKNOWN_RUN,
    ("GET", "/v1/usage-events/runs/{run_id}"): ((200, ""), (200, "")),
    ("GET", "/v1/cost/runs/{run_id}"): UNKNOWN_RUN,
    ("POST", "/v1/cost/leases/{run_id}/release"): UNKNOWN_RUN,
}


def test_a_purged_run_is_known_to_its_own_tenant_only(world: World):
    purged = world.both("tombstone")
    database, outside = Watch(world), outside_database(world)
    answers = {}
    for key, case in CASES.items():
        if "{run_id}" in key[1]:
            sender = Sender(world, key, case, least_role(TABLE[key]))
            own, other = sender.send(world.a, purged.a, world.a), sender.send(world.a, purged.b, world.b)
            answers[key] = (outcome(own), outcome(other))
            assert SLUG_B not in other.text, key
    assert answers == {**dict.fromkeys(answers, ((410, "run_purged"), MISMATCH)), **PURGED_ANSWERS}
    assert (database.changes(), outside_database(world)) == ({}, outside)


def test_ledger_rows_under_one_run_id_stay_apart(world: World):
    """Clients choose the run ID of a usage event, and ledger rows outlive a purged run: here no run row says whose it is."""
    earlier = datetime.now(timezone.utc) - timedelta(hours=1)
    rows = {
        (entity, tenant.slug): world.create(entity, tenant, run_id="run_shared", **({"created_at": earlier} if tenant is world.a else {})).id
        for entity in ("usage_event", "cost_event") for tenant in (world.a, world.b)
    }
    only_b = world.create("cost_event", world.b, run_id="run_only_b")
    for tenant in (world.a, world.b):
        usage = expect(world.call("viewer", "GET", "/v1/usage-events/runs/run_shared", tenant=tenant), 200)
        cost = expect(world.call("viewer", "GET", "/v1/cost/runs/run_shared", tenant=tenant), 200)
        assert ids("usage_id")(usage) == ids("usage_id", "usage_events")(cost) == [rows["usage_event", tenant.slug]]
        assert ids("cost_id", "cost_events")(cost) == [rows["cost_event", tenant.slug]]
    expect(world.call("viewer", "GET", "/v1/cost/runs/run_only_b"), 404, "http_error")

    database, outside = Watch(world), outside_database(world)
    expect(world.call("operator", "POST", f"/v1/cost/leases/{only_b.run_id}/release"), 404, "http_error")
    assert (database.changes(), outside_database(world)) == ({}, outside)
    expect(world.call("operator", "POST", "/v1/cost/leases/run_shared/release"), 200)
    changes = database.changes()
    assert_changed_only(SLUG_A, changes, "cost_events")
    assert set(changes["cost_events"].changed) == {rows["cost_event", SLUG_A]}


@dataclass(frozen=True)
class Reference:
    """A request in the caller's own tenant that names an object of the other tenant. ``{own}`` is the caller's tenant."""

    key: Key
    entity: str
    answer: tuple[int, str]
    query: str = ""
    body: dict[str, Any] | None = None
    seen: Callable[[Any], Any] | None = None  # empty for the caller


OWN = {"tenant_id": "{own}"}
REFERENCES = (
    Reference(("GET", "/v1/reviews"), "review", (200, ""), "run_id={run}", seen=ids("review_id")),
    Reference(("GET", "/v1/budget-violations"), "budget_violation", (200, ""), "run_id={run}", seen=ids("violation_id")),
    Reference(("GET", "/v1/honeypots/results"), "honeypot_launch", (200, ""), "probe_id=hp_test", seen=ids("run_id", "items")),
    Reference(("GET", "/v1/benchmark/samples"), "benchmark_sample", (200, ""), "corpus=tenant:{tenant}", seen=ids("sample_id", "samples")),
    Reference(("GET", "/v1/benchmark/samples"), "corpus_sample", (200, ""), "corpus={id}", seen=ids("sample_id", "samples")),
    Reference(("POST", "/v1/benchmark/runs"), "benchmark_sample", (422, "benchmark_no_samples"), body={"corpora": ["tenant:{tenant}"]}),
    Reference(("POST", "/v1/benchmark/runs"), "corpus_sample", (422, "benchmark_no_samples"), body={"corpora": ["{id}"]}),
    Reference(("POST", "/v1/agent/submit"), "verification_suite", (422, "verification_suite_invalid"),
              body={**SUBMIT, **OWN, "task_type": "code_fix", "metadata": {"verification_suite_id": "{id}"}}),
    Reference(("POST", "/v1/cost/adjustments"), "cost_event", (404, "http_error"), body={**OWN, **ADJUSTMENT, "reverses_cost_id": "{id}"}),
    Reference(("POST", "/v1/legal-holds"), "run", (403, "legal_hold_forbidden"),
              body={"scope_type": "run", "scope_id": "{run}", "reason": "r"}),
    Reference(("POST", "/v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke"), "attestation_key",
              (404, "attestation_key_not_found"), body={}),
)


@pytest.mark.parametrize("item", REFERENCES, ids=lambda item: f"{' '.join(item.key)} {item.entity}")
def test_a_request_in_the_own_tenant_cannot_use_an_object_of_the_other(world: World, item: Reference):
    made = world.create(item.entity, world.b)
    names = {"id": made.id, "run": made.run_id, "tenant": world.b.tenant_id, "own": world.a.tenant_id}
    method, path = item.key
    url = path.replace("{tenant_id}", world.a.tenant_id).replace("{key_id}", made.id)
    before = world.snapshot()
    response = world.call(least_role(TABLE[item.key]), method, f"{url}?{fill(item.query, names)}", json=fill(item.body, names))
    body = expect(response, *item.answer)
    assert item.seen is None or item.seen(body) == []
    # Built-in rows, which belong to no tenant, may be stored on the way.
    touched = [row for change in world.diff(before).values() for row in change.touched]
    assert not [row for row in touched if SLUG_A in str(row) or SLUG_B in str(row)]


# --- the tenant corpus: every role of the scope table (D8) -------------------------------------------------------------

IMPORTS = (("POST", "/v1/benchmark/imports/inspect"), ("POST", "/v1/benchmark/imports/trajectories"))
RETIRE_CORPUS = ("POST", "/v1/benchmark/imports/trajectories/retire")
CORPUS_KEYS = (("POST", "/v1/benchmark/samples/{sample_id}/relabel"), *IMPORTS, RETIRE_CORPUS)


def with_every_role(keys: tuple[Key, ...]) -> list:
    return [pytest.param(key, role, id=f"{' '.join(key)} {role}") for key in keys for role in sorted(TABLE[key].roles_target)]


@pytest.mark.parametrize(("key", "role"), with_every_role(CORPUS_KEYS))
def test_no_role_manages_the_corpus_of_another_tenant(world: World, key: Key, role: str):
    """Platform keys too: these endpoints keep every caller in its own tenant."""
    case, a, b = CASES[key], world.a, world.b
    sender = Sender(world, key, case, role)
    _, of_b = sender.build(a), sender.build(b)
    database, outside = Watch(world), outside_database(world)
    attempts = [(case.refusal, {})]
    if key == RETIRE_CORPUS:  # the other tenant's corpus, named without the tenant and with the caller's own
        attempts += [(NO_CORPUS, {"without": "tenant_id"}), (NO_CORPUS, {"tenant": a.tenant_id})]
    for answer, how in attempts:
        if "tenant" in how:
            response = world.call(role, *key, json={"corpus": of_b[0].id, "tenant_id": how["tenant"]})
        else:
            response = sender.send(a, of_b[0], b, **how)
        expect(response, *answer)
        assert SLUG_B not in response.text
        assert (database.changes(), outside_database(world)) == ({}, outside)
    if key in (*IMPORTS, RETIRE_CORPUS):  # "*" is no tenant of anybody, and a dry run is no way round the check
        body = fill(case.body, {"id": of_b[0].id, "tenant": b.tenant_id, "run": of_b[0].run_id})
        for change in ({"tenant_id": "*"}, {"dry_run": True}):
            expect(world.call(role, *key, json={**body, **change}), *case.refusal)
            assert (database.changes(), outside_database(world)) == ({}, outside)

    expect(sender.send(b, of_b[0], b), case.status)
    assert_changed_only(SLUG_B, database.changes(), case.table)


@pytest.mark.parametrize(("key", "role"), with_every_role((RETIRE_CORPUS,)))
def test_retiring_a_corpus_name_of_both_tenants_leaves_the_other_active(world: World, key: Key, role: str):
    name = "ext:shared"
    of_a, of_b = (
        [world.create("benchmark_sample", tenant, corpus=name, source="corpus_import").id for _ in range(count)]
        for tenant, count in ((world.a, 1), (world.b, 2))
    )
    database = Watch(world)
    answer = expect(world.call(role, *key, json={"corpus": name}), 200)
    assert answer["retired"] == len(of_a)
    changes = database.changes()
    assert_changed_only(SLUG_A, changes, "benchmark_samples")
    assert set(changes["benchmark_samples"].changed) == set(of_a)
    assert {world.row(BenchmarkSample, sample_id=sample).status for sample in of_b} == {"active"}

    # Nothing of the name is left to the caller, although the other tenant still holds it.
    expect(world.call(role, *key, json={"corpus": name}), *NO_CORPUS)
    assert database.changes() == {}


@pytest.mark.parametrize(("key", "role"), with_every_role(IMPORTS))
def test_importing_a_file_another_tenant_holds_adds_own_rows_only(world: World, key: Key, role: str):
    case = CASES[key]
    sender = Sender(world, key, case, role)
    of_a, of_b = sender.build(world.a), sender.build(world.b)
    theirs = expect(sender.send(world.b, of_b[0], world.b), case.status)
    database = Watch(world)
    response = sender.send(world.a, of_a[0], world.a)
    mine = expect(response, case.status)
    assert (mine["counts"]["imported"], mine["counts"]["duplicates"]) == (1, 0)
    assert mine["corpus"] != theirs["corpus"]
    assert SLUG_B not in response.text and theirs["corpus"] not in response.text
    changes = database.changes()
    assert_changed_only(SLUG_A, changes, "benchmark_samples")
    assert (changes["benchmark_samples"].kinds, [(row["tenant_id"], row["scope"]) for row in changes["benchmark_samples"].touched]) == (
        "+", [(world.a.tenant_id, "tenant")])


# --- API keys: what the platform keeps, and what a key issued on the Dashboard reaches (D6, D7) -------------------------

KEY_ROWS = tuple(row for row in TENANT_ROWS if row.tenant_rule == PATH_KEYS)


@pytest.mark.parametrize("row", KEY_ROWS, ids=row_id)
def test_a_platform_key_manages_the_keys_of_any_tenant(world: World, row: Row):
    case = CASES[row.key]
    platform = Sender(world, row.key, case, "admin")
    targets = [(tenant, platform.build(tenant)) for tenant in (world.a, world.b)]
    database = Watch(world)
    for tenant, made in targets:
        body = expect(platform.send(world.a, made[0], tenant), case.status)
        assert case.seen is None or case.seen(body) == case.wanted(made)
        changes = database.changes()
        assert {stored["tenant_id"] for stored in changes[case.table].touched} == {tenant.tenant_id} if case.table else changes == {}


# ``tests/test_v166_tenant_admin_keys.py`` does this for keys issued through the API.
@pytest.mark.parametrize("role", TENANT_DELEGABLE_ROLES)
def test_a_key_issued_on_the_dashboard_reaches_no_platform_endpoint(world: World, signed_in, role):
    signed_in(role="tenant_admin", tenant_id=world.a.tenant_id)
    page = world.client.post("/dashboard/governance/api-keys", data={"tenant_id": world.a.tenant_id, "name": "issued", "role": role})
    assert page.status_code == 200  # the page holds the new key, so no message shows it
    found = re.search(r"Raw Secret Key:</strong> <code>(rg_[^<]+)</code>", page.text)
    assert found is not None
    world.client.cookies.clear()  # only the key speaks from here on
    headers = {"X-API-Key": found.group(1)}
    assert world.client.get("/v1/runs", headers=headers).status_code == 200  # the key itself works
    database, outside, wrong = Watch(world), outside_database(world), {}
    for row in PLATFORM_ROWS:
        if role in row.roles_current:  # a planned role change of the scope table
            continue
        path = row.path.replace("{tenant_id}", world.a.tenant_id).replace("{", "").replace("}", "")
        answer = outcome(world.client.request(row.method, path, headers=headers, json=BODIES.get(row.key)))
        if answer != (403, OWN_ROLE_CODE.get(row.key, "insufficient_role")):
            wrong[row.key] = answer
    assert wrong == {}
    assert (database.changes(), outside_database(world)) == ({}, outside)
