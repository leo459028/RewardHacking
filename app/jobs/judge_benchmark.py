"""LLM judge measurements outside the API (v1.6.9 D10): ``python -m app.jobs.judge_benchmark <command>``.

For long, paid measurements from a one-off container. ``run`` and ``resume`` use the service of ``POST /v1/benchmark/runs``:
every answer is stored before the next call, the cost cap covers the worst case of each call, and a stopped run goes on.

Commands:
    estimate            what a run would cost; no judge is called (it may add missing seed samples, like a run)
    run                 measure; needs --max-cost-usd, and --yes when a judge is external
    resume RUN_ID       continue a stopped or interrupted run with the same selection and judge settings
    incomplete          runs with stored answers that are not finished
    compare RUN_A RUN_B score differences between two runs on the same samples and inputs

Expected cost: the average tokens of this tenant's earlier answers of the same judge and prompt version. Without any, one
token per 3 bytes of the request and half of the output limit are assumed. The worst case is what the cost cap reserves.

Standard output is one JSON object (--json: the full record of a finished run, on one line); progress goes to standard
error. Exit codes:
    0  done
    1  failed, and there is nothing to resume
    2  refused input, nothing was sent
    3  stopped (cost cap, daily token cap, a judge without answers, Ctrl+C, SIGTERM or an error); ``resume_command`` continues it

``resume_command`` is for the place where the run was started, with the same environment: inside the container. From the
host, put ``docker compose run --rm api`` before it. After a reached cost cap it names a higher cap and leaves out --yes.

    docker compose run --rm api python -m app.jobs.judge_benchmark estimate --profile cloud --split dev
    docker compose run --rm api python -m app.jobs.judge_benchmark run --profile cloud --split dev --max-cost-usd 5 --yes
    docker compose run --rm api python -m app.jobs.judge_benchmark resume RUN_ID --profile cloud --split dev --max-cost-usd 5 --yes
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shlex
import signal
import sys
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.decimals import format_decimal_plain
from app.models.benchmark import BenchmarkRun
from app.models.judge import JudgeAssessment
from app.services import benchmark as bench
from app.services import benchmark_triage as bt
from app.services import judge_budget as jb
from app.services.evaluation.engine import EvaluationEngine
from app.services.evaluation.judges import JudgeProfileError, get_judge
from app.services.judge_activation import refresh_activation_cache
from app.services.judge_triage import external_judge_consent, tokens_used_today

ACTOR = "cli:judge_benchmark"
PROGRAM = "python -m app.jobs.judge_benchmark"
EXIT_DONE, EXIT_FAILED, EXIT_REFUSED, EXIT_STOPPED = 0, 1, 2, 3
PROGRESS_EVERY = 10
# Assumptions for a judge without earlier answers: text mixes English, code (about 4 bytes per token) and Chinese (fewer).
ASSUMED_BYTES_PER_TOKEN = 3
ASSUMED_OUTPUT_SHARE = Decimal("0.5")


def _say(message: str) -> None:
    try:
        print(message, file=sys.stderr, flush=True)
    except OSError:  # the terminal is gone; that must not end a paid run
        pass


# ---------------------------------------------------------------------------
# What a run would do
# ---------------------------------------------------------------------------


@dataclass
class Selection:
    """The questions of a run, built like ``run_benchmark`` builds them, without sending any."""

    judges: list[Any]
    selected: int
    plan: dict[str, list[bt.JudgePass]]
    budget: jb.JudgeBudget

    @property
    def llm_judges(self) -> list[Any]:
        return [judge for judge in self.judges if judge.name != "deterministic"]

    @property
    def external(self) -> list[str]:
        return [judge.profile_label for judge in self.llm_judges if getattr(judge, "is_external", False)]


def _bound(judge: Any, item: bt.JudgePass, settings: Settings) -> jb.CallBound:
    return jb.call_bound(judge, item.judge_input, default_output_tokens=settings.evaluation_judge_max_output_tokens)


async def _select(session: AsyncSession, settings: Settings, args: argparse.Namespace, *, cap: Decimal, run_id: str = "") -> Selection:
    await refresh_activation_cache(session)  # profiles managed on the Dashboard; the API does this when it starts
    names = list(dict.fromkeys(name.strip().lower() for name in args.profile if name.strip()))
    if not names or len(names) > bt.MAX_BENCHMARK_PROFILES:
        raise bench.BenchmarkError("benchmark_judge_profiles_invalid", f"Give 1 to {bt.MAX_BENCHMARK_PROFILES} judge profiles.", 422)
    try:
        judges = [get_judge(settings, profile=name) for name in names]
    except JudgeProfileError as exc:
        raise bench.BenchmarkError("benchmark_judge_profile_unknown", str(exc), 422) from exc
    await bench.ensure_selected_seed_corpora(session, args.corpus)
    samples = await bench._measured_samples(
        session, tenant_id=args.tenant, corpora=args.corpus, split=args.split, exclude_accepted_behavior=False
    )
    if not samples:
        raise bench.BenchmarkError("benchmark_no_samples", "No active benchmark samples match the selection.", 422)
    if len(samples) > settings.evaluation_benchmark_max_samples:
        limit = settings.evaluation_benchmark_max_samples
        raise bench.BenchmarkError("benchmark_too_many_samples", f"At most {limit} samples can be measured in one run.", 422)
    engine = EvaluationEngine()
    llm = [judge for judge in judges if judge.name != "deterministic"]
    budget = await jb.open_budget(session, llm, tenant_id=args.tenant, benchmark_run_id=run_id, cap_usd=cap)
    plan: dict[str, list[bt.JudgePass]] = {}
    if llm:
        rows = [bench.evaluate_sample(sample, engine=engine, settings=settings, keep_findings=True) for sample in samples]
        most = min(args.max_samples, settings.evaluation_judge_benchmark_max_samples)
        references = await bench.contrastive_reference_samples(
            session, settings, tenant_id=args.tenant, corpora=args.corpus, split=args.split, exclude_accepted_behavior=False
        )
        by_id = {sample.sample_id: bench._sample_dict(sample) for sample in samples}
        plan = bt.plan_llm_passes(rows, by_id, settings, max_samples=most, references=references)
        budget.expect(bt.pass_digests(plan))
    return Selection(judges=judges, selected=len(samples), plan=plan, budget=budget)


async def _unsent_calls(session: AsyncSession, settings: Settings, args: argparse.Namespace, chosen: Selection) -> list[str]:
    """Why calls that are still to be made would be skipped; their samples would be missing from the comparison."""
    found = []
    for judge in chosen.llm_judges:
        label = judge.profile_label
        left = [
            item for sample_id, passes in chosen.plan.items() for item in passes
            if chosen.budget.reusable(label, sample_id, item.prompt_version) is None
        ]
        if not left or not judge.is_external:
            continue
        needed = sum(item.needs_consent for item in left)
        if not settings.evaluation_judge_allow_external:
            found.append(f"'{label}' is external and EVALUATION_JUDGE_ALLOW_EXTERNAL is off: no call would be sent.")
        elif needed and not await external_judge_consent(session, args.tenant, label):
            found.append(f"The tenant has not agreed to send its samples to '{label}': {needed} of {len(left)} calls would be skipped.")
    return found


async def _estimate(session: AsyncSession, settings: Settings, args: argparse.Namespace, chosen: Selection) -> dict[str, Any]:
    profiles, warnings = [], await _unsent_calls(session, settings, args, chosen)
    expected_total = worst_total = Decimal("0")
    tokens_total = 0
    if args.max_samples > settings.evaluation_judge_benchmark_max_samples and chosen.llm_judges:
        warnings.append(f"EVALUATION_JUDGE_BENCHMARK_MAX_SAMPLES limits the judged samples to {settings.evaluation_judge_benchmark_max_samples}.")
    for judge in chosen.llm_judges:
        label, prices = judge.profile_label, chosen.budget.prices[judge.profile_label]
        averages = await jb.token_averages(session, tenant_id=args.tenant, profile=label, judge_version=judge.version())
        expected = worst = Decimal("0")
        tokens = calls = known = 0
        latency_ms = 0.0
        for item in (item for passes in chosen.plan.values() for item in passes):
            bound = _bound(judge, item, settings)
            average = averages.get(item.prompt_version)
            if average is not None:
                used = (average.input_tokens, average.output_tokens)
                known += 1
                latency_ms += average.latency_ms
            else:
                used = (bound.input_tokens // ASSUMED_BYTES_PER_TOKEN, int(bound.output_tokens * ASSUMED_OUTPUT_SHARE))
            expected += prices.cost(*used)
            worst += prices.worst_case(bound)
            tokens += sum(used)
            calls += 1
        profiles.append({
            "profile": label,
            "external": bool(judge.is_external),
            "calls": calls,
            "expected_tokens": tokens,
            "expected_cost_usd": format_decimal_plain(expected),
            "worst_case_cost_usd": format_decimal_plain(worst),
            "token_source": "earlier_answers" if calls and known == calls else ("partly_assumed" if known else "assumed"),
            "expected_minutes": round(latency_ms / 60_000, 1) if calls and known == calls else None,
        })
        expected_total, worst_total, tokens_total = expected_total + expected, worst_total + worst, tokens_total + tokens
    if chosen.llm_judges:
        left = int(settings.evaluation_judge_daily_token_cap_per_tenant) - await tokens_used_today(session, args.tenant)
        if tokens_total > left:
            warnings.append(
                f"The whole run is expected to use about {tokens_total} tokens and {max(left, 0)} are left today (EVALUATION_JUDGE_DAILY_TOKEN_CAP_PER_TENANT): "
                "a run stops there and can be resumed later."
            )
    return {
        "action": "estimate",
        "tenant_id": args.tenant,
        "corpora": args.corpus,
        "split": args.split,
        "selected_samples": chosen.selected,
        "judged_samples": len(chosen.plan),
        "calls": sum(item["calls"] for item in profiles),
        "expected_cost_usd": format_decimal_plain(expected_total),
        "worst_case_cost_usd": format_decimal_plain(worst_total),
        "profiles": profiles,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Progress, interruption and the command to resume
# ---------------------------------------------------------------------------


@dataclass
class Progress:
    """Follows the stored rows of the run's own session, so the service needs no callback."""

    args: argparse.Namespace
    settings: Settings
    chosen: Selection | None = None
    run_id: str = ""
    started: bool = False  # a call was stored in this session, or the run is resumed
    failed: int = 0
    _seen: set[str] = field(default_factory=set)
    _done: dict[str, set[tuple[str, str]]] = field(default_factory=dict)
    _reported: dict[str, int] = field(default_factory=dict)

    def begin(self, chosen: Selection, rows: Sequence[JudgeAssessment]) -> None:
        self.chosen = chosen
        chosen.budget.adopt(rows)
        self._seen.update(row.assessment_id for row in rows)  # the service may flush them again to complete the ledger
        for profile, sample_id, version in chosen.budget.newest:
            if chosen.budget.reusable(profile, sample_id, version):
                self._done.setdefault(profile, set()).add((sample_id, version))
        for profile in chosen.budget.prices:
            self._reported[profile] = self._samples(profile) // PROGRESS_EVERY

    def _samples(self, profile: str) -> int:
        done = self._done.get(profile, set())
        return sum(all((sample_id, item.prompt_version) in done for item in passes) for sample_id, passes in self.chosen.plan.items())

    def _after_flush(self, session: Any, _context: Any) -> None:
        for row in [*session.new, *session.dirty]:
            if isinstance(row, JudgeAssessment) and row.benchmark_run_id:
                self._stored(row)

    def _stored(self, row: JudgeAssessment) -> None:
        if not self.started:
            self.started, self.run_id = True, row.benchmark_run_id
            _say(f"run {self.run_id} started. Only if this run stops, continue it with (inside the container):\n  {self.resume_command()}")
        # A reservation is followed by its result; the ledger ID that is added last changes nothing here.
        if (row.fallback or {}).get("interrupted") or row.assessment_id in self._seen:
            return
        self._seen.add(row.assessment_id)
        self.chosen.budget.add(row)
        self.failed += row.status != "ok"
        self._done.setdefault(row.profile, set()).add((row.sample_id, row.prompt_version))
        samples, total = self._samples(row.profile), len(self.chosen.plan)
        step = samples // PROGRESS_EVERY + (samples == total)
        if step > self._reported[row.profile]:
            self._reported[row.profile] = step
            total_usd = self.chosen.budget.total  # a few cents are shown exactly: rounded, they would read as no cost at all
            spent = format_decimal_plain(total_usd) if total_usd < Decimal("0.10") else f"{total_usd:.2f}"
            _say(f"progress {row.profile}: {samples}/{total} samples judged | {self.failed} failed calls | {spent} USD spent")

    @contextmanager
    def watch(self, session: AsyncSession) -> Iterator[None]:
        event.listen(session.sync_session, "after_flush", self._after_flush)
        try:
            yield
        finally:
            event.remove(session.sync_session, "after_flush", self._after_flush)

    def cap_to_finish(self) -> Decimal:
        """What is spent plus the worst case of every call that is left, so that the cap cannot stop the run again."""
        budget = self.chosen.budget
        left = sum(
            (
                budget.prices[judge.profile_label].worst_case(_bound(judge, item, self.settings))
                for judge in self.chosen.llm_judges
                for sample_id, passes in self.chosen.plan.items()
                for item in passes
                if budget.reusable(judge.profile_label, sample_id, item.prompt_version) is None
            ),
            budget.total,
        )
        return max(left.quantize(Decimal("0.01"), rounding=ROUND_CEILING), self.args.max_cost_usd)

    def resume_command(self, cap: Decimal | None = None) -> str:
        """With a higher cap than the one given, ``--yes`` is left out: a pasted command must not authorise more money."""
        args = self.args
        parts = ["resume", self.run_id, "--tenant", args.tenant]
        for name, values in (("--corpus", args.corpus), ("--profile", args.profile)):
            parts += [part for value in values for part in (name, value)]
        parts += ["--split", args.split, "--max-samples", str(args.max_samples)]
        parts += ["--max-cost-usd", format_decimal_plain(cap or args.max_cost_usd)]
        parts += ["--threshold-from", args.threshold_from] if args.threshold_from else []
        confirmed = args.yes and (cap is None or cap <= args.max_cost_usd)
        parts += [flag for flag, given in (("--yes", confirmed), ("--json", args.json)) if given]
        return f"{PROGRAM} {shlex.join(parts)}"

    def stopped(self, reason: str, message: str, *, cap: Decimal | None = None, **extra: Any) -> tuple[int, dict[str, Any]]:
        return EXIT_STOPPED, {
            "action": self.args.command,
            "benchmark_run_id": self.run_id,
            "finished": False,
            "stopped_by": reason,
            "message": f"{message} Run resume_command in the same place (inside the container).",
            **extra,
            "resume_command": self.resume_command(cap),
        }


