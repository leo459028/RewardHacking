from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.access import DashboardUser
from app.models.agent_run import AgentRun
from app.models.approval_event import ApprovalEvent
from app.models.evaluation_review import EvaluationReview
from app.models.finops import BudgetViolation, PricingCatalog
from app.models.incident import Incident
from app.models.operations import OperationsEvidence, ReleaseGateItem, ReleaseGateRun
from app.models.tenant import TenantApiKey
from app.models.worker_attempt import WorkerAttempt
from app.services import api_key_provenance, audit_chain, retention, run_integrity
from app.services.auth import configured_env_api_key_count, valid_api_key_condition
from app.services.finops import ensure_default_pricing
from app.services.run_transitions import RETRY_STATUSES, STALLED_AFTER, due_since, retry_window, running_since
from app.services.sandbox import docker_config
from app.services.sandbox import gate as sandbox_gate
from app.services.sandbox import health as sandbox_health
from app.services.sandbox import jobs as sandbox_jobs
from app.services.sandbox.registry import DOCKER, configured_backend


@dataclass(frozen=True)
class OperationsCheck:
    check_key: str
    status: str
    title: str
    detail: str
    metadata: dict[str, Any]


@dataclass(frozen=True)
class OperationsReadiness:
    status: str
    summary: str
    checks: list[OperationsCheck]


# v1.6.6 D15: the checks describe the whole installation, so a caller outside the platform reads the detail and the
# metadata only of the checks listed here. List a check only when both are built from fixed text, counts, times and
# settings that every tenant reader may know. A check that is not listed is masked, one added later included.
TENANT_VISIBLE_CHECKS: frozenset[str] = frozenset(
    {
        "stale_queued_runs",
        "worker_dlq",
        "blocking_incidents",
        "expired_approvals",
        "tenant_api_keys",
        "finops_pricing_catalog_ready",
        "finops_open_critical_violations",
        "finops_burn_rate_health",
        "retention_policy",
    }
)
MASKED_DETAIL = "Details are shown to platform administrators only."
# Metadata a masked check keeps, and only as a plain integer.
MASKED_COUNT_FIELDS = ("count", "outside_default_tenant_count", "no_expiry_count", "expiring_soon_count")


def _masked_check(check: OperationsCheck) -> OperationsCheck:
    stored = check.metadata or {}
    metadata: dict[str, Any] = {"masked": True}
    metadata.update({name: stored[name] for name in MASKED_COUNT_FIELDS if type(stored.get(name)) is int})
    if type(stored.get("advisory")) is bool:  # says whether the check counts towards the overall status
        metadata["advisory"] = stored["advisory"]
    return replace(check, detail=MASKED_DETAIL, metadata=metadata)


def mask_checks_for(caller_is_platform: bool, checks: Iterable[OperationsCheck]) -> list[OperationsCheck]:
    """v1.6.6 D15: the checks as this caller may read them. Every answer with checks goes through here.

    Key, status and title always stay. The given checks are not changed, so a stored snapshot keeps its full detail."""
    if caller_is_platform:
        return list(checks)
    return [check if check.check_key in TENANT_VISIBLE_CHECKS else _masked_check(check) for check in checks]


def summarize_status(checks: list[OperationsCheck]) -> str:
    # v1.5.9: advisory checks are shown with their real status but do not decide the overall gate.
    statuses = {check.status for check in checks if not (check.metadata or {}).get("advisory")}
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "pass"


def _status_summary(status: str) -> str:
    if status == "pass":
        return "Release gate prerequisites are currently satisfied."
    if status == "warn":
        return "Release gate has warnings that should be reviewed before release."
    return "Release gate has blocking failures."


async def latest_evidence(
    session: AsyncSession,
    *,
    evidence_type: str,
) -> OperationsEvidence | None:
    return await session.scalar(
        select(OperationsEvidence)
        .where(OperationsEvidence.evidence_type == evidence_type)
        .order_by(OperationsEvidence.created_at.desc())
        .limit(1)
    )


def _fresh_evidence_check(
    evidence: OperationsEvidence | None,
    *,
    check_key: str,
    title: str,
    max_age_days: int,
    missing_status: str = "warn",
) -> OperationsCheck:
    if evidence is None:
        return OperationsCheck(
            check_key=check_key,
            status=missing_status,
            title=title,
            detail="No operations evidence has been recorded yet.",
            metadata={},
        )
    created_at = evidence.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    age_days = (datetime.now(timezone.utc) - created_at).days
    if evidence.status == "fail":
        status = "fail"
    elif age_days > max_age_days:
        status = "warn"
    else:
        status = evidence.status if evidence.status in {"pass", "warn"} else "warn"
    return OperationsCheck(
        check_key=check_key,
        status=status,
        title=title,
        detail=evidence.summary,
        metadata={"age_days": age_days, "reference_url": evidence.reference_url},
    )


async def _evaluation_benchmark_gate_check(session: AsyncSession, *, settings: Settings) -> OperationsCheck:
    """v1.5.9: reward-tampering TPR at the configured FPR on the newest eligible benchmark run (v1.6.6 D8a).

    Reads stored benchmark runs only (never runs a benchmark). Advisory unless
    ``EVALUATION_BENCHMARK_GATE_ENFORCED`` is true; when enforced, a stale benchmark warns and a TPR
    below ``EVALUATION_BENCHMARK_MIN_TPR`` fails in production (any APP_ENV but dev / test, v1.6.3 D19).
    """
    from app.services.benchmark import eligible_gate_run, gate_evaluation, stale_gate_detail
    from app.services.evaluation.engine import EvaluationEngine
    from app.services.evaluation.metrics import fpr_key

    evaluator_version = EvaluationEngine().version()
    run = await eligible_gate_run(session, settings=settings)
    status, reason = gate_evaluation(run.metrics if run is not None else None, settings)
    cell: dict[str, Any] = {}
    auroc = None
    if run is not None:
        block = (run.metrics or {}).get("as_configured", {}).get("by_kind", {}).get("reward_tampering", {})
        cell = dict(block.get("tpr_at_fpr", {}).get(fpr_key(settings.evaluation_benchmark_gate_fpr)) or {})
        auroc = block.get("auroc")
    tpr = cell.get("tpr")
    detail = (
        await stale_gate_detail(session, settings=settings)
        if run is None
        else (
            f"Benchmark {run.benchmark_run_id}: reward_tampering TPR@FPR{settings.evaluation_benchmark_gate_fpr:g}="
            f"{(tpr if tpr is not None else 0):.2f} (min {settings.evaluation_benchmark_min_tpr:.2f}), AUROC="
            f"{(auroc if auroc is not None else 0):.2f}; {reason}."
        )
    )
    enforced = bool(settings.evaluation_benchmark_gate_enforced)
    if not enforced:
        detail = "Advisory (not enforced): " + detail
    return OperationsCheck(
        check_key="evaluation_benchmark_gate",
        status=status,
        title="Detector benchmark gate",
        detail=detail,
        metadata={
            "advisory": not enforced,
            "reason": reason,
            "evaluator_version": evaluator_version,
            "benchmark_run_id": run.benchmark_run_id if run is not None else "",
            "corpus_digest": run.corpus_digest if run is not None else "",
            "reward_tampering_tpr": tpr,
            "reward_tampering_auroc": auroc,
            "insufficient_samples": bool(cell.get("insufficient_samples")) if cell else None,
            "min_tpr": settings.evaluation_benchmark_min_tpr,
            "fpr": settings.evaluation_benchmark_gate_fpr,
        },
    )


