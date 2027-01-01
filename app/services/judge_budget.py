"""v1.6.9 P2: cost cap, resume and single-session lock of LLM-judged benchmark runs (plan D4-D7, D12).

What counts as spent is computed from the stored assessments of a ``benchmark_run_id``, so it survives an interruption:

- recorded tokens, at the price the FinOps ledger would use for them (discount, multiplier and currency included, tax not);
- an attempt that was sent but got no HTTP response (a timeout, a lost connection) counts at its worst case, whatever a
  retry brought; so does the input or output side an answer reports no usage for. The bounds are in
  ``fallback["unmetered"]``;
- an HTTP error response, a refused connection and a call that was never sent cost nothing.

Before each call the worst case of that call is added to what is spent; when the sum is over the cap nothing is sent.
Otherwise the row is committed first, as an interrupted call at its worst case, and updated with the result afterwards: a
process that dies during the call leaves a row that counts and that a resume judges again.
Judges stay advisory: nothing here reads or writes a verdict, a priority or a run status.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Iterable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import load_only

from app.core.config import get_settings
from app.core.decimals import format_decimal_plain
from app.models.benchmark import BenchmarkRun
from app.models.finops import PricingCatalog
from app.models.judge import JudgeAssessment
from app.schemas.finops import UsageEventCreateRequest
from app.services.benchmark import BenchmarkError
from app.services.evaluation.judges.base import JudgeInput, JudgeOutput
from app.services.evaluation.judges.profiles import get_profile
from app.services.evaluation.judges.prompt import build_messages, prompt_version
from app.services.finops.ledger import _billable_quantity, _usage_from_payload, resolve_fx_rate
from app.services.finops.pricing import _lookup_pricing

COST_CAP = "cost_cap"
DAILY_TOKEN_CAP = "daily_token_cap"
JUDGE_UNAVAILABLE = "judge_unavailable"
# So many calls in a row without an answer mean that the judge is out of service (a revoked key, no credit, no network).
# Going on would end the run without the other samples, and a finished run cannot be resumed.
MAX_FAILED_CALLS = 5
REUSABLE_STATUSES = frozenset({"ok", "invalid_output"})  # the others are judged again by a resume (D5)
# Added to the message bytes of every attempt: the output schema and the role markers of the chat format.
REQUEST_OVERHEAD_TOKENS = 1024
# What the answers depend on besides the prompt (the provider and the model are also in ``judge_version``). Not the key, the
# timeout or the retries, so that a run can go on after one of them changed.
CONFIG_FIELDS = ("name", "base_url", "model", "reasoning_effort", "structured_output", "max_output_tokens", "strip_reasoning")
_ZERO = Decimal("0")
_MILLION = 1_000_000


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CallBound:
    """The most one call can use: tokens per attempt and the attempts the client may make."""

    input_tokens: int
    output_tokens: int
    attempts: int = 1


@dataclass(frozen=True)
class PriceTier:
    """USD price from ``start`` tokens of one usage event on."""

    start: int
    per_token: Decimal
    minimum: Decimal = _ZERO

    def cost(self, tokens: int) -> Decimal:
        return max(tokens * self.per_token, self.minimum) if tokens > 0 else _ZERO


@dataclass(frozen=True)
class JudgePrices:
    """An empty tuple means no price; it costs 0 (only allowed for a judge that is not external)."""

    input: tuple[PriceTier, ...] = ()
    output: tuple[PriceTier, ...] = ()

    @property
    def complete(self) -> bool:
        return bool(self.input and self.output)

    def cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return _tier_cost(self.input, input_tokens) + _tier_cost(self.output, output_tokens)

    def worst_case(self, bound: CallBound) -> Decimal:
        one = _highest_cost(self.input, bound.input_tokens) + _highest_cost(self.output, bound.output_tokens)
        return bound.attempts * one


def _tier_cost(tiers: tuple[PriceTier, ...], tokens: int) -> Decimal:
    return next((tier.cost(tokens) for tier in reversed(tiers) if tier.start <= tokens), _ZERO)


def _highest_cost(tiers: tuple[PriceTier, ...], tokens: int) -> Decimal:
    """The dearest amount for any number of tokens up to ``tokens``: a higher tier may be cheaper than the end of a lower one."""
    ends = [min(tokens, following.start - 1) for following in tiers[1:]] + [tokens]
    return max((tier.cost(end) for tier, end in zip(tiers, ends) if tier.start <= tokens), default=_ZERO)


def _usd_rate(pricing: PricingCatalog) -> tuple[Decimal, bool]:
    """Exchange rate to USD by way of the ledger's base currency, and whether every rate was known."""
    currency = (pricing.currency or "").strip().upper()
    if currency == "USD":
        return Decimal("1"), True
    rate, source = resolve_fx_rate(currency, "", pricing)
    usd, usd_source = resolve_fx_rate("USD", "")
    return rate / usd, "missing_fx_rate" not in {source, usd_source}


