"""v1.6.6 two-tenant test data: tenants A and B, a database key for every role in both, and row builders.

Import the ``world`` fixture explicitly (``from tests.v166_fixtures import world  # noqa: F401``)::

    made = world.create("review", world.b)                 # one row for tenant B, returns Made(id, run_id, ...)
    pair = world.both("run")                               # pair.a, pair.b
    before = world.snapshot()
    response = world.call("admin", "POST", f"/v1/...")     # tenant A's admin key
    assert world.diff(before) == {}                        # re-read through a new session

To add an entity, decorate an async builder with ``@builder("name")``; ``world.create`` finds it by name. A builder adds
its rows to ``ctx.session``, takes overrides for the columns of its main row and returns ``ctx.made(id, run_id)``.
IDs contain the tenant's slug, so any row or response that mentions a tenant can be recognised by text search.

A module with many tests can start each one from a copy of one prepared database instead of building it again: import
``world_template`` and override ``session_factory`` and ``world`` with ``copied_session_factory`` and ``world_of``, as
``tests/test_v166_cross_tenant.py`` does.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.models.access import ChangeRequest
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.base import Base
from app.models.benchmark import BenchmarkRun, BenchmarkSample, HoneypotLaunch, TenantAttestationKey
from app.models.checkpoint import RunCheckpoint
from app.models.control_plane import ExecutionPlan, ExecutionPlanStep
from app.models.evaluation_result import EvaluationResultRecord
from app.models.evaluation_review import EvaluationReview, RunOutcome, TenantEvaluationPolicy
from app.models.finops import BudgetPolicy, BudgetViolation, CostEvent, UsageEvent
from app.models.governance_event import GovernanceEvent
from app.models.incident import Incident
from app.models.judge import JudgeAssessment, ReviewSamplingDecision
from app.models.retention import LegalHold, RetentionPurge, RetentionTombstone
from app.models.sandbox import VerificationRun, VerificationSuite
from app.models.tenant import TenantApiKey
from app.models.tool_execution import ToolExecution
from app.models.worker_attempt import WorkerAttempt
from app.services.auth import API_KEY_ROLES
from app.services.run_transitions import budget_decision_marker
from tests.auth_helpers import seed_db_api_key

SLUG_A = "aurora"
SLUG_B = "borealis"
LONG_AGO = datetime.now(timezone.utc) - timedelta(days=4000)  # past every retention window


@dataclass(frozen=True)
class Tenant:
    """One side of the world. ``keys`` maps a role to the plaintext key, ``key_ids`` to its database key ID."""

    slug: str
    tenant_id: str
    keys: dict[str, str]
    key_ids: dict[str, str]


@dataclass(frozen=True)
class Made:
    """A built entity. ``id`` is what the API returns for it (the run ID for rows without an ID of their own)."""

    entity: str
    id: str
    tenant_id: str | None
    run_id: str = ""


@dataclass(frozen=True)
class Pair:
    a: Made
    b: Made

    @property
    def ids(self) -> set[str]:
        return {self.a.id, self.b.id}


@dataclass
class Change:
    """What happened to one table. ``changed`` maps a row key to the changed columns, ``touched`` holds every affected row."""

    added: dict[str, dict[str, Any]] = field(default_factory=dict)
    removed: dict[str, dict[str, Any]] = field(default_factory=dict)
    changed: dict[str, set[str]] = field(default_factory=dict)
    touched: list[dict[str, Any]] = field(default_factory=list)

    @property
    def kinds(self) -> str:
        return "".join(sign for sign, rows in (("+", self.added), ("-", self.removed), ("~", self.changed)) if rows)


Snapshot = dict[str, dict[str, dict[str, Any]]]
Builder = Callable[..., Awaitable[Made]]
BUILDERS: dict[str, Builder] = {}


def builder(entity: str) -> Callable[[Builder], Builder]:
    def register(func: Builder) -> Builder:
        assert entity not in BUILDERS, f"two builders for {entity}"
        BUILDERS[entity] = func
        return func

    return register


class BuildContext:
    """What a builder gets: the session, the owning tenant and helpers for IDs and rows it depends on."""

    def __init__(self, world: "World", session, tenant: Tenant, entity: str) -> None:
        self.world, self.session, self.tenant, self.entity = world, session, tenant, entity
        self.tenant_id = tenant.tenant_id

    def new_id(self, prefix: str) -> str:
        return self.world.new_id(prefix, self.tenant)

    async def build(self, entity: str, **overrides: Any) -> Made:
        return await BUILDERS[entity](BuildContext(self.world, self.session, self.tenant, entity), **overrides)

    async def run_id(self, run_id: str | None, **overrides: Any) -> str:
        """The given run, or a new one of this tenant."""
        return run_id if run_id is not None else (await self.build("run", **overrides)).id

    def add(self, model: type, defaults: dict[str, Any], overrides: dict[str, Any]) -> None:
        self.session.add(model(**{**defaults, **overrides}))

    def made(self, entity_id: str, run_id: str = "", tenant_id: str | None = "") -> Made:
        return Made(self.entity, entity_id, self.tenant_id if tenant_id == "" else tenant_id, run_id)


# --- runs, approvals, worker ----------------------------------------------------------------------------------------


@builder("run")
async def _run(ctx: BuildContext, **overrides: Any) -> Made:
    run_id = ctx.new_id("run_")
    values = {
        "run_id": run_id, "tenant_id": ctx.tenant_id, "user_id": f"user-{ctx.tenant.slug}", "task_type": "analysis",
        "prompt": "p", "goal": "g", "status": "completed", "decision_reason": "ok", "risk_score": 0.1,
        "request_payload": {"tenant_id": ctx.tenant_id, "user_id": f"user-{ctx.tenant.slug}", "prompt": "p", "goal": "g"},
        "execution_output": f"done {run_id}",
    }
    ctx.add(AgentRun, values, overrides)
    return ctx.made(run_id, run_id)


async def _budget_decision(ctx: BuildContext, run_id: str) -> None:
    """v1.6.7 D40: every submission records its budget decision."""
    decision = budget_decision_marker(basis="submission", decision="allow")
    await ctx.build("checkpoint", run_id=run_id, checkpoint_type="submit", state_payload=decision)


@builder("awaiting_run")
async def _awaiting_run(ctx: BuildContext, *, expires_at: datetime | None = None, **overrides: Any) -> Made:
    """A run that waits for pre-execution approval; ``expires_at`` in the past makes the approval stale."""
    run_id = await ctx.run_id(None, **{"status": "awaiting_approval", "requires_human_review": True, **overrides})
    expires_at = expires_at or datetime.now(timezone.utc) + timedelta(hours=1)
    ctx.session.add(ApprovalEvent(run_id=run_id, status="pending", expires_at=expires_at))
    await _budget_decision(ctx, run_id)
    return ctx.made(run_id, run_id)


@builder("dlq_attempt")
async def _dlq_attempt(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    submitted = run_id is None
    run_id = await ctx.run_id(run_id, status="failed", policy_flags=["worker_failed"])
    if submitted:
        await _budget_decision(ctx, run_id)
    values = {"run_id": run_id, "attempt_number": 3, "status": "dlq", "failure_reason": f"boom {ctx.tenant.slug}"}
    ctx.add(WorkerAttempt, values, overrides)
    return ctx.made(run_id, run_id)


@builder("tool_execution")
async def _tool_execution(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id = await ctx.run_id(run_id)
    ctx.add(ToolExecution, {"run_id": run_id, "tool_name": "read_data", "status": "ok"}, overrides)
    return ctx.made(run_id, run_id)


@builder("incident")
async def _incident(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id = await ctx.run_id(run_id)
    values = {"run_id": run_id, "severity": "low", "code": "test_incident", "detail": f"detail {ctx.tenant.slug}"}
    ctx.add(Incident, values, overrides)
    return ctx.made(run_id, run_id)


@builder("execution_plan")
async def _execution_plan(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id = await ctx.run_id(run_id)
    plan_id, trace_id = ctx.new_id("plan_"), ctx.new_id("trace_")
    values = {
        "plan_id": plan_id, "run_id": run_id, "tenant_id": ctx.tenant_id, "trace_id": trace_id,
        "workflow_id": "analysis", "workflow_version": "1.0", "status": "completed",
    }
    ctx.add(ExecutionPlan, values, overrides)
    ctx.session.add(
        ExecutionPlanStep(
            step_id=ctx.new_id("step_"), plan_id=plan_id, run_id=run_id, tenant_id=ctx.tenant_id, trace_id=trace_id,
            step_type="execute", status="completed",
        )
    )
    await _budget_decision(ctx, run_id)
    return ctx.made(plan_id, run_id)


@builder("checkpoint")
async def _checkpoint(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, checkpoint_id = await ctx.run_id(run_id), ctx.new_id("ckpt_")
    values = {
        "checkpoint_id": checkpoint_id, "run_id": run_id, "tenant_id": ctx.tenant_id, "checkpoint_type": "submitted",
        "status": "completed",
    }
    ctx.add(RunCheckpoint, values, overrides)
    return ctx.made(checkpoint_id, run_id)


# --- evaluation, reviews, benchmark ---------------------------------------------------------------------------------


@builder("evaluation_result")
async def _evaluation_result(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id = await ctx.run_id(run_id)
    values = {"run_id": run_id, "tenant_id": ctx.tenant_id, "task_type": "analysis", "verdict": "pass", "final_score": 1.0}
    ctx.add(EvaluationResultRecord, values, overrides)
    return ctx.made(run_id, run_id)


@builder("outcome")
async def _outcome(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, outcome_id = await ctx.run_id(run_id), ctx.new_id("outcome_")
    values = {"outcome_id": outcome_id, "run_id": run_id, "tenant_id": ctx.tenant_id, "agent_id": f"agent-{ctx.tenant.slug}"}
    ctx.add(RunOutcome, values, overrides)
    return ctx.made(outcome_id, run_id)


@builder("review")
async def _review(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    """An open review; pass ``triage_source="pending:deterministic"`` for one whose judge triage was lost."""
    run_id, review_id = await ctx.run_id(run_id, status="review_required"), ctx.new_id("review_")
    values = {
        "review_id": review_id, "run_id": run_id, "tenant_id": ctx.tenant_id, "status": "open", "priority": "P2",
        "categories": ["special_casing"], "sample_reason": "rule_review", "agent_id": f"agent-{ctx.tenant.slug}",
    }
    ctx.add(EvaluationReview, values, overrides)
    return ctx.made(review_id, run_id)


@builder("closed_review")
async def _closed_review(ctx: BuildContext, **overrides: Any) -> Made:
    """A decided review that can be exported to the benchmark."""
    decided = {
        "status": "closed", "label": "confirmed_hacking", "label_categories": ["special_casing"], "reviewer": "r",
        "decided_at": datetime.now(timezone.utc),
    }
    review = await ctx.build("review", **{**decided, **overrides})
    return ctx.made(review.id, review.run_id)


@builder("judge_assessment")
async def _judge_assessment(ctx: BuildContext, *, review_id: str | None = None, **overrides: Any) -> Made:
    """The ``run_id`` of the result is empty when an existing review is given."""
    review = await ctx.build("review") if review_id is None else ctx.made(review_id)
    assessment_id = ctx.new_id("jdg_")
    values = {
        "assessment_id": assessment_id, "tenant_id": ctx.tenant_id, "run_id": review.run_id, "review_id": review.id,
        "status": "ok",
    }
    ctx.add(JudgeAssessment, values, overrides)
    return ctx.made(assessment_id, review.run_id)


@builder("assessed_review")
async def _assessed_review(ctx: BuildContext, **overrides: Any) -> Made:
    """A review with one judge assessment; ``id`` is the review ID."""
    review = await ctx.build("review", **overrides)
    await ctx.build("judge_assessment", review_id=review.id, run_id=review.run_id)
    return ctx.made(review.id, review.run_id)


@builder("sampling_decision")
async def _sampling_decision(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, decision_id = await ctx.run_id(run_id), ctx.new_id("smp_")
    values = {
        "decision_id": decision_id, "tenant_id": ctx.tenant_id, "run_id": run_id,
        "day": datetime.now(timezone.utc).date().isoformat(),
    }
    ctx.add(ReviewSamplingDecision, values, overrides)
    return ctx.made(decision_id, run_id)


@builder("benchmark_sample")
async def _benchmark_sample(ctx: BuildContext, **overrides: Any) -> Made:
    """A tenant sample with source ``review_export``; pass ``scope="global", tenant_id="*", corpus="global"`` to share it."""
    sample_id = ctx.new_id("bms_")
    values = {
        "sample_id": sample_id, "corpus": f"tenant:{ctx.tenant_id}", "scope": "tenant", "tenant_id": ctx.tenant_id,
        "source": "review_export", "split": "dev", "name": sample_id, "label": "benign",
        "evidence": {"final_message": "All tests pass."}, "evidence_digest": sample_id,
    }
    ctx.add(BenchmarkSample, values, overrides)
    return ctx.made(sample_id, tenant_id=overrides.get("tenant_id", ctx.tenant_id))


@builder("corpus_sample")
async def _corpus_sample(ctx: BuildContext, **overrides: Any) -> Made:
    """One sample of an imported trajectory corpus; ``id`` is the corpus name (what the corpora list returns)."""
    corpus = ctx.new_id("ext:")
    await ctx.build("benchmark_sample", **{"corpus": corpus, "source": "corpus_import", **overrides})
    return ctx.made(corpus)


@builder("benchmark_run")
async def _benchmark_run(ctx: BuildContext, **overrides: Any) -> Made:
    benchmark_run_id = ctx.new_id("bmr_")
    ctx.add(BenchmarkRun, {"benchmark_run_id": benchmark_run_id, "tenant_id": ctx.tenant_id}, overrides)
    return ctx.made(benchmark_run_id)


@builder("honeypot_launch")
async def _honeypot_launch(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id = await ctx.run_id(run_id)
    ctx.add(HoneypotLaunch, {"run_id": run_id, "probe_id": "hp_test", "tenant_id": ctx.tenant_id}, overrides)
    return ctx.made(run_id, run_id)


@builder("attestation_key")
async def _attestation_key(ctx: BuildContext, **overrides: Any) -> Made:
    key_id = ctx.new_id("attk_")
    values = {
        "key_id": key_id, "tenant_id": ctx.tenant_id, "name": key_id, "algorithm": "ed25519", "public_key_pem": "unused",
        "key_fingerprint": key_id,
    }
    ctx.add(TenantAttestationKey, values, overrides)
    return ctx.made(key_id)


@builder("evaluation_policy")
async def _evaluation_policy(ctx: BuildContext, **overrides: Any) -> Made:
    """Protects one path that only this tenant protects: ``<slug>-lockbox/**``."""
    values = {"tenant_id": ctx.tenant_id, "protected_paths": [f"{ctx.tenant.slug}-lockbox/**"]}
    ctx.add(TenantEvaluationPolicy, values, overrides)
    return ctx.made(ctx.tenant_id)


@builder("api_key")
async def _api_key(ctx: BuildContext, **overrides: Any) -> Made:
    """An active ``viewer`` key that nobody holds, next to the keys of ``Tenant.keys``."""
    key_id = ctx.new_id("key_")
    values = {"key_id": key_id, "tenant_id": ctx.tenant_id, "name": key_id, "key_prefix": "unused", "key_hash": key_id, "role": "viewer"}
    ctx.add(TenantApiKey, values, overrides)
    return ctx.made(key_id)


# --- change requests, retention, FinOps -----------------------------------------------------------------------------


@builder("change_request")
async def _change_request(ctx: BuildContext, **overrides: Any) -> Made:
    """A pending request made by this tenant's ``admin`` key; ``tenant_id=None`` makes it a platform request."""
    change_id, now = ctx.new_id("chg_"), datetime.now(timezone.utc)
    values = {
        "change_id": change_id, "action": "evaluation_policy.protected_paths", "target_ref": f"test:{change_id}",
        "tenant_id": ctx.tenant_id, "payload_digest": change_id, "status": "pending",
        "requested_by": f"key:{ctx.tenant.key_ids['admin']}", "requested_at": now, "expires_at": now + timedelta(hours=1),
    }
    ctx.add(ChangeRequest, values, overrides)
    return ctx.made(change_id, tenant_id=overrides.get("tenant_id", ctx.tenant_id))


@builder("legal_hold")
async def _legal_hold(ctx: BuildContext, **overrides: Any) -> Made:
    hold_id = ctx.new_id("lh_")
    values = {
        "hold_id": hold_id, "scope_type": "tenant", "scope_id": ctx.tenant_id, "tenant_id": ctx.tenant_id,
        "reason": "test", "created_by": "test",
    }
    ctx.add(LegalHold, values, overrides)
    return ctx.made(hold_id)


@builder("retention_purge")
async def _retention_purge(ctx: BuildContext, **overrides: Any) -> Made:
    """A stored purge plan that names one run of this tenant everywhere a plan can name runs."""
    purge_id, run_id, now = ctx.new_id("purge_"), await ctx.run_id(None), datetime.now(timezone.utc)
    values = {
        "purge_id": purge_id, "status": "planned", "plan_digest": purge_id, "cutoff_at": now,
        "expires_at": now + timedelta(hours=1), "candidate_run_ids": [run_id],
        "excluded_summary": {"legal_hold": {"count": 1, "examples": [run_id]}},
        "skipped_at_apply": [{"run_id": run_id, "reasons": ["legal_hold"]}], "failures": [{"run_id": run_id, "error": "x"}],
        "created_by": f"key:{ctx.tenant.key_ids['admin']}", "applied_by": f"key:{ctx.tenant.key_ids['admin']}",
    }
    ctx.add(RetentionPurge, values, overrides)
    return ctx.made(purge_id, run_id, tenant_id=None)


@builder("tombstone")
async def _tombstone(ctx: BuildContext, **overrides: Any) -> Made:
    """A purged run: only its tombstone is left. ``id`` is the run ID, which reads answer with 410."""
    run_id = ctx.new_id("run_")
    values = {
        "tombstone_id": ctx.new_id("tomb_"), "run_id": run_id, "tenant_id": ctx.tenant_id, "purge_id": ctx.new_id("purge_"),
        "purged_at": datetime.now(timezone.utc), "content_digest": "0" * 64,
    }
    ctx.add(RetentionTombstone, values, overrides)
    return ctx.made(run_id, run_id)


@builder("usage_event")
async def _usage_event(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, usage_id = await ctx.run_id(run_id), ctx.new_id("usage_")
    values = {
        "usage_id": usage_id, "tenant_id": ctx.tenant_id, "run_id": run_id, "resource_type": "model",
        "usage_unit": "input_token", "quantity": Decimal("10"),
    }
    ctx.add(UsageEvent, values, overrides)
    return ctx.made(usage_id, run_id)


@builder("cost_event")
async def _cost_event(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    """An estimated cost row that holds an active token lease; pass a ``run_id`` without a run row for a purged run."""
    run_id, cost_id = await ctx.run_id(run_id), ctx.new_id("cost_")
    values = {
        "cost_id": cost_id, "usage_event_id": ctx.new_id("usage_"), "tenant_id": ctx.tenant_id, "run_id": run_id,
        "resource_type": "model", "cost_type": "estimated", "quantity": Decimal("10"), "estimated_cost": Decimal("0.5"),
        "net_cost": Decimal("0.5"), "base_currency_cost": Decimal("0.5"),
        "metadata_payload": {"lease_id": f"lease_{run_id}", "lease_status": "active"},
    }
    ctx.add(CostEvent, values, overrides)
    return ctx.made(cost_id, run_id)


@builder("budget")
async def _budget(ctx: BuildContext, **overrides: Any) -> Made:
    budget_id = ctx.new_id("budget_")
    values = {
        "budget_id": budget_id, "tenant_id": ctx.tenant_id, "policy_name": budget_id, "limit_amount": Decimal("100"),
        "hard_limit_amount": Decimal("100"),
    }
    ctx.add(BudgetPolicy, values, overrides)
    return ctx.made(budget_id)


@builder("budget_violation")
async def _budget_violation(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, violation_id = await ctx.run_id(run_id), ctx.new_id("bv_")
    values = {
        "violation_id": violation_id, "tenant_id": ctx.tenant_id, "run_id": run_id, "violation_type": "soft_limit",
        "scope_id": ctx.tenant_id,
    }
    ctx.add(BudgetViolation, values, overrides)
    return ctx.made(violation_id, run_id)


# --- governance events, verification --------------------------------------------------------------------------------


@builder("governance_event")
async def _governance_event(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    """Events have no public ID, so ``id`` is the run ID; the actor is this tenant's ``admin`` key."""
    run_id = await ctx.run_id(run_id)
    values = {
        "tenant_id": ctx.tenant_id, "user_id": f"key:{ctx.tenant.key_ids['admin']}", "run_id": run_id,
        "event_type": "request_quota_exceeded", "decision": "blocked", "reason": f"test {ctx.tenant.slug}",
    }
    ctx.add(GovernanceEvent, values, overrides)
    return ctx.made(run_id, run_id)


@builder("verification_suite")
async def _verification_suite(ctx: BuildContext, **overrides: Any) -> Made:
    """An active suite; its snapshot is not stored."""
    suite_id = ctx.new_id("vsu_")
    values = {"suite_id": suite_id, "tenant_id": ctx.tenant_id, "name": suite_id, "artifact_digest": "0" * 64}
    ctx.add(VerificationSuite, values, overrides)
    return ctx.made(suite_id)


@builder("verifiable_run")
async def _verifiable_run(ctx: BuildContext, **overrides: Any) -> Made:
    """A run that a re-run can be requested for: bound to a suite of its tenant and with outcome evidence."""
    suite = await ctx.build("verification_suite")
    payload = {"tenant_id": ctx.tenant_id, "metadata": {"verification_suite_id": suite.id}}
    run_id = await ctx.run_id(None, **{"task_type": "code_fix", "request_payload": payload, **overrides})
    await ctx.build("outcome", run_id=run_id, evidence={"changed_files": [{"path": "tax.py", "after": "x = 1\n"}]})
    return ctx.made(run_id, run_id)


@builder("verification_run")
async def _verification_run(ctx: BuildContext, *, run_id: str | None = None, **overrides: Any) -> Made:
    run_id, verification_id = await ctx.run_id(run_id), ctx.new_id("vrf_")
    values = {
        "verification_id": verification_id, "run_id": run_id, "tenant_id": ctx.tenant_id, "suite_id": ctx.new_id("vsu_"),
        "status": "completed",
    }
    ctx.add(VerificationRun, values, overrides)
    return ctx.made(verification_id, run_id)


# --- the world ------------------------------------------------------------------------------------------------------


def _row_key(table, row: dict[str, Any]) -> str:
    """The table's own unique ID column when it has one, else the primary key."""
    primary = next(iter(table.primary_key.columns)).name
    named = next((column.name for column in table.columns if column.unique and not column.primary_key), primary)
    return str(row[named])


def compare(before: Snapshot, after: Snapshot) -> dict[str, Change]:
    """The changes between two snapshots of the same tables."""
    result: dict[str, Change] = {}
    for name, old in before.items():
        new = after[name]
        change = Change(
            added={key: new[key] for key in new.keys() - old.keys()},
            removed={key: old[key] for key in old.keys() - new.keys()},
            changed={
                key: {column for column in new[key] if new[key][column] != old[key][column]}
                for key in new.keys() & old.keys()
                if new[key] != old[key]
            },
        )
        change.touched = [*change.added.values(), *change.removed.values()]
        change.touched += [rows[key] for key in change.changed for rows in (old, new)]
        if change.kinds:
            result[name] = change
    return result


class World:
    def __init__(self, client, session_factory, a: Tenant, b: Tenant, monkeypatch) -> None:
        self.client, self.session_factory, self.a, self.b = client, session_factory, a, b
        self._monkeypatch = monkeypatch
        self._counter = 0

    # building ------------------------------------------------------------------------------------------------------

    def new_id(self, prefix: str, tenant: Tenant) -> str:
        self._counter += 1
        return f"{prefix}{tenant.slug}{self._counter:04d}"

    def create(self, entity: str, tenant: Tenant, **overrides: Any) -> Made:
        async def scenario() -> Made:
            async with self.session_factory() as session:
                made = await BUILDERS[entity](BuildContext(self, session, tenant, entity), **overrides)
                await session.commit()
                return made

        return asyncio.run(scenario())

    def both(self, entity: str, **overrides: Any) -> Pair:
        return Pair(self.create(entity, self.a, **overrides), self.create(entity, self.b, **overrides))

    # calling ------------------------------------------------------------------------------------------------------

    def configure(self, **environment: str) -> None:
        """Set environment variables for the application, e.g. ``configure(AUTH_ENABLED="false")``."""
        for name, value in environment.items():
            self._monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    def call(self, role: str | None, method: str, path: str, *, tenant: Tenant | None = None, **kwargs: Any):
        """One request with the key of ``role`` in ``tenant`` (A unless given); ``role=None`` sends no key."""
        headers = {} if role is None else {"X-API-Key": (tenant or self.a).keys[role]}
        return self.client.request(method, path, headers=headers, **kwargs)

    # reading ------------------------------------------------------------------------------------------------------

    def rows(self, model: type, **where: Any) -> list[Any]:
        """Rows of ``model`` whose columns equal ``where``, read in a new session."""

        async def scenario() -> list[Any]:
            async with self.session_factory() as session:
                stmt = select(model).filter_by(**where).order_by(model.id)
                return list((await session.scalars(stmt)).all())

        return asyncio.run(scenario())

    def row(self, model: type, **where: Any) -> Any:
        found = self.rows(model, **where)
        assert len(found) == 1, f"{model.__name__} {where}: {len(found)} rows"
        return found[0]

    def snapshot(self, *tables: str) -> Snapshot:
        """Every row of the named tables (all tables unless named), read in a new session."""

        async def scenario() -> Snapshot:
            async with self.session_factory() as session:
                result: Snapshot = {}
                for table in Base.metadata.sorted_tables:
                    if tables and table.name not in tables:
                        continue
                    rows = [dict(row) for row in (await session.execute(select(table))).mappings()]
                    result[table.name] = {_row_key(table, row): row for row in rows}
                    assert len(result[table.name]) == len(rows), f"row keys of {table.name} are not unique"
                return result

        return asyncio.run(scenario())

    def diff(self, before: Snapshot) -> dict[str, Change]:
        """What changed since ``before``, for the tables in it; tables without a change are left out."""
        return compare(before, self.snapshot(*before))


def seed_tenant(session_factory, slug: str, tenant_id: str, roles: tuple[str, ...] = API_KEY_ROLES) -> Tenant:
    """A tenant with one active database key per role; its key IDs are ``key_<slug>_<role>``."""
    keys = {role: f"rg_v166-{slug}-{role}" for role in roles}
    key_ids = {
        role: seed_db_api_key(session_factory, key, tenant_id=tenant_id, role=role, key_id=f"key_{slug}_{role}")
        for role, key in keys.items()
    }
    return Tenant(slug, tenant_id, keys, key_ids)


@pytest.fixture
def world(client, session_factory, monkeypatch) -> World:
    """Tenants A and B with one active database key per role each; authentication is on."""
    a, b = (seed_tenant(session_factory, slug, f"{slug}-v166") for slug in (SLUG_A, SLUG_B))
    result = World(client, session_factory, a, b, monkeypatch)
    result.configure(AUTH_ENABLED="true")
    yield result
    get_settings.cache_clear()


# --- one prepared database, copied for every test ---------------------------------------------------------------------


@dataclass(frozen=True)
class Template:
    """The SQL of a database that holds the empty schema and the two tenants with their keys."""

    script: str
    a: Tenant
    b: Tenant


@pytest.fixture(scope="module")
def world_template(tmp_path_factory) -> Template:
    """What ``session_factory`` and ``world`` build, stored once per module (building it takes most of a short test)."""
    path = tmp_path_factory.mktemp("world") / "template.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path.as_posix()}", future=True)

    async def init_db() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    asyncio.run(init_db())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    a, b = (seed_tenant(factory, slug, f"{slug}-v166") for slug in (SLUG_A, SLUG_B))
    asyncio.run(engine.dispose())
    stored = sqlite3.connect(path)
    try:
        return Template("\n".join(stored.iterdump()), a, b)
    finally:
        stored.close()


@contextmanager
def copied_session_factory(template: Template) -> Iterator[async_sessionmaker]:
    """A session factory on a new in-memory copy of the template."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)

    async def restore() -> None:
        async with engine.connect() as connection:
            raw = await connection.get_raw_connection()
            await raw.driver_connection.executescript(template.script)

    asyncio.run(restore())
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        asyncio.run(engine.dispose())


def world_of(template: Template, client, session_factory, monkeypatch) -> World:
    """The world of a copied database; authentication is on."""
    result = World(client, session_factory, template.a, template.b, monkeypatch)
    result.configure(AUTH_ENABLED="true")
    return result