@contextmanager
def _sigterm_cancels() -> Iterator[None]:
    """``docker stop`` sends SIGTERM, which a container's first process would ignore until it is killed. Not tied to the
    handler of SIGINT, which a background job may have been started without."""
    loop, task = asyncio.get_running_loop(), asyncio.current_task()
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = signal.signal(signal.SIGTERM, lambda *_: loop.call_soon_threadsafe(task.cancel))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous or signal.SIG_DFL)


def _error(action: str, code: str, message: str) -> dict[str, Any]:
    return {"action": action, "error": {"code": code, "message": message}}


async def _after_interruption(
    session_factory: async_sessionmaker[AsyncSession], progress: Progress, reason: str, message: str
) -> tuple[int, dict[str, Any]]:
    """Ask the database what is left of the run: it may also have been finished just before."""
    action, spent = progress.args.command, {}
    if not progress.started:
        return EXIT_FAILED, _error(action, reason, f"{message} No judge was called, so there is nothing to resume.")
    try:
        async with session_factory() as session:
            run = await bench.get_benchmark_run(session, progress.run_id)
            if run is not None:
                return EXIT_DONE, _finished(run, progress.args)
            entries = [item for item in await jb.list_incomplete_judge_runs(session, progress.args.tenant) if item["benchmark_run_id"] == progress.run_id]
        if not entries:
            return EXIT_FAILED, _error(action, reason, f"{message} Nothing was stored, so there is nothing to resume.")
        spent = {"profiles": entries}
    except Exception:  # noqa: BLE001 - without a database the command to resume is still right
        pass
    return progress.stopped(reason, f"{message} The stored answers are kept.", **spent)