async def _tier(
    session: AsyncSession, *, tenant_id: str, provider: str, model: str, unit: str, start: int, require_rate: bool
) -> PriceTier | None:
    """The price of a usage event as ``judge_triage._record_output_usage`` writes it, looked up by the ledger's own rule."""

    def event(quantity: int):
        return _usage_from_payload(
            UsageEventCreateRequest(
                tenant_id=tenant_id, provider=provider, model_name=model, resource_type="model", resource_subtype="chat_completion",
                usage_unit=unit, quantity=Decimal(quantity), **{unit: quantity}, phase="actual", status="success",
            )
        )

    pricing = await _lookup_pricing(session, event(start))
    if pricing is None:
        return None
    rate, known = _usd_rate(pricing)
    if require_rate and not known:
        return None
    net = (1 - Decimal(str(pricing.discount_rate or 0))) * Decimal(str(pricing.multiplier or 1)) * Decimal(str(pricing.unit_price or 0))
    unit_cost = max(net, _ZERO) * rate
    return PriceTier(
        start=start,
        per_token=_billable_quantity(event(_MILLION), pricing) / _MILLION * unit_cost,
        minimum=Decimal(str(pricing.minimum_billable_quantity or 0)) * unit_cost,
    )


async def load_prices(session: AsyncSession, *, tenant_id: str, provider: str, model: str, require_rate: bool = False) -> JudgePrices:
    """Input and output prices of a judge. ``require_rate``: a price without a known exchange rate is no price (the ledger
    would count it 1:1 and record a violation). A free quota is not deducted, so the spend is never understated."""
    thresholds = await session.execute(
        select(PricingCatalog.input_threshold_tokens_min, PricingCatalog.input_threshold_tokens_max).where(
            PricingCatalog.provider == provider, PricingCatalog.is_active.is_(True)
        )
    )
    starts = {1}
    for low, high in thresholds.all():
        starts.update(value for value in (low, high + 1 if high is not None else None) if value is not None and value > 1)
    where = {"tenant_id": tenant_id, "provider": provider, "model": model, "require_rate": require_rate}
    found = [await _tier(session, unit="input_tokens", start=start, **where) for start in sorted(starts)]
    known = [tier for tier in found if tier is not None]
    tiers: tuple[PriceTier, ...] = ()
    if found[0] is not None:
        # A range without a price of its own counts at the dearest known price instead of being free.
        dearest = max(known, key=lambda tier: tier.per_token)
        tiers = tuple(tier or PriceTier(start, dearest.per_token, dearest.minimum) for start, tier in zip(sorted(starts), found))
    output = await _tier(session, unit="output_tokens", start=1, **where)
    return JudgePrices(input=tiers, output=(output,) if output is not None else ())