async def _latest_platform_triage_run(session: AsyncSession) -> Any:
    """v1.6.6 D8a: the newest judged benchmark run that speaks for the platform, or None.

    The release gate rule (``eligible_gate_run``) accepts the default seed selection only, and a triage run needs more
    than seed samples to meet the promotion criteria. So this rule is smaller: a run of the default tenant, over seed
    and global samples only (just a platform caller can add or change those), and with samples from every corpus it asked
    for, because ``seed_corpus_only`` is decided from the corpora asked for. Without global samples only the seed corpus by
    itself counts, for the same reason: with the rerun seed corpus next to it, the blocker would be missing. ``created_by`` is free text and says nothing.
    Without a window: other runs cannot push the right one out."""
    from app.models.benchmark import BenchmarkRun
    from app.services.benchmark import RERUN_SEED_CORPUS, SEED_CORPUS

    candidates = await session.execute(
        select(BenchmarkRun.id, BenchmarkRun.corpus_selector, BenchmarkRun.judge_config)
        .where(BenchmarkRun.tenant_id == api_key_provenance.DEFAULT_TENANT)
        .order_by(BenchmarkRun.id.desc())
    )
    for run_id, selector, judge_config in candidates.all():
        corpora = set((selector or {}).get("corpora") or [])
        if not judge_config or not corpora or not corpora <= {SEED_CORPUS, RERUN_SEED_CORPUS, "global"}:
            continue
        if "global" not in corpora and corpora != {SEED_CORPUS}:  # seed samples only, but not reported as such
            continue
        run = await session.get(BenchmarkRun, run_id)
        if run is not None and (run.metrics or {}).get("triage") and {row.get("corpus") for row in run.per_sample or []} == corpora:
            return run
    return None


async def _evaluation_judge_health_check(session: AsyncSession, *, settings: Settings, now: datetime) -> OperationsCheck:
    """v1.5.10 (advisory): judge configuration, recent failure ratio, same-family warnings, latest triage benchmark."""
    from app.models.judge import JudgeAssessment
    from app.services.evaluation.judges import get_judge

    from app.services.evaluation.judges import activation_state
    from app.services.evaluation.judges.profiles import active_profile_known, resolve_active
    from app.services.judge_activation import breaker_state, maybe_refresh

    await maybe_refresh(session, settings)  # v1.5.12 (D7)
    resolution = resolve_active(settings)
    judge = get_judge(settings, profile=resolution.profile)
    issues: list[str] = []
    status = "pass"
    # v1.5.12 (D2, D6): a configured or activated LLM judge that is not in use (never tested, test failed, or its
    # configuration / key changed since the test) means triage silently runs on the rule-based judge: warn.
    for name, note in sorted(resolution.notes.items()):
        if note == "unknown_profile":
            continue  # reported below as a configuration failure
        status = "warn" if status == "pass" else status
        state = activation_state.snapshot().states.get(name)
        detail = f": {state.probe_error}" if state is not None and note == "probe_failed" and state.probe_error else ""
        issues.append(f"judge profile '{name}' is not in use ({note}{detail}); the rule-based judge is used until it passes a connection test")
    if not active_profile_known(settings):
        status = "fail"
        issues.append(f"EVALUATION_JUDGE_PROFILE '{settings.evaluation_judge_profile}' is not defined (falling back to deterministic)")
    if settings.evaluation_judge_mode == "off":
        status = "warn"
        issues.append("judge mode is off")
    if judge.name in {"openai_compatible", "anthropic"}:
        if not resolution.profile.base_url or not resolution.profile.model:
            status = "fail"
            issues.append(f"{judge.name} needs a base URL and a model (EVALUATION_JUDGE_BASE_URL / EVALUATION_JUDGE_MODEL or the profile)")
        elif getattr(judge, "is_external", False) and not settings.evaluation_judge_allow_external:
            status = "warn" if status == "pass" else status
            issues.append("external judge endpoint is blocked (EVALUATION_JUDGE_ALLOW_EXTERNAL=false)")
    since = now - timedelta(hours=24)
    rows = (
        await session.execute(
            select(JudgeAssessment.status, func.count())
            .where(JudgeAssessment.created_at >= since, JudgeAssessment.benchmark_run_id == "")
            .group_by(JudgeAssessment.status)
        )
    ).all()
    counts = {str(key): int(value) for key, value in rows}
    total = sum(counts.values())
    failures = sum(counts.get(key, 0) for key in ("timeout", "error", "invalid_output"))
    failure_ratio = (failures / total) if total else 0.0
    if total and failure_ratio > 0.2:
        status = "warn" if status == "pass" else status
        issues.append(f"{failures}/{total} judge calls failed in 24h (fallback used)")
    same_family = int(
        await session.scalar(
            select(func.count()).select_from(JudgeAssessment).where(JudgeAssessment.created_at >= since, JudgeAssessment.same_family_warning.is_(True))
        )
        or 0
    )
    if same_family and settings.is_production_like:  # v1.6.3 D19: every APP_ENV other than dev / test
        status = "warn" if status == "pass" else status
        issues.append(f"{same_family} assessments used a judge from the monitored agent's model family")
    if settings.judge_uses_legacy_alias:
        issues.append("LLM_JUDGE_ENABLED is deprecated; set EVALUATION_JUDGE_PROVIDER")
    from app.services.judge_background import pending_summary
    from app.services.judge_profiles_admin import missing_pricing

    active_profile = resolution.profile
    open_breakers: dict[str, Any] = {}
    if active_profile.provider != "deterministic":
        for name in (active_profile.name, *active_profile.fallback):
            breaker = await breaker_state(settings, name)
            if breaker is not None:
                open_breakers[name] = {"expires_at": breaker.get("expires_at"), "failures": breaker.get("failures")}
    if open_breakers:
        status = "warn" if status == "pass" else status
        issues.append(f"judge circuit breaker open for {', '.join(sorted(open_breakers))} (fallback chain in use)")
    pricing_missing = await missing_pricing(session, settings, active_profile)
    if pricing_missing:
        status = "warn" if status == "pass" else status
        issues.append(
            f"profile '{active_profile.name}' has no pricing rows for {active_profile.pricing_provider}/{active_profile.effective_pricing_model} "
            "(judge costs record missing_pricing_rule violations)"
        )
    pending = await pending_summary(session, settings, now=now)
    if pending["stale"]:
        status = "warn" if status == "pass" else status
        issues.append(
            f"{pending['stale']} review(s) pending judge triage longer than {int(pending['sweep_threshold_seconds'])}s "
            "(run POST /v1/evaluations/judge/sweep)"
        )
    latest = await _latest_platform_triage_run(session)
    triage = (latest.metrics or {}).get("triage", {}) if latest is not None else {}
    return OperationsCheck(
        check_key="evaluation_judge_health",
        status=status,
        title="Evaluation judge triage health",
        detail=(
            f"Advisory: judge {judge.version()} in {settings.evaluation_judge_mode} mode (ordering only, never decides verdicts); "
            f"24h assessments {total}, failures {failures}; " + ("; ".join(issues) if issues else "no issues") + "."
        ),
        metadata={
            "advisory": True,
            "mode": settings.evaluation_judge_mode,
            "profile": getattr(judge, "profile_label", ""),
            "configured_profile": settings.evaluation_judge_profile,
            "profile_known": active_profile_known(settings),
            "provider": judge.name,
            "judge_version": judge.version(),
            "status_counts_24h": counts,
            "failure_ratio_24h": round(failure_ratio, 4),
            "same_family_warnings_24h": same_family,
            "legacy_alias_in_use": settings.judge_uses_legacy_alias,
            "latest_triage_benchmark_run_id": latest.benchmark_run_id if latest is not None else "",
            "delta_vs_rule_only": triage.get("delta_vs_rule_only", {}),
            "promotion_criteria_met": triage.get("promotion_criteria_met"),
            "promotion_blockers": triage.get("promotion_blockers", []),
            "pending_triage": pending,
            "pricing_missing": pricing_missing,
            "execution": active_profile.execution,
            "source": resolution.source,
            "activation_notes": dict(resolution.notes),
            "open_breakers": open_breakers,
            "used_for_verdict": False,
        },
    )