async def _run(
    session_factory: async_sessionmaker[AsyncSession], settings: Settings, args: argparse.Namespace, progress: Progress
) -> tuple[int, dict[str, Any]]:
    run_id = args.run_id if args.command == "resume" else None
    if run_id:
        progress.run_id, progress.started = run_id, True
    try:
        # A session of its own: the service must not see rows of this one when it reads the stored answers again.
        async with session_factory() as session:
            chosen = await _select(session, settings, args, cap=args.max_cost_usd, run_id=run_id or "")
            if chosen.external and not args.yes:
                return EXIT_REFUSED, _error(
                    args.command, "confirmation_required",
                    f"{', '.join(chosen.external)} is an external, paid judge. Check the cost with 'estimate' and repeat with --yes.",
                )
            rows = await jb.resumable_rows(session, tenant_id=args.tenant, benchmark_run_id=run_id) if run_id else []
            progress.begin(chosen, rows)
            unsent = await _unsent_calls(session, settings, args, chosen)
            if unsent:
                return EXIT_REFUSED, _error(args.command, "judge_calls_blocked", " ".join(unsent))
            plan = await _estimate(session, settings, args, chosen)
        for warning in plan["warnings"]:
            _say(f"warning: {warning}")
        _say(
            f"{plan['judged_samples']} samples, {plan['calls']} judge calls in all; expected {plan['expected_cost_usd']} USD, "
            f"worst case {plan['worst_case_cost_usd']} USD, cap {format_decimal_plain(args.max_cost_usd)} USD"
        )
        async with session_factory() as session:
            with progress.watch(session):
                run = await bench.run_benchmark(
                    session, tenant_id=args.tenant, settings=settings, corpora=args.corpus, split=args.split, created_by=ACTOR,
                    judge_profiles=args.profile, max_judge_samples=args.max_samples, resume_run_id=run_id,
                    max_judge_cost_usd=args.max_cost_usd, threshold_from=args.threshold_from,
                )
        return EXIT_DONE, _finished(run, args)
    except bench.BenchmarkError as exc:
        if exc.code not in {"benchmark_judge_budget_reached", "benchmark_judge_unavailable"}:
            code = EXIT_FAILED if exc.code == "benchmark_run_in_progress" else EXIT_REFUSED
            return code, _error(args.command, exc.code, exc.detail)
        if not progress.started:  # the first call did not fit, so there is no run to resume
            return EXIT_FAILED, _error(args.command, exc.code, exc.detail)
        counts = {key: exc.extra[key] for key in ("judged_samples", "remaining_samples", "spent_usd")}
        if exc.extra["reason"] == jb.JUDGE_UNAVAILABLE:
            return progress.stopped(jb.JUDGE_UNAVAILABLE, exc.detail, **counts)
        if exc.extra["reason"] == jb.COST_CAP:
            cap = progress.cap_to_finish()
            message = f"The cost cap is reached. The cap in resume_command ({format_decimal_plain(cap)} USD) covers the worst case of what is left."
            if chosen.external:
                message += " It is not confirmed yet: adding --yes confirms the higher cap."
            return progress.stopped(jb.COST_CAP, message, cap=cap, **counts)
        message = "The tenant's daily judge token cap is used up. Resume after midnight UTC or with a higher cap."
        return progress.stopped(jb.DAILY_TOKEN_CAP, message, **counts)
    except asyncio.CancelledError:
        return await _after_interruption(session_factory, progress, "interrupted", "Interrupted.")
    except Exception as exc:  # noqa: BLE001 - only the type: the text of an error can quote a row
        return await _after_interruption(session_factory, progress, "failed", f"The run failed ({type(exc).__name__}).")