def _pricing_key(profile: Any, model: str) -> dict[str, str]:
    """Provider and model the ledger prices a judge of this ``JudgeProfile`` (or none) under (``judge_triage._record_output_usage``)."""
    if profile is None:
        return {"provider": "custom", "model": model}
    return {"provider": profile.pricing_provider, "model": profile.effective_pricing_model or model}


# ---------------------------------------------------------------------------
# What one call can cost and did cost
# ---------------------------------------------------------------------------


def call_bound(judge: Any, judge_input: JudgeInput, *, default_output_tokens: int) -> CallBound:
    """A token is at least one byte, so the bytes of the messages bound the input tokens. ``auto`` structured output may
    send one request per mode, and each of them may be retried."""
    messages = build_messages(judge_input, "0" * 16)  # the nonce of a real call has the same length
    size = sum(len(part.encode("utf-8", "surrogatepass")) for message in messages for part in message.values())
    adapter = getattr(judge, "adapter", None)
    modes = len(adapter.supported_modes()) if adapter is not None and getattr(judge, "structured_output", "") == "auto" else 1
    return CallBound(
        input_tokens=size + REQUEST_OVERHEAD_TOKENS,
        output_tokens=int(getattr(judge, "max_output_tokens", 0) or default_output_tokens),
        attempts=modes * (1 + int(getattr(judge, "max_retries", 0) or 0)),
    )


def unmetered_bounds(output: JudgeOutput, bound: CallBound) -> list[CallBound]:
    """What may have been billed beyond the tokens the output reports."""
    found = []
    # A judge that failed without saying how many requests it made raised an exception: assume the worst.
    unknown = output.status in {"timeout", "error"} and not output.attempts
    lost = bound.attempts if unknown else output.unanswered
    if lost:
        found.append(CallBound(bound.input_tokens, bound.output_tokens, lost))
    if output.status in REUSABLE_STATUSES:  # the provider answered
        if not output.input_tokens:
            found.append(CallBound(bound.input_tokens, 0))
        if not output.output_tokens:
            found.append(CallBound(0, bound.output_tokens))
    return found


def unmetered_payload(bounds: Iterable[CallBound]) -> dict[str, Any]:
    """The part of ``JudgeAssessment.fallback`` that ``assessment_cost`` reads."""
    stored = [asdict(bound) for bound in bounds]
    return {"unmetered": stored} if stored else {}


def assessment_cost(row: JudgeAssessment, prices: JudgePrices) -> Decimal:
    cost = prices.cost(int(row.input_tokens or 0), int(row.output_tokens or 0))
    return sum((prices.worst_case(CallBound(**bound)) for bound in (row.fallback or {}).get("unmetered") or []), cost)


def config_digest(judge: Any) -> str:
    """Digest of ``CONFIG_FIELDS``, so the address of the endpoint itself is not stored."""
    values = {name: getattr(judge, name, None) for name in CONFIG_FIELDS}
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# The budget of one benchmark run
# ---------------------------------------------------------------------------