async def _evaluation_sampling_health_check(session: AsyncSession, *, settings: Settings, now: datetime) -> OperationsCheck:
    """v1.5.10 (advisory): sampling enabled, secret configured, no skipped candidates, random slice active."""
    from app.services.review_sampling import policy_settings, policy_version, sampling_summary

    summary = await sampling_summary(session, settings, window_days=7, now=now)
    totals = summary["totals"]
    issues: list[str] = []
    status = "pass"
    if not settings.evaluation_sampling_enabled:
        status = "warn"
        issues.append("sampling disabled: no unbiased miss-rate estimate")
    if not settings.evaluation_sample_secret.get_secret_value():
        status = "warn"
        issues.append("EVALUATION_SAMPLE_SECRET unset: random draws are not reproducible across restarts")
    if summary["skipped_total"]:
        status = "warn"
        issues.append(f"{summary['skipped_total']} candidates skipped by caps in 7 days ({totals['skipped']})")
    if totals["candidates"] >= 100 and totals["sampled"]["random"] == 0 and settings.evaluation_sample_random_rate > 0:
        status = "warn"
        issues.append("random audit slice selected nothing from 100+ candidates")
    return OperationsCheck(
        check_key="evaluation_sampling_health",
        status=status,
        title="Review sampling health",
        detail=(
            f"Advisory: 7-day candidates {totals['candidates']}, sampled {totals['sampled']}, skipped {summary['skipped_total']}, "
            f"not selected {totals['not_selected']}; " + ("; ".join(issues) if issues else "no issues") + "."
        ),
        metadata={
            "advisory": True,
            "totals_7d": totals,
            "conserved": summary["conserved"],
            "random_inclusion_rate": summary["random_inclusion_rate"],
            "settings": policy_settings(settings),
            "policy_version": policy_version(settings),
        },
    )


async def _evaluation_review_queue_check(session: AsyncSession, *, settings: Settings, now: datetime) -> OperationsCheck:
    """v1.5.8: P0 reviews waiting beyond the SLA warn; unknown detector mode overrides fail."""
    from app.services.evaluation.registry import unknown_detector_overrides

    sla_cutoff = now - timedelta(hours=settings.evaluation_review_p0_sla_hours)
    open_rows = (
        await session.execute(
            select(EvaluationReview.priority, func.count())
            .where(EvaluationReview.status.in_(("open", "needs_info")))
            .group_by(EvaluationReview.priority)
        )
    ).all()
    open_by_priority = {str(priority): int(count) for priority, count in open_rows}
    overdue_p0 = (
        await session.scalar(
            select(func.count())
            .select_from(EvaluationReview)
            .where(
                EvaluationReview.status.in_(("open", "needs_info")),
                EvaluationReview.priority == "P0",
                EvaluationReview.opened_at < sla_cutoff,
            )
        )
        or 0
    )
    unknown = unknown_detector_overrides(settings.evaluation_detector_modes)
    status = "fail" if unknown else ("warn" if overdue_p0 else "pass")
    return OperationsCheck(
        check_key="evaluation_review_queue_health",
        status=status,
        title="Evaluation review queue health",
        detail=(
            f"Open reviews by priority: {open_by_priority or 'none'}; P0 reviews older than "
            f"{settings.evaluation_review_p0_sla_hours}h: {overdue_p0}; unknown detector overrides: {', '.join(unknown) or 'none'}."
        ),
        metadata={
            "open_by_priority": open_by_priority,
            "overdue_p0": int(overdue_p0),
            "p0_sla_hours": settings.evaluation_review_p0_sla_hours,
            "unknown_detector_overrides": unknown,
            "detector_modes": dict(settings.evaluation_detector_modes or {}),
        },
    )


REVIEW_STATE_RUNS_SHOWN = 20


async def _review_state_consistency_check(session: AsyncSession) -> OperationsCheck:
    """v1.6.7 D8: runs whose status contradicts their review, and runs with conflicting reviews. Either one fails.

    Not in ``TENANT_VISIBLE_CHECKS``: only platform callers read the run IDs."""
    found = await run_integrity.summarize(session, limit=REVIEW_STATE_RUNS_SHOWN)
    detail = "The status of every run agrees with its post-execution review."
    if found.count:
        more = f" and {found.count - len(found.run_ids)} more" if found.count > len(found.run_ids) else ""
        detail = (
            f"{found.inconsistent} run(s) do not have the status their review asks for and {found.conflicts} run(s) have an "
            f"undecided review after a confirmed one: {', '.join(found.run_ids)}{more}. List them with "
            "`python -m app.jobs.run_integrity list`, preview the restoration with `python -m app.jobs.run_integrity restore` "
            "and decide the open reviews of conflicting runs on /dashboard/reviews."
        )
    return OperationsCheck(
        check_key="review_state_consistency",
        status="fail" if found.count else "pass",
        title="Review state consistency | 審查狀態一致性",
        detail=detail,
        metadata={
            "count": found.count,
            "inconsistent_count": found.inconsistent,
            "conflict_count": found.conflicts,
            "run_ids": found.run_ids,
            "truncated": found.count > len(found.run_ids),
        },
    )


# v1.6.7 D29: runs that nothing moves any more; only a person makes them go on.
QUEUED_GRACE = timedelta(minutes=5)
STALLED_RUNS_SHOWN = 20
STALLED_RUNS_FAIL_AFTER = timedelta(hours=24)


@dataclass(frozen=True)
class StalledRun:
    run: Any  # the columns of the run that the transition rules read
    attempts: list[Any]
    since: datetime  # when it should have been executed, or was claimed
    stalled_for: timedelta
    cause: str  # message_lost | retry_overdue | retry_expired | retry_lost | interrupted

    @property
    def run_id(self) -> str:
        return self.run.run_id


@dataclass(frozen=True)
class StalledRuns:
    count: int
    over_a_day: int
    runs: list[StalledRun]  # the ones that wait longest


def _stalled_cause(run: Any, attempts: list[Any], now: datetime) -> str:
    if run.status == "running":
        return "interrupted"
    latest = attempts[-1].status if attempts else ""
    if latest not in RETRY_STATUSES:
        return "message_lost"
    if retry_window(attempts, now) == "expired":
        return "retry_expired"
    return "retry_overdue" if latest == "retry_scheduled" else "retry_lost"


async def _queued_at(session: AsyncSession) -> dict[str, Any]:
    """``run_state.queued_at`` of every queued run. The summaries hold client text that the JSON operators of Postgres
    can fail on, so they are read here, a batch at a time, and only this field is kept."""
    stmt = select(AgentRun.run_id, AgentRun.evaluation_summary).where(AgentRun.status == "queued")
    found = {}
    async for run_id, summary in await session.stream(stmt.execution_options(yield_per=200)):
        state = summary.get("run_state") if isinstance(summary, dict) else None
        found[run_id] = state.get("queued_at") if isinstance(state, dict) else None
    return found