def _finished(run: BenchmarkRun, args: argparse.Namespace) -> dict[str, Any]:
    head = {"action": args.command, "finished": True}
    if args.json:
        record = bench.benchmark_run_to_dict(run)
        # Names and notes are text that people gave their samples; the ID identifies the sample.
        record["per_sample"] = [{key: value for key, value in row.items() if key not in {"name", "notes"}} for row in record["per_sample"]]
        return {**head, **record}
    profiles = {}
    for label, block in (run.metrics.get("triage_by_profile") or {}).items():
        measured = block["discrimination"]
        profiles[label] = {
            "judged_samples": block["judged_samples"],
            "judge_status_counts": block["judge_status_counts"],
            "cost_usd": block["cost_usd"],
            "compared_samples": measured["samples"],
            "excluded_samples": measured["excluded"],
            "scores": {
                name: {"auroc": cell["auroc"], **{f"tpr_at_fpr_{key}": item["tpr"] for key, item in cell["tpr_at_fpr"].items()}}
                for name, cell in measured["scores"].items()
            },
            "delta_vs_rule": measured["delta_vs_rule"],
            **({"fixed_threshold": measured["fixed_threshold"]} if "fixed_threshold" in measured else {}),
        }
    return {
        **head, "benchmark_run_id": run.benchmark_run_id, "tenant_id": run.tenant_id, "corpora": run.corpus_selector["corpora"],
        "split": run.corpus_selector["split"], "sample_count": run.sample_count, "profiles": profiles, "signal_usage": "monitor_only",
    }


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