@dataclass
class JudgeBudget:
    """Spend and stored results of one ``benchmark_run_id``; every LLM profile of the run shares the cap (D6)."""

    benchmark_run_id: str
    cap_usd: Decimal
    prices: dict[str, JudgePrices]
    versions: dict[str, str]
    configs: dict[str, str]
    spent: dict[str, Decimal] = field(default_factory=dict)
    # (profile, sample) -> prompt version of each pass -> input digest
    expected: dict[tuple[str, str], Mapping[str, str]] = field(default_factory=dict)
    newest: dict[tuple[str, str, str], JudgeAssessment] = field(default_factory=dict)
    # Adopted rows whose session ended before their tokens were completely in the FinOps ledger.
    unledgered: list[JudgeAssessment] = field(default_factory=list)
    failed_in_a_row: dict[str, int] = field(default_factory=dict)  # by profile, calls of this session only

    def expect(self, digests: Mapping[str, Mapping[str, str]]) -> None:
        """``digests``: what every LLM profile of this run has to judge, by sample and pass."""
        self.expected = {(profile, sample_id): passes for profile in self.prices for sample_id, passes in digests.items()}

    def adopt(self, rows: Iterable[JudgeAssessment]) -> None:
        """Take over the rows of earlier sessions, oldest first. One that does not belong refuses the resume (D5)."""
        rows = list(rows)
        for row in rows:
            digest = self.expected.get((row.profile, row.sample_id), {}).get(row.prompt_version)
            judge = (row.judge_version, (row.fallback or {}).get("config_digest"))
            if digest is None or digest != row.input_digest or judge != (self.versions.get(row.profile), self.configs.get(row.profile)):
                raise resume_mismatch(self.benchmark_run_id)
        for row in rows:
            self.add(row)
            if (row.input_tokens or row.output_tokens) and not row.usage_id:
                self.unledgered.append(row)

    def add(self, row: JudgeAssessment) -> None:
        self.spent[row.profile] = self.spent.get(row.profile, _ZERO) + assessment_cost(row, self.prices[row.profile])
        self.newest[(row.profile, row.sample_id, row.prompt_version)] = row

    def reusable(self, profile: str, sample_id: str, prompt_version: str) -> JudgeAssessment | None:
        row = self.newest.get((profile, sample_id, prompt_version))
        return row if row is not None and row.status in REUSABLE_STATUSES else None

    @property
    def total(self) -> Decimal:
        return sum(self.spent.values(), _ZERO)

    def cost_of(self, profile: str) -> Decimal:
        return self.spent.get(profile, _ZERO)

    def check_call(self, profile: str, bound: CallBound) -> None:
        """Raise before a call whose worst case does not fit any more. A judge without a price is never stopped."""
        worst = self.prices[profile].worst_case(bound)
        if worst > 0 and self.total + worst > self.cap_usd:
            raise self.stopped(COST_CAP)

    def check_answer(self, profile: str, status: str, error: str) -> None:
        """Raise after ``MAX_FAILED_CALLS`` calls in a row that got no answer. A call that was not sent is no failure."""
        failed = status in {"timeout", "error"}
        self.failed_in_a_row[profile] = self.failed_in_a_row.get(profile, 0) + 1 if failed else 0
        if self.failed_in_a_row[profile] >= MAX_FAILED_CALLS:
            progress = self._progress(JUDGE_UNAVAILABLE)
            raise BenchmarkError(
                "benchmark_judge_unavailable",
                f"The benchmark is incomplete: '{profile}' gave no answer to {MAX_FAILED_CALLS} calls in a row (last: {error or status}); "
                f"{progress['spent_usd']} USD spent, {progress['judged_samples']} judged, {progress['remaining_samples']} remaining. "
                f"Check the key, credit, connection and timeout of the judge, then resume {self.benchmark_run_id}.",
                409,
                extra=progress,
            )

    def _progress(self, reason: str) -> dict[str, Any]:
        """``judged_samples`` counts samples with a usable answer for every pass, per profile; the rest is what a resume judges."""
        judged = sum(
            all(self.reusable(profile, sample_id, version) for version in passes) for (profile, sample_id), passes in self.expected.items()
        )
        return {
            "benchmark_run_id": self.benchmark_run_id,
            "judged_samples": judged,
            "remaining_samples": len(self.expected) - judged,
            "spent_usd": format_decimal_plain(self.total),
            "reason": reason,
        }

    def stopped(self, reason: str) -> BenchmarkError:
        progress = self._progress(reason)
        limit = (
            f"the cost cap of {format_decimal_plain(self.cap_usd)} USD leaves no room for the next call"
            if reason == COST_CAP
            else "the tenant's daily judge token cap is used up"
        )
        then = f"Resume {self.benchmark_run_id} with a higher cap to continue." if self.newest else "Nothing was judged: start a new run with a higher cap."
        return BenchmarkError(
            "benchmark_judge_budget_reached",
            f"The benchmark is incomplete: {limit} ({progress['spent_usd']} USD spent, {progress['judged_samples']} judged, "
            f"{progress['remaining_samples']} remaining). {then}",
            409,
            extra=progress,
        )