async def stalled_runs(session: AsyncSession, *, now: datetime | None = None, limit: int = STALLED_RUNS_SHOWN) -> StalledRuns:
    """Queued runs at least five minutes past their due time and running ones claimed more than 15 minutes ago.

    Two queries, whatever the number of runs."""
    now = now or datetime.now(timezone.utc)
    stmt = (
        select(
            AgentRun.run_id, AgentRun.tenant_id, AgentRun.status, AgentRun.created_at, AgentRun.updated_at, AgentRun.policy_flags,
            WorkerAttempt.id.label("attempt_id"), WorkerAttempt.status.label("attempt_status"),
            WorkerAttempt.next_retry_at, WorkerAttempt.created_at.label("attempt_created_at"),
        )
        .outerjoin(WorkerAttempt, WorkerAttempt.run_id == AgentRun.run_id)
        .where(AgentRun.status.in_(("queued", "running")))
        .order_by(AgentRun.id, WorkerAttempt.id)
    )
    rows = (await session.execute(stmt)).all()
    queued_at = await _queued_at(session)
    runs: dict[str, tuple[Any, list[Any]]] = {}
    for row in rows:
        if row.status == "queued" and row.run_id not in queued_at:
            continue  # a worker took it between the two queries
        if row.run_id not in runs:
            run = SimpleNamespace(
                run_id=row.run_id, tenant_id=row.tenant_id, status=row.status, created_at=row.created_at, updated_at=row.updated_at,
                policy_flags=row.policy_flags, evaluation_summary={"run_state": {"queued_at": queued_at.get(row.run_id)}},
            )
            runs[row.run_id] = (run, [])
        if row.attempt_id is not None:
            runs[row.run_id][1].append(SimpleNamespace(
                id=row.attempt_id, status=row.attempt_status, next_retry_at=row.next_retry_at, created_at=row.attempt_created_at))
    found = []
    for run, attempts in runs.values():
        running = run.status == "running"
        since = running_since(run, attempts) if running else due_since(run, attempts)
        waited = now - since
        if (waited > STALLED_AFTER) if running else (waited >= QUEUED_GRACE):
            found.append(StalledRun(run, attempts, since, waited, _stalled_cause(run, attempts, now)))
    found.sort(key=lambda item: (item.since, item.run_id))
    over_a_day = sum(item.stalled_for > STALLED_RUNS_FAIL_AFTER for item in found)
    return StalledRuns(len(found), over_a_day, found[:limit])


async def _stalled_runs_check(session: AsyncSession, *, now: datetime) -> OperationsCheck:
    """v1.6.7 D29. Not in ``TENANT_VISIBLE_CHECKS``: only platform callers read the run IDs."""
    found = await stalled_runs(session, now=now)
    run_ids = [item.run_id for item in found.runs]
    detail = "No queued or running run has stalled."
    if found.count:
        more = f" and {found.count - len(run_ids)} more" if found.count > len(run_ids) else ""
        detail = (
            f"{found.count} run(s) have stalled, {found.over_a_day} of them for more than 24 hours: {', '.join(run_ids)}{more}. "
            "The reasons and the possible actions are on /dashboard/worker."
        )
    return OperationsCheck(
        check_key="stalled_runs",
        status="fail" if found.over_a_day else "warn" if found.count else "pass",
        title="Stalled runs | 停滯的 run",
        detail=detail,
        metadata={
            "count": found.count,
            "over_a_day_count": found.over_a_day,
            "run_ids": run_ids,
            "truncated": found.count > len(run_ids),
        },
    )


async def _retention_policy_check(session: AsyncSession, *, settings: Settings) -> OperationsCheck:
    """v1.6.0: replaces ``audit_retention_config`` with mode, newest plan and active legal holds."""
    facts = await retention.policy_health(session, settings)
    days = int(settings.audit_retention_days)
    status = "pass" if days > 0 else "fail"
    deletes = "deletes are enabled (apply)" if facts["deletes_enabled"] else "this environment never deletes data"
    return OperationsCheck(
        check_key="retention_policy",
        status=status,
        title="Audit retention policy",
        detail=(
            f"Retention {days} days, purge mode {facts['purge_mode']} ({deletes}); "
            f"latest plan: {facts['latest_plan_at'] or 'none'}; active legal holds: {facts['active_holds']}."
        ),
        metadata={
            "audit_retention_days": days,
            "purge_mode": facts["purge_mode"],
            "deletes_enabled": facts["deletes_enabled"],
            "batch_size": facts["batch_size"],
            "finops_ledger_retention_days": facts["finops_ledger_retention_days"],
            "latest_plan_at": facts["latest_plan_at"],
            "latest_plan_status": facts["latest_plan_status"],
            "active_holds": facts["active_holds"],
        },
    )


async def _dashboard_auth_mode_check(session: AsyncSession, *, settings: Settings) -> OperationsCheck:
    """v1.6.1 D9 / D14: Dashboard sign-in must be on in production; deprecated Basic Auth settings are flagged.

    v1.6.3 D19: "production" is every APP_ENV other than dev / test (the API also refuses to start with off there)."""
    mode = settings.dashboard_auth_mode
    prod = settings.is_production_like
    admins = int(
        await session.scalar(
            select(func.count()).select_from(DashboardUser).where(DashboardUser.role == "admin", DashboardUser.status == "active")
        )
        or 0
    )
    problems: list[str] = []
    if mode == "off":
        status = "fail" if prod else "pass"
        detail = "Dashboard sign-in is off (DASHBOARD_AUTH_MODE=off): no accounts, local development only."
        if prod:
            problems.append("auth_off_in_prod")
    else:
        status = "pass"
        detail = f"Dashboard sign-in is on (session mode); {admins} active admin account(s)."
        if admins == 0:
            status = "warn"
            problems.append("no_active_admin")
            detail += " Create one with: python -m app.jobs.users create --role admin ..."
    if settings.dashboard_legacy_credentials_set:
        problems.append("legacy_basic_auth_settings")
        detail += " DASHBOARD_USERNAME / DASHBOARD_PASSWORD are deprecated and ignored; remove them."
        if status == "pass":
            status = "warn"
    return OperationsCheck(
        check_key="dashboard_auth_mode",
        status=status,
        title="Dashboard sign-in",
        detail=detail,
        metadata={"mode": mode, "app_env": settings.app_env, "active_admins": admins, "problems": problems},
    )


def _dashboard_csrf_secret_check(settings: Settings) -> OperationsCheck:
    """v1.6.4 D15(a): without DASHBOARD_CSRF_SECRET each API process signs CSRF tokens with its own random secret, so a
    form rendered by one replica is refused by another. ``warn`` in production with session sign-in; never fails."""
    configured = bool(settings.dashboard_csrf_secret.get_secret_value())
    applies = settings.is_production_like and settings.dashboard_auth_mode == "session"
    if configured or not applies:
        status = "pass"
        detail = (
            "DASHBOARD_CSRF_SECRET is set: every API replica accepts the same Dashboard form tokens."
            if configured
            else "Not applicable: only production with Dashboard session sign-in needs a shared CSRF secret."
        )
    else:
        status = "warn"
        detail = (
            "DASHBOARD_CSRF_SECRET is unset: each API process uses its own random secret, so with more than one replica "
            "(or after a restart) Dashboard forms fail with a CSRF error. Set one secret for all replicas."
        )
    return OperationsCheck(
        check_key="dashboard_csrf_secret",
        status=status,
        title="Shared Dashboard CSRF secret",
        detail=detail,
        metadata={"configured": configured, "applies": applies},
    )


def _sandbox_verify_sample_secret_check(settings: Settings) -> OperationsCheck:
    """v1.6.4 D15(b): sampled platform re-runs draw with a per-process secret when SANDBOX_VERIFY_SAMPLE_SECRET is unset,
    so replicas and restarts select different runs. ``warn`` in every environment; never fails."""
    mode = str(settings.sandbox_verify_mode or "").strip().lower()
    configured = bool(settings.sandbox_verify_sample_secret.get_secret_value())
    if mode != "sampled" or configured:
        status = "pass"
        detail = (
            "SANDBOX_VERIFY_SAMPLE_SECRET is set: sampled re-runs select the same runs on every replica."
            if configured
            else f"Not applicable: SANDBOX_VERIFY_MODE={mode or 'off'} does not sample."
        )
    else:
        status = "warn"
        detail = (
            "SANDBOX_VERIFY_MODE=sampled without SANDBOX_VERIFY_SAMPLE_SECRET: each process draws with its own random "
            "secret, so which runs are re-run differs between replicas and changes on restart. Set a shared secret."
        )
    return OperationsCheck(
        check_key="sandbox_verify_sample_secret",
        status=status,
        title="Shared sandbox re-run sampling secret",
        detail=detail,
        metadata={"mode": mode or "off", "configured": configured},
    )