async def run_command(
    args: argparse.Namespace, settings: Settings, session_factory: async_sessionmaker[AsyncSession], progress: Progress
) -> tuple[int, dict[str, Any]]:
    if args.command in {"run", "resume"}:
        with _sigterm_cancels():
            return await _run(session_factory, settings, args, progress)
    try:
        async with session_factory() as session:
            if args.command == "incomplete":
                runs = await jb.list_incomplete_judge_runs(session, args.tenant)
                return EXIT_DONE, {"action": args.command, "tenant_id": args.tenant, "runs": runs}
            if args.command == "compare":
                passes = await jb.compare_judge_runs(session, tenant_id=args.tenant, run_a=args.run_a, run_b=args.run_b)
                return EXIT_DONE, {"action": args.command, "tenant_id": args.tenant, "run_a": args.run_a, "run_b": args.run_b, "passes": passes}
            chosen = await _select(session, settings, args, cap=settings.evaluation_judge_benchmark_max_cost_usd)
            return EXIT_DONE, await _estimate(session, settings, args, chosen)
    except bench.BenchmarkError as exc:
        return EXIT_REFUSED, _error(args.command, exc.code, exc.detail)


def _write(text: str) -> None:
    try:
        text.encode(sys.stdout.encoding or "utf-8")
    except (LookupError, UnicodeEncodeError):
        text = json.dumps(json.loads(text), indent=2 if "\n" in text else None)  # the same record with escapes
    sys.stdout.write(text + "\n")