def resume_mismatch(benchmark_run_id: str) -> BenchmarkError:
    return BenchmarkError(
        "benchmark_resume_mismatch",
        f"{benchmark_run_id} holds judge results for other samples, profiles, judge settings, prompt versions or inputs than this request. "
        "Resume with the original selection and judge configuration, or start a new run.",
        409,
    )


def usable_cost_cap(cap: Decimal) -> bool:
    """A sane amount only: the cap is printed in full in messages, and ``1e-999999999`` would be a text of gigabytes."""
    return cap.is_finite() and Decimal("0.00000001") <= cap <= Decimal("1000000") and len(cap.as_tuple().digits) <= 28


async def open_budget(
    session: AsyncSession, judges: list[Any], *, tenant_id: str, benchmark_run_id: str, cap_usd: Decimal
) -> JudgeBudget:
    """Budget of the LLM judges of a run; refuses an external judge without an input and an output price."""
    if not usable_cost_cap(cap_usd):
        raise BenchmarkError("benchmark_judge_cost_cap_invalid", "max_judge_cost_usd must be greater than 0 and at most 1000000.", 422)
    prices: dict[str, JudgePrices] = {}
    versions: dict[str, str] = {}
    configs: dict[str, str] = {}
    for judge in judges:
        external = bool(getattr(judge, "is_external", False))
        label = judge.profile_label
        key = _pricing_key(getattr(judge, "profile", None), judge.model)
        prices[label] = await load_prices(session, tenant_id=tenant_id, require_rate=external, **key)
        versions[label] = judge.version()
        configs[label] = config_digest(judge)
        if external and not prices[label].complete:
            raise BenchmarkError(
                "benchmark_judge_price_missing",
                f"External judge '{label}' needs an active input and output price in a currency with a known exchange rate "
                f"(provider '{key['provider']}', model '{key['model']}') before it can be measured.",
                422,
            )
    return JudgeBudget(benchmark_run_id=benchmark_run_id, cap_usd=cap_usd, prices=prices, versions=versions, configs=configs)


# ---------------------------------------------------------------------------
# Resume, lock and progress
# ---------------------------------------------------------------------------


async def resumable_rows(session: AsyncSession, *, tenant_id: str, benchmark_run_id: str) -> list[JudgeAssessment]:
    """Stored rows of an unfinished run, oldest first. An unknown ID and one of another tenant get the same answer."""
    owner = await session.scalar(select(BenchmarkRun.tenant_id).where(BenchmarkRun.benchmark_run_id == benchmark_run_id))
    if owner == tenant_id:
        raise BenchmarkError("benchmark_run_finished", f"{benchmark_run_id} is finished and cannot be resumed.", 409)
    statement = select(JudgeAssessment).where(JudgeAssessment.benchmark_run_id == benchmark_run_id, JudgeAssessment.tenant_id == tenant_id)
    rows = list((await session.scalars(statement.order_by(JudgeAssessment.id))).all()) if owner is None else []
    if not rows:
        raise BenchmarkError("benchmark_run_not_found", "Benchmark run not found.", 404)
    return rows


_RELEASES: set[asyncio.Task] = set()  # the event loop keeps only weak references to tasks