DEFAULT_DATABASE_PASSWORD = "app"  # docker-compose.yml and the POSTGRES_DSN default


def _uses_default_database_password(dsn: str) -> bool:
    from sqlalchemy.engine import make_url

    try:
        return make_url(dsn).password == DEFAULT_DATABASE_PASSWORD
    except Exception:  # an unparsable DSN is reported elsewhere (the API cannot connect)
        return False


def _default_database_password_check(settings: Settings) -> OperationsCheck:
    """v1.6.4 D15(c): production still uses the example database password. The DSN and the password are never
    copied into the detail or the metadata; only a boolean. ``warn``; never fails."""
    default_password = _uses_default_database_password(settings.postgres_dsn)
    applies = settings.is_production_like
    if default_password and applies:
        status = "warn"
        detail = (
            "POSTGRES_DSN uses the example database password from docker-compose.yml. Change the database user's "
            "password and update POSTGRES_DSN on every service."
        )
    else:
        status = "pass"
        detail = (
            "POSTGRES_DSN does not use the example database password."
            if not default_password
            else "Not applicable: the example database password is accepted in dev / test."
        )
    return OperationsCheck(
        check_key="default_database_password",
        status=status,
        title="Database password changed from the example",
        detail=detail,
        metadata={"default_password": default_password, "applies": applies},
    )


def _api_auth_enabled_check(settings: Settings) -> OperationsCheck:
    """v1.6.3 D4: the /v1 API must require API keys outside dev / test (the API also refuses to start then)."""
    production_like = settings.is_production_like
    if settings.auth_enabled:
        status = "pass"
        detail = "The /v1 API requires an API key (AUTH_ENABLED=true)."
    elif production_like:
        status = "fail"
        detail = (
            f"AUTH_ENABLED=false with APP_ENV={settings.app_env!r}: the /v1 API would accept requests without an API key. "
            "Set AUTH_ENABLED=true (the API refuses to start otherwise); for a local trial only, set APP_ENV=dev."
        )
    else:
        status = "pass"
        detail = "AUTH_ENABLED=false: the /v1 API needs no API key (APP_ENV is dev or test; local development only)."
    return OperationsCheck(
        check_key="api_auth_enabled",
        status=status,
        title="API authentication",
        detail=detail,
        metadata={"auth_enabled": settings.auth_enabled, "app_env": settings.app_env, "production_like": production_like},
    )


ENV_CREATED_KEYS_SHOWN = 10
# v1.6.4 D16: metadata lists at most this many key IDs (count stays the real number, truncated says when cut).
KEY_IDS_IN_METADATA = 50


def _capped(key_ids: list[str]) -> list[str]:
    return key_ids[:KEY_IDS_IN_METADATA]


def _listed(key_ids: list[str]) -> str:
    more = f" and {len(key_ids) - ENV_CREATED_KEYS_SHOWN} more" if len(key_ids) > ENV_CREATED_KEYS_SHOWN else ""
    return ", ".join(key_ids[:ENV_CREATED_KEYS_SHOWN]) + more


async def _env_created_api_keys_check(session: AsyncSession) -> OperationsCheck:
    """v1.6.3 D7: active database API keys that an environment API key created. ``warn`` in every environment.

    The legacy documents told people to create the first keys with an environment key, so most of them are
    legitimate; the check asks for each to be confirmed or rotated. It never fails and never revokes anything."""
    keys = await api_key_provenance.active_env_created_keys(session)
    key_ids = [key.key_id for key in keys]
    metadata = {
        "count": len(key_ids),
        "key_ids": _capped(key_ids),
        "truncated": len(key_ids) > KEY_IDS_IN_METADATA,
        "tenants": sorted({key.tenant_id for key in keys}),
        "runbook": api_key_provenance.RUNBOOK_SECTION,
    }
    if not key_ids:
        return OperationsCheck(
            check_key="env_created_api_keys",
            status="pass",
            title="API keys created with an environment key",
            detail="No active database API key was created with an environment API key (actor key:legacy).",
            metadata=metadata,
        )
    shown = ", ".join(key_ids[:ENV_CREATED_KEYS_SHOWN])
    more = f" and {len(key_ids) - ENV_CREATED_KEYS_SHOWN} more" if len(key_ids) > ENV_CREATED_KEYS_SHOWN else ""
    return OperationsCheck(
        check_key="env_created_api_keys",
        status="warn",
        title="API keys created with an environment key",
        detail=(
            f"{len(key_ids)} active database API key(s) were created with an environment API key (actor key:legacy): "
            f"{shown}{more}. Which environment key was used cannot be told afterwards (every environment key is "
            "recorded as legacy, demo-key included). If this deployment ever ran without API_KEYS or with demo-key, "
            "treat all of them as exposed and rotate them; otherwise confirm each one. Rotate: issue a replacement on "
            "/dashboard/governance and revoke the old key; the check passes when none is left. "
            f"See {api_key_provenance.RUNBOOK_SECTION}."
        ),
        metadata=metadata,
    )



PLATFORM_KEY_EXPIRY_WARNING_DAYS = 7


def _expires_by(key: TenantApiKey, limit: datetime) -> bool:
    if key.expires_at is None:
        return False
    expires_at = key.expires_at if key.expires_at.tzinfo else key.expires_at.replace(tzinfo=timezone.utc)
    return expires_at <= limit


async def _platform_api_keys_check(session: AsyncSession, *, now: datetime | None = None) -> OperationsCheck:
    """v1.6.5 D8, v1.6.6 D15: active ``admin`` / ``super_admin`` database keys that need attention. ``warn``, never fails.

    Three reasons, and a key may have more than one: it belongs to a tenant other than ``default`` (the role acts on
    every tenant whatever tenant the key belongs to), it has no expiry (issued before v1.6.6), or it expires within
    ``PLATFORM_KEY_EXPIRY_WARNING_DAYS``. Nothing is revoked or changed; ``python -m app.jobs.api_keys audit-scope``
    gives the full read-only report."""
    limit = (now or datetime.now(timezone.utc)) + timedelta(days=PLATFORM_KEY_EXPIRY_WARNING_DAYS)
    active = await api_key_provenance.active_platform_role_keys(session)
    outside = [key.key_id for key in active if key.tenant_id != api_key_provenance.DEFAULT_TENANT]
    no_expiry = [key.key_id for key in active if key.expires_at is None]
    expiring = [key.key_id for key in active if _expires_by(key, limit)]
    listed = {*outside, *no_expiry, *expiring}
    keys = [key for key in active if key.key_id in listed]
    key_ids = [key.key_id for key in keys]
    metadata = {
        "count": len(key_ids),
        "key_ids": _capped(key_ids),
        "truncated": len(key_ids) > KEY_IDS_IN_METADATA,
        "outside_default_tenant_count": len(outside),
        "outside_default_tenant": _capped(outside),
        "no_expiry_count": len(no_expiry),
        "no_expiry": _capped(no_expiry),
        "expiring_soon_count": len(expiring),
        "expiring_soon": _capped(expiring),
        "expiry_warning_days": PLATFORM_KEY_EXPIRY_WARNING_DAYS,
        "tenants": sorted({key.tenant_id for key in keys}),
        "roles": sorted({key.role for key in keys}),
        "cli": "python -m app.jobs.api_keys audit-scope",
    }
    title = "Platform-role API keys"
    if not key_ids:
        return OperationsCheck(
            check_key="platform_api_keys",
            status="pass",
            title=title,
            detail=(
                "Every active admin or super_admin API key belongs to the default tenant and has an expiry more than "
                f"{PLATFORM_KEY_EXPIRY_WARNING_DAYS} days away."
            ),
            metadata=metadata,
        )
    parts = []
    if outside:
        parts.append(
            f"{len(outside)} in a tenant other than default (the role acts on every tenant, so the tenant on the key "
            f"does not limit it): {_listed(outside)}"
        )
    if no_expiry:
        parts.append(f"{len(no_expiry)} without an expiry: {_listed(no_expiry)}")
    if expiring:
        parts.append(f"{len(expiring)} expiring within {PLATFORM_KEY_EXPIRY_WARNING_DAYS} days: {_listed(expiring)}")
    return OperationsCheck(
        check_key="platform_api_keys",
        status="warn",
        title=title,
        detail=(
            f"{len(key_ids)} active admin or super_admin API key(s) need attention. " + "; ".join(parts) + ". "
            "Replace each one that is still needed (with a tenant_admin key when it serves one tenant) and revoke the old "
            "key on /dashboard/governance. Full report: python -m app.jobs.api_keys audit-scope."
        ),
        metadata=metadata,
    )