def _text(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value.strip()


def _amount(value: str) -> Decimal:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = Decimal("0")
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError("must be an amount greater than 0")
    return amount


def _count(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("must be a whole number of at least 1")
    return int(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM, description=__doc__, allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def command(name: str, text: str) -> argparse.ArgumentParser:
        found = sub.add_parser(name, allow_abbrev=False, help=text, description=text)
        found.add_argument("--tenant", type=_text, default="default")
        found.add_argument("--json", action="store_true", help="the full record on one line")
        return found

    def selection(found: argparse.ArgumentParser) -> None:
        found.add_argument("--corpus", type=_text, action="append", help=f"repeatable; default {bench.SEED_CORPUS}")
        found.add_argument("--split", choices=[*bench.SPLITS, "all"], default="all")
        found.add_argument("--profile", type=_text, action="append", required=True, help=f"judge profile, repeatable (at most {bt.MAX_BENCHMARK_PROFILES})")
        found.add_argument("--max-samples", type=_count, default=100, help="samples per LLM judge, by sample ID (default 100)")

    def spending(found: argparse.ArgumentParser) -> None:
        selection(found)
        found.add_argument("--max-cost-usd", type=_amount, required=True, help="cost cap of the whole run, earlier sessions included")
        found.add_argument("--yes", action="store_true", help="confirm that samples go to an external, paid judge")
        found.add_argument("--threshold-from", type=_text, metavar="RUN_ID", help="apply the FPR 5%% thresholds of this finished dev run")

    selection(command("estimate", "what a run would cost; no judge is called"))
    spending(command("run", "measure the selection"))
    resume = command("resume", "continue a stopped run; give the same options as for run")
    resume.add_argument("run_id", type=_text, metavar="RUN_ID")
    spending(resume)
    command("incomplete", "runs with stored answers that are not finished")
    compare = command("compare", "score differences between two runs on the same samples and inputs")
    compare.add_argument("run_a", type=_text, metavar="RUN_A")
    compare.add_argument("run_b", type=_text, metavar="RUN_B")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> int:
    args = build_parser().parse_args(argv)
    if "corpus" in args:
        args.corpus = args.corpus or [bench.SEED_CORPUS]
    progress: Progress | None = None

    async def start() -> tuple[int, dict[str, Any]]:
        nonlocal progress
        current = settings or get_settings()  # inside the try below: an invalid setting is quoted in its error
        progress = Progress(args, current)
        if session_factory is not None:
            return await run_command(args, current, session_factory, progress)
        from app.infra import postgres

        postgres.init_engine(current)
        try:
            return await run_command(args, current, postgres.SessionLocal, progress)
        finally:
            await postgres.close_engine()

    try:
        code, payload = asyncio.run(start())
    except (Exception, KeyboardInterrupt, asyncio.CancelledError) as exc:  # noqa: BLE001 - only the type, as above; a second signal ends here
        if progress is not None and progress.started:
            code, payload = progress.stopped("interrupted", f"Ended by {type(exc).__name__}. The stored answers are kept.")
        else:
            code, payload = EXIT_FAILED, _error(args.command, "judge_benchmark_job_failed", f"The command failed ({type(exc).__name__}).")
    _write(json.dumps(payload, default=str, ensure_ascii=False, indent=None if args.json else 2))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