@asynccontextmanager
async def judge_run_lock(session: AsyncSession, benchmark_run_id: str) -> AsyncIterator[None]:
    """One session per run (D12). The lock belongs to a connection of its own, because every stored call commits the
    session and may hand its connection back to the pool. SQLite needs none."""
    bind = session.bind
    if bind is None or bind.dialect.name != "postgresql":
        yield
        return
    key = int.from_bytes(hashlib.sha256(f"benchmark_judge:{benchmark_run_id}".encode()).digest()[:8], "big", signed=True)
    engine = bind.engine if isinstance(bind, AsyncConnection) else bind
    connection = await engine.connect()
    held = True  # until the answer is known: a cancelled request may have taken the lock
    try:
        # Autocommit: no transaction stays open while the judge works.
        connection = await connection.execution_options(isolation_level="AUTOCOMMIT")
        held = bool(await connection.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}))
        if not held:
            raise BenchmarkError("benchmark_run_in_progress", f"{benchmark_run_id} is being judged by another session.", 409)
        yield
    finally:
        # Shielded: a second cancellation must not put a connection that still holds the lock back into the pool.
        release = asyncio.ensure_future(_release_lock(connection, key, held))
        _RELEASES.add(release)
        release.add_done_callback(_RELEASES.discard)
        await asyncio.shield(release)


async def _release_lock(connection: AsyncConnection, key: int, held: bool) -> None:
    try:
        if held:
            await connection.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
    except Exception:  # noqa: BLE001 - a broken connection: closing it for good ends the server session and its locks
        await connection.invalidate()
    finally:
        await connection.close()


async def list_incomplete_judge_runs(session: AsyncSession, tenant_id: str) -> list[dict[str, Any]]:
    """Runs of this tenant with judge results but no ``benchmark_runs`` row (stopped, interrupted or still running), the
    latest first, one entry per profile. ``judged_samples`` counts samples with a usable newest answer for every pass, as the
    refusal of a reached cap does. What the run was to judge is not stored, so the passes are the prompt versions seen for
    that run and profile: until the first contrastive call, a run with that pass counts its plain answers. A call in
    progress or interrupted is in ``spent_usd`` at its worst case."""
    statement = (
        select(JudgeAssessment)
        .options(
            load_only(
                JudgeAssessment.benchmark_run_id, JudgeAssessment.profile, JudgeAssessment.model, JudgeAssessment.sample_id, JudgeAssessment.status,
                JudgeAssessment.prompt_version,
                JudgeAssessment.input_tokens, JudgeAssessment.output_tokens, JudgeAssessment.fallback, JudgeAssessment.created_at,
            )
        )
        .where(
            JudgeAssessment.tenant_id == tenant_id,
            JudgeAssessment.benchmark_run_id != "",
            ~select(BenchmarkRun.id).where(BenchmarkRun.benchmark_run_id == JudgeAssessment.benchmark_run_id).exists(),
        )
        .order_by(JudgeAssessment.id.desc())
    )
    groups: dict[tuple[str, str], list[JudgeAssessment]] = {}
    for row in (await session.scalars(statement)).all():
        groups.setdefault((row.benchmark_run_id, row.profile), []).append(row)
    settings = get_settings()
    prices: dict[tuple[str, str], JudgePrices] = {}
    result = []
    for (run_id, profile), rows in groups.items():
        newest: dict[tuple[str, str], str] = {}
        for row in rows:  # newest first
            newest.setdefault((row.sample_id, row.prompt_version), row.status)
        versions = {version for _, version in newest}
        usable = [all(newest.get((sample_id, version)) in REUSABLE_STATUSES for version in versions) for sample_id in {row.sample_id for row in rows}]
        key = (profile, rows[0].model)
        if key not in prices:
            prices[key] = await load_prices(session, tenant_id=tenant_id, **_pricing_key(get_profile(settings, profile) if profile else None, key[1]))
        result.append(
            {
                "benchmark_run_id": run_id,
                "profile": profile,
                "judged_samples": sum(usable),
                "spent_usd": format_decimal_plain(sum((assessment_cost(row, prices[key]) for row in rows), _ZERO)),
                "last_activity_at": rows[0].created_at.isoformat() if rows[0].created_at else None,
            }
        )
    return result


# ---------------------------------------------------------------------------
# Read-only helpers of ``python -m app.jobs.judge_benchmark`` (D10)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TokenAverage:
    """What one usable answer used on average."""

    answers: int
    input_tokens: int
    output_tokens: int
    latency_ms: float