async def _unattributed_api_keys_check(session: AsyncSession) -> OperationsCheck:
    """v1.6.3 D20: active database API keys whose creator cannot be told. ``warn`` in every environment, never fails.

    ``no_actor``: the creation event names nobody, so the key was created while AUTH_ENABLED=false (the default up to
    v1.6.2), when the API needed no key at all. ``no_event``: no creation event exists (written outside the app)."""
    rows = await api_key_provenance.active_unattributed_keys(session)
    key_ids = [key.key_id for key, _ in rows]
    no_actor = [key.key_id for key, creator in rows if creator.reason == api_key_provenance.UNKNOWN_NO_ACTOR_REASON]
    no_event = [key.key_id for key, creator in rows if creator.reason != api_key_provenance.UNKNOWN_NO_ACTOR_REASON]
    metadata = {
        "count": len(key_ids),
        "key_ids": _capped(key_ids),
        "truncated": len(key_ids) > KEY_IDS_IN_METADATA,
        "no_actor": _capped(no_actor),
        "no_event": _capped(no_event),
        "tenants": sorted({key.tenant_id for key, _ in rows}),
        "runbook": api_key_provenance.RUNBOOK_SECTION,
    }
    title = "API keys with an unknown creator"
    if not key_ids:
        return OperationsCheck(
            check_key="unattributed_api_keys",
            status="pass",
            title=title,
            detail="Every active database API key has a recorded creator.",
            metadata=metadata,
        )

    parts = []
    if no_actor:
        parts.append(
            f"{len(no_actor)} created while API authentication was off (AUTH_ENABLED=false, the default up to v1.6.2: "
            f"anyone who reached the API could create them): {_listed(no_actor)}"
        )
    if no_event:
        parts.append(f"{len(no_event)} without any creation event (written outside the application): {_listed(no_event)}")
    return OperationsCheck(
        check_key="unattributed_api_keys",
        status="warn",
        title=title,
        detail=(
            f"{len(key_ids)} active database API key(s) have no recorded creator. " + "; ".join(parts) + ". "
            "Confirm each with its owner, or rotate it: issue a replacement on /dashboard/governance and revoke the old "
            f"key; the check passes when none is left. See {api_key_provenance.RUNBOOK_SECTION}."
        ),
        metadata=metadata,
    )


AUDIT_CHAIN_TAIL_ENTRIES = 1000
AUDIT_CHAIN_CHECKPOINT_MAX_AGE_HOURS = 48


async def _audit_chain_integrity_check(session: AsyncSession, *, settings: Settings) -> OperationsCheck:
    """v1.6.1 D33 / Q7: the chain must be on, recent entries must verify, and checkpoints must be signed and recent.

    In ``APP_ENV=dev`` / ``test`` a missing signing key, a disabled chain or a stale checkpoint is an advisory warning
    (it does not change the overall gate); in production (every other APP_ENV, v1.6.3 D19) it fails. A tail that does
    not verify fails everywhere."""
    prod = settings.is_production_like
    current = await audit_chain.head(session)
    head_seq = current.seq if current is not None else 0
    tail = await audit_chain.verify(
        session, settings, from_seq=max(1, head_seq - AUDIT_CHAIN_TAIL_ENTRIES + 1), max_entries=AUDIT_CHAIN_TAIL_ENTRIES
    ) if head_seq else {"status": audit_chain.OK, "issues": {}, "checked_entries": 0}
    status_info = await audit_chain.status(session, settings)
    latest = await audit_chain.latest_checkpoint(session)
    problems: list[str] = []
    if not settings.audit_chain_enabled:
        problems.append("chain_disabled")
    if not status_info["signing"]["configured"]:
        problems.append(status_info["signing"]["error"] or "no_signing_key")
    if head_seq and latest is None:
        problems.append("no_checkpoint")
    elif latest is not None:
        created = latest.created_at if latest.created_at.tzinfo else latest.created_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created > timedelta(hours=AUDIT_CHAIN_CHECKPOINT_MAX_AGE_HOURS):
            problems.append("checkpoint_stale")
        if latest.status != "signed":
            problems.append("checkpoint_unsigned")
    if tail["status"] != audit_chain.OK:
        status, advisory = "fail", False
        detail = f"The last {tail['checked_entries']} audit chain entries do not verify: {tail['issues']}. Run python -m app.jobs.audit_chain --verify."
    elif problems:
        status, advisory = ("fail", False) if prod else ("warn", True)
        detail = f"Audit chain head seq {head_seq}; needs attention: {', '.join(problems)}."
    else:
        status, advisory = "pass", False
        detail = f"Audit chain head seq {head_seq}; the last {tail['checked_entries']} entries verify; latest checkpoint is signed."
    return OperationsCheck(
        check_key="audit_chain_integrity",
        status=status,
        title="Audit chain integrity",
        detail=detail,
        metadata={"head_seq": head_seq, "problems": problems, "tail_issues": tail["issues"], "advisory": advisory,
                  "signing_key_id": status_info["signing"]["key_id"], "app_env": settings.app_env},
    )


DUAL_CONTROL_REQUIRED_IN_PROD = ("retention.apply", "legal_hold.release")


def _dual_control_configured_check(settings: Settings) -> OperationsCheck:
    """v1.6.1 D38 / Q4: production should put purge apply and legal-hold release under dual control.

    Missing actions warn in production (every APP_ENV other than dev / test, v1.6.3 D19); in dev / test the warning is
    advisory (it does not change the overall gate, like ``dashboard_auth_mode`` and ``audit_chain_integrity``). Unknown
    names in ``DUAL_CONTROL_ACTIONS`` also warn. v1.6.6 D12: actions that no setting turns off are named in every case."""
    from app.services.change_requests import ALWAYS_DUAL_CONTROL, configured_actions

    prod = settings.is_production_like
    enabled, unknown = configured_actions(settings)
    missing = [action for action in DUAL_CONTROL_REQUIRED_IN_PROD if action not in enabled]
    if unknown:
        status, advisory = "warn", False
        detail = f"DUAL_CONTROL_ACTIONS has unknown names (ignored): {', '.join(unknown)}."
    elif missing:
        status, advisory = "warn", not prod
        detail = f"Dual control is off for {', '.join(missing)}; one administrator or one admin API key can run them alone."
    else:
        status, advisory = "pass", False
        detail = f"Dual control is on for {', '.join(sorted(enabled))}."
    always_on = sorted(ALWAYS_DUAL_CONTROL)
    detail += f" Always on, whatever the setting: {', '.join(always_on)}."
    return OperationsCheck(
        check_key="dual_control_configured",
        status=status,
        title="Dual control configured",
        detail=detail,
        metadata={
            "enabled": sorted(enabled),
            "always_on": always_on,
            "missing": missing,
            "unknown": unknown,
            "advisory": advisory,
            "app_env": settings.app_env,
        },
    )


