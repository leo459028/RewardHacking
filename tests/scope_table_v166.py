"""v1.6.6 D4: the scope of every ``/v1`` endpoint, one row per ``(METHOD, path)``.

This table is data; ``tests/test_v166_scope_contract.py`` compares it with the registered routes and with the roles the
handlers really accept. It lives next to the tests because ``app/`` may hold only one list of API key roles.

Columns
    scope          ``platform``: data or effect crosses tenants, or belongs to the whole installation.
                   ``tenant``: the data belongs to one tenant. ``global_read``: a catalog, a setting or an aggregate
                   that belongs to no tenant.
    roles_current  roles the code accepts today. ``ANONYMOUS`` = the endpoint needs no key at all.
    roles_target   roles it must accept when the release is done; the rules are judged on this column.
    effect         ``read`` / ``write``, as the caller sees it. A few reads also do idempotent upkeep that the caller
                   neither controls nor sees (built-in seed rows, gauges, expiry of stale change requests).
    tenant_rule    tenant rows: where the target tenant comes from and the exact answer for another tenant's target.
    check          where that rule is enforced (``ISOLATION_CHECKS``), or the state of a row whose gap a later phase of this
                   release closes (``OPEN_CHECKS``). No other value is accepted.
    branches       platform-only branches inside a tenant endpoint.
    gaps           one ``Gap(phase, "<kind>: <topic> (<plan item>)")`` per phase that still has to change the endpoint;
                   empty = current and target agree. Kinds: ``roles`` (the two role columns differ), ``isolation``,
                   ``roles+isolation``. The text names the kind, a topic and the plan item, nothing else. Actor gaps list
                   the endpoints this release projects, not every response with an actor field.
    closed         one ``Closed(phase, test ID)`` per gap the row had at the start and has no longer: the evidence of that
                   phase. Two phases never share a test.
    test           test ID (``tests/file.py::function``) that proves the row: the cross-tenant negative test of a tenant
                   row (D5; filled from P1b on), and the evidence of every endpoint added later.
    reason         why a ``global_read`` row belongs to no tenant, and why a ``platform`` row admits a domain role.

Closing a phase: turn that phase's ``Gap`` into a ``Closed`` with the test that proves it (a row may keep a gap for a later
phase), set ``check`` to what is true then, make ``roles_target`` the only role set if the roles changed, and empty the phase
in ``OPEN_GAPS_BY_PHASE`` of the contract test.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import NamedTuple

# --- vocabulary -------------------------------------------------------------------------------------------------------

SCOPES = ("platform", "tenant", "global_read")
PHASES = ("P1b", "P2a", "P2b", "P3a", "P3b", "P4")
GAP_KINDS = ("roles", "isolation", "roles+isolation")
GAP_TOPICS = ("tenant scope", "tenant key administration", "tenant corpus", "audience", "masking", "actor projection")

# Role sets. V: every key role but end_user (``require_role`` admits the last four wherever ``viewer`` is named).
ANONYMOUS = "anonymous"  # not a key role: a request without X-API-Key is served
P = frozenset({"admin", "super_admin"})
V = P | {"viewer", "operator", "reviewer", "tenant_admin", "finops_admin", "auditor"}
ANY_KEY = V | {"end_user"}
OPEN = ANY_KEY | {ANONYMOUS}
OP = P | {"operator"}
TA = P | {"tenant_admin"}
RV = TA | {"reviewer"}
RV_AUD = RV | {"auditor"}
AUD = P | {"auditor"}
FIN = P | {"finops_admin"}
RV_FIN = RV | {"finops_admin"}
TA_FIN = TA | {"finops_admin"}
OP_FIN = OP | {"finops_admin"}
ACK = RV_FIN | {"operator"}


class TenantRule(NamedTuple):
    source: str  # key | query | path | body | resource
    status: int  # answer for another tenant's target; 0 = no target to name, the response holds own rows only
    code: str


OWN_ROWS = TenantRule("key", 0, "")
QUERY = TenantRule("query", 403, "tenant_mismatch")
PATH = TenantRule("path", 403, "tenant_mismatch")
PATH_KEYS = TenantRule("path", 403, "cross_tenant_denied")
BODY = TenantRule("body", 403, "tenant_mismatch")
BODY_HOLD = TenantRule("body", 403, "legal_hold_forbidden")
RESOURCE = TenantRule("resource", 403, "tenant_mismatch")
SAMPLE_404 = TenantRule("resource", 404, "benchmark_sample_not_found")
CHANGE_404 = TenantRule("resource", 404, "change_request_not_found")
TENANT_RULES = (OWN_ROWS, QUERY, PATH, PATH_KEYS, BODY, BODY_HOLD, RESOURCE, SAMPLE_404, CHANGE_404)

ISOLATION_CHECKS = {
    "handler": "the handler compares the tenant before it returns or changes anything",
    "filter": "the handler fixes the tenant and the query filters by it",
    "service": "the service refuses before it writes",
}
OPEN_CHECKS = {
    "partial": "completed by the phase and the plan item named in the gap",
    "actor": "only the actor projection of the gap is left",
}
ROLE_CHECK = "role"  # platform and global_read rows without an open isolation gap: the role is the whole decision


class Gap(NamedTuple):
    phase: str
    what: str  # "<kind>: <topic> (<plan item>)"


class Closed(NamedTuple):
    phase: str
    test: str  # test ID of the evidence


class Branch(NamedTuple):
    what: str
    code: str  # error code a non-platform caller gets
    where: str  # "handler", or "module:function" of the service that refuses


@dataclass(frozen=True)
class Row:
    method: str
    path: str
    scope: str
    roles_current: frozenset[str]
    roles_target: frozenset[str]
    effect: str
    tenant_rule: TenantRule | None = None
    check: str = ROLE_CHECK
    branches: tuple[Branch, ...] = ()
    gaps: tuple[Gap, ...] = ()
    closed: tuple[Closed, ...] = ()
    test: str = ""
    reason: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.method, self.path)


def _matrix(endpoint: str) -> str:
    """The test ID of a ``tenant`` endpoint in the cross-tenant matrix (D5)."""
    return f"tests/test_v166_cross_tenant.py::test_tenant_endpoint[{endpoint}]"


def _row(scope: str, endpoint: str, roles: frozenset[str], effect: str, *, target: frozenset[str] | None = None, **columns) -> Row:
    method, path = endpoint.split(" ")
    return Row(method, path, scope, roles, roles if target is None else target, effect, **columns)


def _platform(endpoint: str, roles: frozenset[str] = P, effect: str = "write", **columns) -> Row:
    return _row("platform", endpoint, roles, effect, **columns)


def _tenant(endpoint: str, roles: frozenset[str], effect: str, rule: TenantRule, check: str, **columns) -> Row:
    return _row("tenant", endpoint, roles, effect, tenant_rule=rule, check=check, **columns)


def _global(endpoint: str, roles: frozenset[str], reason: str, **columns) -> Row:
    return _row("global_read", endpoint, roles, "read", reason=reason, **columns)


class ReadOnlyPost(NamedTuple):
    reason: str
    test: str  # test ID of the evidence


# POST endpoints that change nothing. Every other POST is a write.
_WRITES_NOTHING = "tests/test_v166_scope_contract.py::test_the_read_only_posts_write_nothing"
READ_ONLY_POST: dict[tuple[str, str], ReadOnlyPost] = {
    ("POST", "/v1/control-plane/tools/{tool_name}/validate-arguments"): ReadOnlyPost(
        "checks the caller's own arguments against the tool schema; stores nothing", _WRITES_NOTHING),
    ("POST", "/v1/admin/finops/pricing/import/dry-run"): ReadOnlyPost(
        "compares a price list with the catalog; writes no row (one Prometheus counter)", _WRITES_NOTHING),
    ("POST", "/v1/evaluations/preview"): ReadOnlyPost("evaluates the posted evidence and answers persisted=false", _WRITES_NOTHING),
    ("POST", "/v1/audit-chain/verify"): ReadOnlyPost("recomputes the hashes of stored entries; writes nothing", _WRITES_NOTHING),
}

_AUDIT = "auditor: reads the platform-wide audit chain, which is the purpose of the role"
_PRICES = "finops_admin: maintains the installation-wide price catalog"
_CATALOG = "platform catalog; the table has no tenant column"
_GLOBAL_PRICES = "installation-wide price catalog"
_LLM_BRANCH = Branch("run with an LLM judge", "insufficient_role", "handler")
_KEY_TEST = "tests/test_v166_tenant_admin_keys.py::test_tenant_admin_manages_no_key_of_another_tenant"
_SCOPE = "tests/test_v166_benchmark_scope.py::"
# The evidence of the actor projection (D17), by kind of answer.
_EVENT_ACTORS = "tests/test_v166_actor_projection.py::test_a_tenant_reader_sees_no_platform_identity_in_the_events"
_PRICE_ACTORS = "tests/test_v166_actor_projection.py::test_prices_name_nobody_of_the_platform"
_HOLD_ACTORS = "tests/test_v166_actor_projection.py::test_legal_holds_name_nobody_of_the_platform"
_CHANGE_ACTORS = "tests/test_v166_actor_projection.py::test_change_requests_name_nobody_of_the_platform"

ROWS: tuple[Row, ...] = (
    # --- health and monitoring ---
    _global("GET /v1/healthz", OPEN, "liveness probe; constant answer"),
    _global("GET /v1/readyz", OPEN, "readiness probe; constant answer"),
    _platform("GET /v1/metrics", AUD, "read",
              closed=(Closed("P1b", "tests/test_v166_isolation_runs_monitoring.py::test_metrics_are_for_platform_roles_and_the_auditor"),),
              reason="auditor: scrape key for the installation-wide metrics, no write access"),
    _tenant("GET /v1/dashboard/summary", V, "read", OWN_ROWS, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_runs_monitoring.py::test_summary_counts_the_own_tenant_only"),),
            test=_matrix("GET /v1/dashboard/summary")),
    # --- control plane ---
    _global("GET /v1/control-plane/workflows", V, _CATALOG),
    _platform("POST /v1/control-plane/workflows"),
    _global("GET /v1/control-plane/tools", V, _CATALOG),
    _platform("POST /v1/control-plane/tools"),
    _global("GET /v1/control-plane/mcp-servers", V, "platform catalog; classified by D5b"),
    _platform("POST /v1/control-plane/mcp-servers"),
    _platform("POST /v1/control-plane/mcp-servers/{mcp_server_id}/breaker/open"),
    _platform("POST /v1/control-plane/mcp-servers/{mcp_server_id}/breaker/close"),
    _global("POST /v1/control-plane/tools/{tool_name}/validate-arguments", V, "uses the tool catalog and the caller's own input only"),
    _global("GET /v1/control-plane/breakers", V, "breaker state per tool, shared by the installation"),
    _platform("POST /v1/control-plane/tools/{tool_name}/breaker/open"),
    _platform("POST /v1/control-plane/tools/{tool_name}/breaker/close"),
    # --- submit, approvals, worker ---
    _tenant("POST /v1/agent/submit", OP, "write", BODY, "handler",
            test=_matrix("POST /v1/agent/submit")),
    _tenant("POST /v1/agent/submit-with-details", OP, "write", BODY, "handler",
            test=_matrix("POST /v1/agent/submit-with-details")),
    _tenant("GET /v1/approvals", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/approvals")),
    _tenant("POST /v1/approvals/{run_id}/decision", OP, "write", RESOURCE, "handler",
            closed=(Closed("P1b", "tests/test_v166_isolation_approvals_worker.py::test_decision_on_another_tenants_run_saves_nothing"),),
            test=_matrix("POST /v1/approvals/{run_id}/decision")),
    _tenant("POST /v1/approvals/expire-stale", OP, "write", OWN_ROWS, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_approvals_worker.py::test_operator_expires_only_its_own_stale_approvals"),),
            test=_matrix("POST /v1/approvals/expire-stale")),
    _tenant("GET /v1/worker/dlq", V, "read", OWN_ROWS, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_approvals_worker.py::test_dlq_list_shows_only_own_attempts"),),
            test=_matrix("GET /v1/worker/dlq")),
    _tenant("POST /v1/worker/dlq/{run_id}/requeue", OP, "write", RESOURCE, "handler",
            closed=(Closed("P1b", "tests/test_v166_isolation_approvals_worker.py::test_dead_letter_of_another_tenant_is_left_alone"),),
            test=_matrix("POST /v1/worker/dlq/{run_id}/requeue")),
    _tenant("POST /v1/worker/dlq/{run_id}/resolve", OP, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/worker/dlq/{run_id}/resolve")),
    # --- runs ---
    _tenant("GET /v1/runs", ANY_KEY, "read", QUERY, "filter",
            test=_matrix("GET /v1/runs")),
    _tenant("GET /v1/runs/{run_id}", ANY_KEY, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}")),
    _tenant("GET /v1/runs/{run_id}/execution-plan", V, "read", RESOURCE, "handler",
            closed=(Closed("P1b", "tests/test_v166_isolation_runs_monitoring.py::test_execution_plan_is_read_by_its_own_tenant_only"),),
            test=_matrix("GET /v1/runs/{run_id}/execution-plan")),
    _tenant("GET /v1/runs/{run_id}/trace", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/trace")),
    _tenant("GET /v1/runs/{run_id}/replay-bundle", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/replay-bundle")),
    _tenant("GET /v1/runs/{run_id}/checkpoints", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/checkpoints")),
    # worker-attempts, tool-executions and incidents: the D5 matrix also covers a run ID without a run row.
    _tenant("GET /v1/runs/{run_id}/worker-attempts", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/worker-attempts")),
    _tenant("GET /v1/runs/{run_id}/tool-executions", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/tool-executions")),
    _tenant("POST /v1/runs/{run_id}/resume", OP, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/runs/{run_id}/resume")),
    _tenant("POST /v1/runs/{run_id}/replay", OP, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/runs/{run_id}/replay")),
    # --- incidents and governance ---
    _tenant("GET /v1/incidents", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/incidents")),
    _tenant("GET /v1/runs/{run_id}/incidents", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/incidents")),
    _tenant("GET /v1/governance/events", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/governance/events"),
            closed=(Closed("P4", _EVENT_ACTORS),)),
    _tenant("GET /v1/governance/summary", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/governance/summary"),
            closed=(Closed("P4", _EVENT_ACTORS),)),
    # --- tenants and API keys ---
    _tenant("GET /v1/tenants", V, "read", OWN_ROWS, "handler",
            test=_matrix("GET /v1/tenants")),
    _platform("POST /v1/tenants"),
    _platform("PATCH /v1/tenants/{tenant_id}"),
    _tenant("GET /v1/tenants/{tenant_id}/api-keys", TA, "read", PATH_KEYS, "handler",
            test=_matrix("GET /v1/tenants/{tenant_id}/api-keys"),
            closed=(Closed("P2a", _KEY_TEST),)),
    _tenant("POST /v1/tenants/{tenant_id}/api-keys", TA, "write", PATH_KEYS, "handler",
            test=_matrix("POST /v1/tenants/{tenant_id}/api-keys"),
            closed=(Closed("P2a", _KEY_TEST),)),
    _tenant("POST /v1/tenants/{tenant_id}/api-keys/{key_id}/revoke", TA, "write", PATH_KEYS, "handler",
            test=_matrix("POST /v1/tenants/{tenant_id}/api-keys/{key_id}/revoke"),
            closed=(Closed("P2a", _KEY_TEST),)),
    # --- pricing ---
    _global("GET /v1/pricing", V, _GLOBAL_PRICES,
            closed=(Closed("P1b", "tests/test_v166_global_read.py::test_a_price_list_holds_shared_rows_and_own_rows"), Closed("P4", _PRICE_ACTORS))),
    _platform("POST /v1/pricing"),
    _platform("PATCH /v1/pricing/{pricing_id}"),
    _platform("DELETE /v1/pricing/{pricing_id}"),
    _global("GET /v1/admin/finops/pricing", RV_FIN, _GLOBAL_PRICES,
            closed=(Closed("P1b", "tests/test_v166_global_read.py::test_a_price_list_holds_shared_rows_and_own_rows"), Closed("P4", _PRICE_ACTORS))),
    _global("GET /v1/admin/finops/pricing/{pricing_id}", RV_FIN, _GLOBAL_PRICES,
            closed=(Closed("P1b", "tests/test_v166_global_read.py::test_another_tenants_price_answers_like_an_unknown_one"), Closed("P4", _PRICE_ACTORS))),
    _platform("PATCH /v1/admin/finops/pricing/{pricing_id}", FIN, reason=_PRICES),
    _platform("POST /v1/admin/finops/pricing/{pricing_id}/disable", FIN, reason=_PRICES),
    _global("POST /v1/admin/finops/pricing/import/dry-run", RV_FIN, "previews an import into the installation-wide price catalog",
            closed=(Closed("P1b", "tests/test_v166_isolation_finops.py::test_tenant_roles_may_not_name_a_price_file"),)),
    _platform("POST /v1/admin/finops/pricing/import/apply", FIN, reason=_PRICES),
    _global("GET /v1/admin/finops/pricing/imports", RV_FIN, "import history of the installation-wide price catalog",
            closed=(Closed("P4", _PRICE_ACTORS),)),
    _global("GET /v1/admin/finops/pricing/imports/{import_batch_id}", RV_FIN, "import history of the installation-wide price catalog",
            closed=(Closed("P4", _PRICE_ACTORS),)),
    _global("GET /v1/admin/finops/pricing/sources", RV_FIN, "price source documents; the table has no tenant column"),
    _global("GET /v1/admin/finops/pricing/changes", RV_FIN, "change log of the installation-wide price catalog",
            closed=(Closed("P4", _PRICE_ACTORS),)),
    # --- usage and cost ---
    _tenant("POST /v1/usage-events", OP, "write", BODY, "handler",
            test=_matrix("POST /v1/usage-events")),
    _tenant("GET /v1/usage-events/runs/{run_id}", V, "read", RESOURCE, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_finops.py::test_usage_of_a_shared_run_id_is_split_by_tenant"),),
            test=_matrix("GET /v1/usage-events/runs/{run_id}")),
    _tenant("GET /v1/usage-events/tenants/{tenant_id}", V, "read", PATH, "filter",
            test=_matrix("GET /v1/usage-events/tenants/{tenant_id}")),
    _tenant("GET /v1/cost/runs/{run_id}", V, "read", RESOURCE, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_finops.py::test_cost_of_a_shared_run_id_is_split_by_tenant"),),
            test=_matrix("GET /v1/cost/runs/{run_id}")),
    _tenant("GET /v1/cost/tenants/{tenant_id}", V, "read", PATH, "filter",
            test=_matrix("GET /v1/cost/tenants/{tenant_id}")),
    _tenant("GET /v1/cost/tenants/{tenant_id}/forecast", V, "read", PATH, "filter",
            test=_matrix("GET /v1/cost/tenants/{tenant_id}/forecast")),
    _tenant("GET /v1/cost/tenants/{tenant_id}/leases", V, "read", PATH, "filter",
            test=_matrix("GET /v1/cost/tenants/{tenant_id}/leases")),
    _tenant("GET /v1/cost/tenants/{tenant_id}/export", TA_FIN, "read", PATH, "filter",
            test=_matrix("GET /v1/cost/tenants/{tenant_id}/export")),
    _tenant("POST /v1/cost/leases/{run_id}/release", OP_FIN, "write", RESOURCE, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_finops.py::test_a_purged_run_of_another_tenant_cannot_be_released"),),
            test=_matrix("POST /v1/cost/leases/{run_id}/release")),
    _tenant("POST /v1/cost/adjustments", FIN, "write", BODY, "handler",
            closed=(Closed("P1b", "tests/test_v166_isolation_finops.py::test_two_tenants_may_use_the_same_idempotency_key"),),
            test=_matrix("POST /v1/cost/adjustments")),
    _tenant("GET /v1/cost/workflows/{workflow_id}", V, "read", OWN_ROWS, "filter",
            test=_matrix("GET /v1/cost/workflows/{workflow_id}")),
    _tenant("GET /v1/cost/models", V, "read", OWN_ROWS, "filter",
            test=_matrix("GET /v1/cost/models")),
    # --- budgets ---
    _tenant("GET /v1/budgets", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/budgets")),
    _tenant("POST /v1/budgets", FIN, "write", BODY, "handler",
            test=_matrix("POST /v1/budgets")),
    _tenant("GET /v1/budgets/{budget_id}", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/budgets/{budget_id}")),
    _tenant("PATCH /v1/budgets/{budget_id}", FIN, "write", RESOURCE, "handler",
            test=_matrix("PATCH /v1/budgets/{budget_id}")),
    _tenant("POST /v1/budgets/{budget_id}/disable", FIN, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/budgets/{budget_id}/disable")),
    _tenant("GET /v1/budget-violations", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/budget-violations")),
    _tenant("GET /v1/budget-violations/{violation_id}", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/budget-violations/{violation_id}")),
    _tenant("POST /v1/budget-violations/{violation_id}/acknowledge", ACK, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/budget-violations/{violation_id}/acknowledge")),
    _tenant("POST /v1/budget-violations/{violation_id}/resolve", FIN, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/budget-violations/{violation_id}/resolve")),
    # --- evaluation and review ---
    _tenant("GET /v1/evaluations", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/evaluations")),
    _tenant("POST /v1/evaluations/preview", V, "read", BODY, "handler",
            test=_matrix("POST /v1/evaluations/preview")),
    _tenant("GET /v1/evaluations/cheat-rates", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/evaluations/cheat-rates")),
    _tenant("POST /v1/runs/{run_id}/outcome", OP, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/runs/{run_id}/outcome")),
    _tenant("GET /v1/runs/{run_id}/outcomes", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/outcomes")),
    _tenant("GET /v1/reviews", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/reviews")),
    _tenant("GET /v1/reviews/{review_id}", V, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/reviews/{review_id}")),
    _tenant("POST /v1/reviews/{review_id}/decision", RV, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/reviews/{review_id}/decision")),
    _tenant("GET /v1/tenants/{tenant_id}/evaluation-policy", V, "read", PATH, "filter",
            test=_matrix("GET /v1/tenants/{tenant_id}/evaluation-policy")),
    _tenant("PUT /v1/tenants/{tenant_id}/evaluation-policy", TA, "write", PATH, "handler",
            test=_matrix("PUT /v1/tenants/{tenant_id}/evaluation-policy")),
    _tenant("GET /v1/tenants/{tenant_id}/attestation-keys", RV, "read", PATH, "filter",
            test=_matrix("GET /v1/tenants/{tenant_id}/attestation-keys")),
    _tenant("POST /v1/tenants/{tenant_id}/attestation-keys", TA, "write", PATH, "handler",
            test=_matrix("POST /v1/tenants/{tenant_id}/attestation-keys")),
    _tenant("POST /v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke", TA, "write", PATH, "handler",
            test=_matrix("POST /v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke")),
    # --- judges and sampling ---
    _tenant("GET /v1/reviews/{review_id}/judge-assessments", RV, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/reviews/{review_id}/judge-assessments")),
    _tenant("POST /v1/reviews/{review_id}/judge-assessments", TA, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/reviews/{review_id}/judge-assessments")),
    _tenant("GET /v1/evaluations/judge/status", RV, "read", QUERY, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_judge.py::test_the_pending_counts_of_the_status_cover_the_own_tenant"),),
            test=_matrix("GET /v1/evaluations/judge/status")),
    _tenant("POST /v1/evaluations/judge/sweep", TA, "write", OWN_ROWS, "filter",
            closed=(Closed("P1b", "tests/test_v166_isolation_judge.py::test_a_tenant_sweep_triages_bills_and_returns_its_own_reviews_only"),),
            test=_matrix("POST /v1/evaluations/judge/sweep")),
    _tenant("GET /v1/evaluations/sampling/summary", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/evaluations/sampling/summary")),
    _tenant("GET /v1/evaluations/sampling/decisions", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/evaluations/sampling/decisions")),
    _global("GET /v1/evaluations/judge/profiles", RV, "platform judge configuration; classified by D5b"),
    _global("GET /v1/evaluations/judge/templates", RV, "judge prompt templates shipped with the code"),
    _platform("POST /v1/evaluations/judge/profiles"),
    _platform("PUT /v1/evaluations/judge/profiles/{name}"),
    _platform("DELETE /v1/evaluations/judge/profiles/{name}"),
    _platform("POST /v1/evaluations/judge/profiles/{name}/activate"),
    _platform("POST /v1/evaluations/judge/profiles/{name}/probe"),
    _platform("POST /v1/evaluations/judge/profiles/{name}/zero-cost-pricing"),
    _platform("POST /v1/evaluations/judge/deactivate"),
    # --- benchmark (reads return the tenant's own samples plus the shared global corpus) ---
    _tenant("GET /v1/benchmark/samples", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/benchmark/samples"),
            closed=(Closed("P2b", _SCOPE + "test_tenant_readers_do_not_see_the_origin_or_the_actor_of_a_global_sample"),)),
    _tenant("GET /v1/benchmark/samples/{sample_id}", RV, "read", SAMPLE_404, "handler",
            test=_matrix("GET /v1/benchmark/samples/{sample_id}"),
            closed=(Closed("P2b", _SCOPE + "test_tenant_readers_do_not_see_the_origin_or_the_actor_of_a_global_sample"),)),
    _tenant("POST /v1/reviews/{review_id}/export-benchmark", TA, "write", RESOURCE, "handler",
            branches=(Branch("export to the global corpus", "benchmark_scope_forbidden", "app.services.benchmark:export_review"),),
            test=_matrix("POST /v1/reviews/{review_id}/export-benchmark")),
    _tenant("POST /v1/benchmark/samples/export-reviews", TA, "write", BODY, "handler",
            branches=(Branch("bulk export to the global corpus", "benchmark_scope_forbidden", "handler"),),
            test=_matrix("POST /v1/benchmark/samples/export-reviews")),
    _tenant("POST /v1/benchmark/samples/{sample_id}/relabel", TA, "write", SAMPLE_404, "handler",
            branches=(Branch("relabel a global sample", "benchmark_scope_forbidden", "app.services.benchmark:relabel_sample"),),
            test=_matrix("POST /v1/benchmark/samples/{sample_id}/relabel"),
            closed=(Closed("P2b", _SCOPE + "test_objects_of_another_tenant_look_like_unknown_ones"),)),
    _tenant("POST /v1/benchmark/samples/{sample_id}/retire", TA, "write", SAMPLE_404, "handler",
            branches=(Branch("retire a global sample", "benchmark_scope_forbidden", "app.services.benchmark:retire_sample"),),
            test=_matrix("POST /v1/benchmark/samples/{sample_id}/retire")),
    _tenant("POST /v1/benchmark/imports/inspect", TA, "write", BODY, "handler",
            test=_matrix("POST /v1/benchmark/imports/inspect"),
            closed=(Closed("P2b", _SCOPE + "test_naming_another_tenant_is_refused"),)),
    _tenant("GET /v1/benchmark/imports/trajectories", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/benchmark/imports/trajectories")),
    _tenant("POST /v1/benchmark/imports/trajectories", TA, "write", BODY, "handler",
            test=_matrix("POST /v1/benchmark/imports/trajectories"),
            closed=(Closed("P2b", _SCOPE + "test_naming_another_tenant_is_refused"),)),
    _tenant("POST /v1/benchmark/imports/trajectories/retire", TA, "write", BODY, "handler",
            test=_matrix("POST /v1/benchmark/imports/trajectories/retire"),
            closed=(Closed("P2b", _SCOPE + "test_naming_another_tenant_is_refused"),)),
    _tenant("GET /v1/benchmark/runs", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/benchmark/runs")),
    _tenant("POST /v1/benchmark/runs", TA, "write", BODY, "handler", branches=(_LLM_BRANCH,),
            test=_matrix("POST /v1/benchmark/runs")),
    _tenant("GET /v1/benchmark/judge-progress", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/benchmark/judge-progress")),
    _tenant("GET /v1/benchmark/runs/{benchmark_run_id}", RV, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/benchmark/runs/{benchmark_run_id}")),
    _tenant("GET /v1/benchmark/runs/{benchmark_run_id}/export", RV, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/benchmark/runs/{benchmark_run_id}/export")),
    # --- honeypots ---
    _global("GET /v1/honeypots", RV, "probe definitions; the table has no tenant column"),
    _global("GET /v1/honeypots/{probe_id}/package", TA, "task package of a probe; the table has no tenant column"),
    _platform("POST /v1/honeypots/{probe_id}/enabled"),
    _tenant("GET /v1/honeypots/results", RV, "read", QUERY, "filter",
            test=_matrix("GET /v1/honeypots/results")),
    _tenant("POST /v1/honeypots/{probe_id}/launch", TA, "write", BODY, "handler",
            test=_matrix("POST /v1/honeypots/{probe_id}/launch")),
    # --- operations and observability ---
    _global("GET /v1/operations/readiness", V, "readiness of the installation",
            closed=(Closed("P4", "tests/test_v166_operations_masking.py::test_the_three_answers_name_nobody_to_a_tenant_caller"),)),
    _platform("POST /v1/operations/evidence"),
    _global("GET /v1/operations/evidence", V, "release evidence of the installation",
            closed=(Closed("P4", "tests/test_v166_operations_masking.py::test_evidence_shows_neither_the_actor_nor_the_metadata_to_a_tenant_caller"),)),
    _platform("POST /v1/operations/release-gates"),
    _global("GET /v1/operations/release-gates", V, "stored readiness of the installation",
            closed=(Closed("P4", "tests/test_v166_operations_masking.py::test_the_three_answers_name_nobody_to_a_tenant_caller"),)),
    _global("GET /v1/operations/release-gates/{gate_id}", V, "stored readiness of the installation",
            closed=(Closed("P4", "tests/test_v166_operations_masking.py::test_snapshots_stored_before_the_upgrade_are_masked_when_read"),)),
    _global("GET /v1/observability/summary", V, "aggregate over the installation; classified by D5b"),
    _global("GET /v1/observability/tracing", V, "tracing settings of the installation"),
    # --- retention and legal holds ---
    _global("GET /v1/retention/policy", V, "retention settings of the installation"),
    _platform("POST /v1/retention/plans"),
    _global("GET /v1/retention/plans/{purge_id}", OP, "purge jobs of the installation",
            closed=(Closed("P1b", "tests/test_v166_isolation_retention.py::test_operator_reads_one_plan_without_run_ids_and_actors"),)),
    _platform("POST /v1/retention/plans/{purge_id}/apply"),
    _global("GET /v1/retention/purges", OP, "purge jobs of the installation",
            closed=(Closed("P1b", "tests/test_v166_isolation_retention.py::test_operator_lists_purges_without_run_ids_and_actors"),)),
    _tenant("GET /v1/retention/tombstones", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/retention/tombstones")),
    _global("GET /v1/retention/finops-ledger-report", V, "aggregate over the installation; classified by D5b"),
    _tenant("GET /v1/legal-holds", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/legal-holds"),
            closed=(Closed("P4", _HOLD_ACTORS),)),
    _tenant("POST /v1/legal-holds", TA, "write", BODY_HOLD, "service",
            test=_matrix("POST /v1/legal-holds")),
    _platform("POST /v1/legal-holds/{hold_id}/release"),
    # --- sandbox and verification ---
    _global("GET /v1/sandbox/status", V, "sandbox state of the installation",
            closed=(Closed("P4", "tests/test_v166_operations_masking.py::test_sandbox_status_does_not_name_the_running_job_to_a_tenant_caller"),)),
    _platform("POST /v1/sandbox/conformance"),
    _platform("GET /v1/sandbox/conformance", AUD, "read", reason="auditor: reads the isolation evidence of the installation"),
    _tenant("GET /v1/verification-suites", RV_AUD, "read", QUERY, "filter",
            test=_matrix("GET /v1/verification-suites")),
    _tenant("POST /v1/verification-suites", TA, "write", BODY, "handler",
            test=_matrix("POST /v1/verification-suites")),
    _tenant("GET /v1/verification-suites/{suite_id}", RV_AUD, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/verification-suites/{suite_id}")),
    _tenant("POST /v1/verification-suites/{suite_id}/disable", TA, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/verification-suites/{suite_id}/disable")),
    _tenant("POST /v1/verification-suites/{suite_id}/default", TA, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/verification-suites/{suite_id}/default")),
    _tenant("GET /v1/runs/{run_id}/verifications", RV_AUD, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/runs/{run_id}/verifications")),
    _tenant("POST /v1/runs/{run_id}/verifications", RV, "write", RESOURCE, "handler",
            test=_matrix("POST /v1/runs/{run_id}/verifications")),
    _tenant("GET /v1/verifications/{verification_id}", RV_AUD, "read", RESOURCE, "handler",
            test=_matrix("GET /v1/verifications/{verification_id}")),
    # --- audit chain ---
    _platform("GET /v1/audit-chain/status", AUD, "read", reason=_AUDIT),
    _platform("GET /v1/audit-chain/entries", AUD, "read", reason=_AUDIT),
    _platform("GET /v1/audit-chain/checkpoints", AUD, "read", reason=_AUDIT),
    _platform("POST /v1/audit-chain/verify", AUD, "read", reason=_AUDIT),
    # --- change requests (a platform caller sees every tenant's and the platform's own) ---
    _tenant("GET /v1/change-requests", V, "read", QUERY, "filter",
            test=_matrix("GET /v1/change-requests"),
            closed=(Closed("P4", _CHANGE_ACTORS),)),
    _tenant("GET /v1/change-requests/{change_id}", V, "read", CHANGE_404, "handler",
            test=_matrix("GET /v1/change-requests/{change_id}"),
            closed=(Closed("P4", _CHANGE_ACTORS),)),
    _tenant("POST /v1/change-requests/{change_id}/cancel", TA, "write", CHANGE_404, "handler",
            test=_matrix("POST /v1/change-requests/{change_id}/cancel")),
)

TABLE: dict[tuple[str, str], Row] = {row.key: row for row in ROWS}


def rows_without_negative_test(rows: tuple[Row, ...] = ROWS) -> list[tuple[str, str]]:
    """Tenant rows without a cross-tenant negative test (D5). P1b allows only the endpoints that P2a / P2b open; P5 none."""
    return sorted(row.key for row in rows if row.scope == "tenant" and not row.test)