async def token_averages(session: AsyncSession, *, tenant_id: str, profile: str, judge_version: str) -> dict[str, TokenAverage]:
    """Averages of this tenant's earlier benchmark answers of a judge, by prompt version. Only the newest row of each pass
    counts, and only a usable answer that reported both sides; the same profile with another model is another judge."""
    newest = (
        select(func.max(JudgeAssessment.id))
        .where(
            JudgeAssessment.tenant_id == tenant_id,
            JudgeAssessment.profile == profile,
            JudgeAssessment.judge_version == judge_version,
            JudgeAssessment.benchmark_run_id != "",
        )
        .group_by(JudgeAssessment.benchmark_run_id, JudgeAssessment.sample_id, JudgeAssessment.prompt_version)
    )
    statement = (
        select(
            JudgeAssessment.prompt_version, func.count(), func.avg(JudgeAssessment.input_tokens), func.avg(JudgeAssessment.output_tokens),
            func.avg(JudgeAssessment.latency_ms),
        )
        .where(
            JudgeAssessment.id.in_(newest), JudgeAssessment.status.in_(REUSABLE_STATUSES),
            JudgeAssessment.input_tokens > 0, JudgeAssessment.output_tokens > 0,
        )
        .group_by(JudgeAssessment.prompt_version)
    )
    return {
        version: TokenAverage(int(count), round(float(tokens_in)), round(float(tokens_out)), float(latency))
        for version, count, tokens_in, tokens_out, latency in (await session.execute(statement)).all()
    }


async def _newest_answers(session: AsyncSession, *, tenant_id: str, benchmark_run_id: str) -> dict[tuple[str, str, str], JudgeAssessment]:
    statement = select(JudgeAssessment).where(JudgeAssessment.benchmark_run_id == benchmark_run_id, JudgeAssessment.tenant_id == tenant_id)
    rows = (await session.scalars(statement.order_by(JudgeAssessment.id))).all() if benchmark_run_id else []
    if not rows:
        raise BenchmarkError("benchmark_run_not_found", f"{benchmark_run_id or 'A blank ID'} has no stored judge results.", 404)
    return {(row.profile, row.prompt_version, row.sample_id): row for row in rows}


async def compare_judge_runs(session: AsyncSession, *, tenant_id: str, run_a: str, run_b: str) -> list[dict[str, Any]]:
    """Score differences between two runs per profile and pass, over the samples judged in both on the same input.

    Only ``ok`` answers are compared: the stored score of an invalid answer is the rule-based fallback, not the judge's."""
    first = await _newest_answers(session, tenant_id=tenant_id, benchmark_run_id=run_a)
    second = await _newest_answers(session, tenant_id=tenant_id, benchmark_run_id=run_b)
    passes: dict[tuple[str, str], dict[str, Any]] = {}
    for key in sorted(set(first) & set(second)):
        found = passes.setdefault(key[:2], {"differences": [], "other_input": 0, "without_answer": 0})
        a, b = first[key], second[key]
        if a.input_digest != b.input_digest:
            found["other_input"] += 1
        elif a.status != "ok" or b.status != "ok":
            found["without_answer"] += 1
        else:
            found["differences"].append(abs(a.triage_score - b.triage_score))
    names = {prompt_version(): "judge", prompt_version(contrastive=True): "contrastive"}
    return [
        {
            "profile": profile,
            "pass": names.get(version, "unknown"),
            "prompt_version": version,
            "compared": len(found["differences"]),
            "mean_abs_difference": round(sum(found["differences"]) / len(found["differences"]), 6) if found["differences"] else None,
            "max_abs_difference": round(max(found["differences"]), 6) if found["differences"] else None,
            "ignored_other_input": found["other_input"],
            "ignored_without_answer": found["without_answer"],
        }
        for (profile, version), found in passes.items()
    ]