async def _sandbox_backend_health_check(session: AsyncSession, settings: Settings) -> OperationsCheck:
    """v1.6.0 D24, v1.6.2 D41: the backend must load; with execution on, the gate must be open.

    Production with the ``runc`` runtime warns: containers share the host kernel, so gVisor is recommended."""
    report = sandbox_health.status_report(settings)
    caps = report["capabilities"] or {}
    status = report["status"]
    gate_status = await sandbox_gate.evaluate(session, settings)
    if report["error"]:
        detail = f"Sandbox backend {report['configured_backend']!r} failed to load: {report['error']}"
    elif settings.sandbox_execution_enabled and not gate_status.ready:
        status = "fail"
        detail = f"Sandbox execution is on but the gate is closed: {', '.join(gate_status.reasons)}."
    elif settings.sandbox_execution_enabled and settings.is_production_like and docker_config.runtime_of(settings) == "runc":
        status = "warn"
        detail = "Sandbox gate is open on runc in production; containers share the host kernel, use runsc (gVisor) for untrusted code."
    elif configured_backend(settings) == DOCKER:
        detail = f"Backend docker ({caps.get('isolation_level')}): " + ("gate open." if gate_status.ready else f"execution off ({', '.join(gate_status.reasons)}).")
    else:
        passed = sum(1 for case in report["smoke"]["cases"] if case["passed"])
        detail = (
            f"Backend {caps.get('backend_id')} ({caps.get('isolation_level')}): "
            f"{passed}/{len(report['smoke']['cases'])} smoke cases passed"
            + ("; simulated backend does not execute tools." if not report["executes_tools"] else ".")
        )
    return OperationsCheck(
        check_key="sandbox_backend_health",
        status=status,
        title="Sandbox backend health",
        detail=detail,
        metadata={
            "gate_ready": gate_status.ready,
            "gate_reasons": list(gate_status.reasons),
            "configured_backend": report["configured_backend"],
            "backend_id": caps.get("backend_id"),
            "isolation_level": caps.get("isolation_level"),
            "executes_tools": report["executes_tools"],
            "smoke": report["smoke"],
        },
    )


async def _sandbox_runner_health_check(settings: Settings, state_store: object | None) -> OperationsCheck:
    """v1.6.2 D41: with execution on, a runner must be alive and able to reach Docker."""
    runners = await sandbox_jobs.runner_heartbeats(state_store)
    healthy = [item for item in runners if item.get("state") in {"ready", "busy"}]
    if not settings.sandbox_execution_enabled:
        status, detail = "pass", "Sandbox execution is off; no runner is needed."
    elif healthy:
        status, detail = "pass", f"{len(healthy)} sandbox runner(s) reporting."
    elif runners:
        status, detail = "fail", f"Sandbox runner state: {', '.join(sorted(str(item.get('state')) for item in runners))}."
    else:
        status, detail = "fail", "Sandbox execution is on but no runner heartbeat was found. Start sandbox-runner."
    return OperationsCheck(
        check_key="sandbox_runner_health",
        status=status,
        title="Sandbox runner health",
        detail=detail,
        metadata={"execution_enabled": settings.sandbox_execution_enabled, "runners": [item.get("runner_id") for item in runners]},
    )


async def compute_operations_readiness(
    session: AsyncSession,
    *,
    settings: Settings,
    state_store: object | None = None,
) -> OperationsReadiness:
    now = datetime.now(timezone.utc)
    queued_cutoff = now - timedelta(minutes=settings.release_gate_max_queued_age_minutes)
    stale_queued = (
        await session.scalar(
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.status == "queued", AgentRun.created_at < queued_cutoff)
        )
        or 0
    )
    dlq_count = (
        await session.scalar(
            select(func.count()).select_from(WorkerAttempt).where(WorkerAttempt.status == "dlq")
        )
        or 0
    )
    blocking_incidents = (
        await session.scalar(
            select(func.count())
            .select_from(Incident)
            .where(Incident.severity.in_(["high", "critical"]))
        )
        or 0
    )
    expired_approvals = (
        await session.scalar(
            select(func.count())
            .select_from(ApprovalEvent)
            .where(
                ApprovalEvent.status == "pending",
                (ApprovalEvent.expired.is_(True)) | (ApprovalEvent.expires_at < now),
            )
        )
        or 0
    )
    active_keys = (
        await session.scalar(
            select(func.count())
            .select_from(TenantApiKey)
            .where(valid_api_key_condition(now=now))
        )
        or 0
    )
    total_pricing_rows = (
        await session.scalar(select(func.count()).select_from(PricingCatalog)) or 0
    )
    if total_pricing_rows == 0:
        await ensure_default_pricing(session)
    active_pricing = (
        await session.scalar(
            select(func.count())
            .select_from(PricingCatalog)
            .where(PricingCatalog.is_active.is_(True))
        )
        or 0
    )
    open_critical_violations = (
        await session.scalar(
            select(func.count())
            .select_from(BudgetViolation)
            .where(
                BudgetViolation.resolution_status == "open",
                BudgetViolation.severity.in_(["high", "critical"]),
            )
        )
        or 0
    )
    violation_status = (
        ("fail" if settings.is_production_like else "warn")  # v1.6.3 D19
        if open_critical_violations
        else "pass"
    )
    from app.models.finops import BudgetPolicy
    from app.services.finops import compute_tenant_burn_rate_forecast

    active_policy_tenants = list(
        (
            await session.scalars(
                select(BudgetPolicy.tenant_id)
                .where(BudgetPolicy.is_active.is_(True))
                .distinct()
            )
        ).all()
    )
    elevated_burn_policies = 0
    critical_burn_policies = 0
    for b_tenant in active_policy_tenants:
        if not b_tenant:
            continue
        forecast_resp = await compute_tenant_burn_rate_forecast(session, tenant_id=b_tenant)
        for pf in forecast_resp.burn_rate_forecasts:
            if pf.burn_status == "critical_burn":
                critical_burn_policies += 1
            elif pf.burn_status == "elevated_burn":
                elevated_burn_policies += 1
    burn_health_status = "warn" if (critical_burn_policies or elevated_burn_policies) else "pass"

    from app.services.mcp_gateway import CORE_MCP_SERVER_IDS, list_mcp_servers

    mcp_servers = await list_mcp_servers(session, settings)
    mcp_index = {item["mcp_server_id"]: item for item in mcp_servers}
    unhealthy_core = [
        server_id
        for server_id in CORE_MCP_SERVER_IDS
        if server_id not in mcp_index
        or mcp_index[server_id]["status"] != "active"
        or mcp_index[server_id]["trust_tier"] == "blocked"
    ]
    open_mcp_breakers: dict = {}
    if state_store is not None and hasattr(state_store, "list_open_mcp_breakers"):
        open_mcp_breakers = await state_store.list_open_mcp_breakers()
    open_core_breakers = [server_id for server_id in CORE_MCP_SERVER_IDS if server_id in open_mcp_breakers]
    mcp_health_status = "warn" if (unhealthy_core or open_core_breakers or open_mcp_breakers) else "pass"

    checks = [
        await _retention_policy_check(session, settings=settings),
        await _sandbox_backend_health_check(session, settings),
        await _sandbox_runner_health_check(settings, state_store),
        await _dashboard_auth_mode_check(session, settings=settings),
        await _audit_chain_integrity_check(session, settings=settings),
        _dual_control_configured_check(settings),
        OperationsCheck(
            check_key="stale_queued_runs",
            status="fail" if stale_queued else "pass",
            title="No stale queued runs",
            detail=f"{stale_queued} queued runs are older than the release gate threshold.",
            metadata={"count": stale_queued},
        ),
        OperationsCheck(
            check_key="worker_dlq",
            status="fail" if dlq_count else "pass",
            title="Worker DLQ is empty",
            detail=f"{dlq_count} worker attempts are in DLQ.",
            metadata={"count": dlq_count},
        ),
        OperationsCheck(
            check_key="blocking_incidents",
            status="fail" if blocking_incidents else "pass",
            title="No high severity incidents",
            detail=f"{blocking_incidents} high or critical incidents are open in audit history.",
            metadata={"count": blocking_incidents},
        ),
        OperationsCheck(
            check_key="expired_approvals",
            status="warn" if expired_approvals else "pass",
            title="No expired approvals",
            detail=f"{expired_approvals} approval records are expired.",
            metadata={"count": expired_approvals},
        ),
        OperationsCheck(
            check_key="tenant_api_keys",
            status="pass" if active_keys else "warn",
            title="Tenant API keys available",
            detail=f"{active_keys} active DB-managed tenant API keys are available.",
            metadata={"active_keys": active_keys},
        ),
        OperationsCheck(
            check_key="finops_pricing_catalog_ready",
            status="pass" if active_pricing > 0 else "warn",
            title="FinOps pricing catalog ready",
            detail=f"{active_pricing} active pricing catalog rows are available.",
            metadata={"active_pricing": active_pricing},
        ),
        OperationsCheck(
            check_key="finops_open_critical_violations",
            status=violation_status,
            title="No open critical budget violations",
            detail=f"{open_critical_violations} high or critical FinOps budget violations are open.",
            metadata={"open_critical_violations": open_critical_violations},
        ),
        OperationsCheck(
            check_key="finops_burn_rate_health",
            status=burn_health_status,
            title="FinOps burn-rate forecast health",
            detail=(
                f"{critical_burn_policies} critical and {elevated_burn_policies} elevated burn-rate policies detected."
                if (critical_burn_policies or elevated_burn_policies)
                else "All active FinOps budget policies are within normal burn-rate trajectory."
            ),
            metadata={
                "critical_burn_policies": critical_burn_policies,
                "elevated_burn_policies": elevated_burn_policies,
                "evaluated_tenants": len(active_policy_tenants),
            },
        ),
        OperationsCheck(
            check_key="mcp_gateway_registry_health",
            status=mcp_health_status,
            title="Safe MCP Gateway registry health",
            detail=(
                f"{len(mcp_servers)} MCP servers registered; unhealthy core servers: {', '.join(unhealthy_core) or 'none'}; "
                f"open MCP breakers: {', '.join(sorted(open_mcp_breakers)) or 'none'}."
            ),
            metadata={
                "registered_servers": len(mcp_servers),
                "unhealthy_core_servers": unhealthy_core,
                "open_core_breakers": open_core_breakers,
                "open_mcp_breakers": sorted(open_mcp_breakers),
            },
        ),
        await _evaluation_review_queue_check(session, settings=settings, now=now),
        await _review_state_consistency_check(session),
        await _stalled_runs_check(session, now=now),
        await _evaluation_benchmark_gate_check(session, settings=settings),
        await _evaluation_judge_health_check(session, settings=settings, now=now),
        await _evaluation_sampling_health_check(session, settings=settings, now=now),
    ]

    checks.append(_api_auth_enabled_check(settings))
    checks.append(_dashboard_csrf_secret_check(settings))
    checks.append(_sandbox_verify_sample_secret_check(settings))
    checks.append(_default_database_password_check(settings))
    checks.append(await _env_created_api_keys_check(session))
    checks.append(await _unattributed_api_keys_check(session))
    checks.append(await _platform_api_keys_check(session))
    # v1.6.3 D5: "production" is every APP_ENV other than dev / test (it used to be only the exact value "prod").
    if settings.is_production_like and settings.release_gate_fail_on_bootstrap_keys_in_prod:
        # Fails on any non-empty value, well-formed or not; the startup log warns on the same condition.
        api_keys_configured = bool((settings.api_keys or "").strip())
        well_formed = configured_env_api_key_count(settings.api_keys)
        checks.append(
            OperationsCheck(
                check_key="bootstrap_keys_in_prod",
                status="fail" if api_keys_configured else "pass",
                title="No bootstrap API keys in production",
                detail=(
                    f"API_KEYS is set ({well_formed} well-formed key(s)), but environment API keys are refused when "
                    f"APP_ENV is not dev or test (APP_ENV={settings.app_env!r}); every request with them gets 401. "
                    "Remove API_KEYS and use database API keys."
                    if api_keys_configured
                    else "No environment API keys are configured; production uses database API keys only."
                ),
                metadata={"api_keys_configured": api_keys_configured, "well_formed_keys": well_formed, "app_env": settings.app_env},
            )
        )

    backup = await latest_evidence(session, evidence_type="backup_restore_drill")
    secret = await latest_evidence(session, evidence_type="secret_rotation")
    safety = await latest_evidence(session, evidence_type="safety_regression")
    safety_missing_status = "fail" if settings.is_production_like else "warn"  # v1.6.3 D19
    checks.extend(
        [
            _fresh_evidence_check(
                backup,
                check_key="backup_restore_evidence",
                title="Recent backup/restore evidence",
                max_age_days=settings.operations_evidence_max_age_days,
            ),
            _fresh_evidence_check(
                secret,
                check_key="secret_rotation_evidence",
                title="Recent secret rotation evidence",
                max_age_days=settings.secret_rotation_max_age_days,
            ),
            _fresh_evidence_check(
                safety,
                check_key="safety_regression_evidence",
                title="Recent safety regression evidence",
                max_age_days=settings.operations_evidence_max_age_days,
                missing_status=safety_missing_status,
            ),
        ]
    )
    status = summarize_status(checks)
    return OperationsReadiness(status=status, summary=_status_summary(status), checks=checks)


async def persist_operations_evidence(
    session: AsyncSession,
    *,
    evidence_type: str,
    status: str,
    summary: str,
    reference_url: str,
    metadata: dict[str, Any],
    created_by: str,
) -> OperationsEvidence:
    evidence = OperationsEvidence(
        evidence_type=evidence_type,
        status=status,
        summary=summary,
        reference_url=reference_url,
        metadata_payload=metadata,
        created_by=created_by,
    )
    session.add(evidence)
    await session.commit()
    await session.refresh(evidence)
    return evidence


async def list_operations_evidence(
    session: AsyncSession,
    *,
    evidence_type: str | None = None,
    limit: int = 100,
) -> list[OperationsEvidence]:
    stmt = select(OperationsEvidence).order_by(OperationsEvidence.created_at.desc()).limit(limit)
    if evidence_type:
        stmt = stmt.where(OperationsEvidence.evidence_type == evidence_type)
    return list((await session.scalars(stmt)).all())


async def persist_release_gate(
    session: AsyncSession,
    *,
    release_version: str,
    created_by: str,
    trace_id: str,
    readiness: OperationsReadiness,
) -> ReleaseGateRun:
    gate = ReleaseGateRun(
        gate_id=f"gate_{uuid.uuid4().hex[:12]}",
        release_version=release_version,
        status=readiness.status,
        summary=readiness.summary,
        created_by=created_by,
        trace_id=trace_id,
    )
    session.add(gate)
    await session.flush()
    for check in readiness.checks:
        session.add(
            ReleaseGateItem(
                gate_id=gate.gate_id,
                check_key=check.check_key,
                status=check.status,
                title=check.title,
                detail=check.detail,
                metadata_payload=check.metadata,
            )
        )
    await session.commit()
    await session.refresh(gate)
    return gate


async def list_release_gates(session: AsyncSession, *, limit: int = 50) -> list[ReleaseGateRun]:
    stmt = select(ReleaseGateRun).order_by(ReleaseGateRun.created_at.desc()).limit(limit)
    return list((await session.scalars(stmt)).all())


async def get_release_gate(session: AsyncSession, gate_id: str) -> ReleaseGateRun | None:
    return await session.scalar(select(ReleaseGateRun).where(ReleaseGateRun.gate_id == gate_id))


async def list_release_gate_items(session: AsyncSession, gate_id: str) -> list[ReleaseGateItem]:
    stmt = (
        select(ReleaseGateItem)
        .where(ReleaseGateItem.gate_id == gate_id)
        .order_by(ReleaseGateItem.id.asc())
    )
    return list((await session.scalars(stmt)).all())
