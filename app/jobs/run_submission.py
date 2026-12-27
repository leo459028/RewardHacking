"""Budget decisions that older runs are missing (v1.6.7 D40): ``python -m app.jobs.run_submission <command>``.

A run of v1.6.6 whose submission was interrupted has no budget decision, and is not executed. Finished and denied runs
are never listed as work to do: they cannot be executed any more, so they need no decision.

Commands:
    list [--tenant <id>]
        Read-only. The open runs without a verified decision: ``undecided`` (no ledger rows; the next resume, requeue or
        approval makes the decision first) and ``unverified`` (ledger rows, but nothing shows a decision; use confirm).
        Runs that their review holds are only counted (``held_by_review``): the review comes first.
    confirm --run <id> --reviewer <name> --reason <text> [--apply]
        For one ``unverified`` run. Without ``--apply`` it only shows the ledger rows of the run and the estimates the
        platform would have recorded; compare them. With ``--apply`` the platform decides the budget on the rows that
        exist (allowed, approval needed or denied), adds no usage or cost row, and records the decision and the
        ``run.submission_confirmed`` event. Nothing is executed: resume, requeue or approve the run afterwards.

Output is one JSON object. Exit codes:
    0  done, or nothing to do (the decision exists already)
    1  not applicable: the run is undecided, finished, denied, being executed or held by its review
    2  refused input, nothing was changed; the JSON carries the error code
    3  the command failed, for example without a database; with ``--apply`` the result may be unknown: repeat the command
       without ``--apply`` to see it

    docker compose exec -T api python -m app.jobs.run_submission list
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.models.agent_run import AgentRun
from app.models.finops import CostEvent, UsageEvent
from app.services.finops.core import format_decimal_plain
from app.services.finops.recording import _submit_estimates
from app.services.run_state import RedisRunStateStore, RunStateStore
from app.services.run_submission import OPEN_STATUSES, confirm_submission, confirmation_problem
from app.services.run_transitions import current_plan, review_holds, submission_states

EXIT_NOT_APPLICABLE = 1
EXIT_REFUSED = 2
EXIT_FAILED = 3
MAX_REVIEWER_LENGTH = 128
MAX_REASON_LENGTH = 2000
LIST_CHUNK = 500


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"action": "confirm", **extra, "error": {"code": code, "message": message}}


async def _list(session: AsyncSession, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    columns = select(AgentRun.id, AgentRun.run_id, AgentRun.tenant_id, AgentRun.status, AgentRun.created_at, AgentRun.policy_flags)
    stmt = columns.where(AgentRun.status.in_(OPEN_STATUSES)).order_by(AgentRun.id).limit(LIST_CHUNK)
    if args.tenant is not None:
        stmt = stmt.where(AgentRun.tenant_id == args.tenant)
    found, held, last_id = [], 0, 0
    while runs := (await session.execute(stmt.where(AgentRun.id > last_id))).all():
        last_id = runs[-1].id
        states = await submission_states(session, runs)
        runs = [run for run in runs if states[run.run_id] != "decided"]
        holds = await review_holds(session, [run.run_id for run in runs]) if runs else {}
        for run in runs:
            if holds[run.run_id] is not None:
                held += 1
                continue
            found.append({
                "run_id": run.run_id, "tenant_id": run.tenant_id, "status": run.status, "submission_state": states[run.run_id],
                "created_at": run.created_at.isoformat(),
            })
    counts = Counter(item["submission_state"] for item in found)
    return 0, {
        "action": "list", "undecided": counts["undecided"], "unverified": counts["unverified"], "held_by_review": held, "runs": found,
    }


async def _ledger(session: AsyncSession, run: AgentRun) -> dict[str, Any]:
    async def rows(model: Any) -> list[Any]:
        stmt = select(model).where(model.run_id == run.run_id, model.tenant_id == run.tenant_id).order_by(model.id)
        return list((await session.scalars(stmt)).all())

    return {
        "usage_events": [
            {
                "usage_id": row.usage_id, "step_id": row.step_id, "phase": row.phase, "resource_type": row.resource_type,
                "usage_unit": row.usage_unit, "quantity": format_decimal_plain(row.quantity), "created_at": row.created_at.isoformat(),
            }
            for row in await rows(UsageEvent)
        ],
        "cost_events": [
            {
                "cost_id": row.cost_id, "usage_event_id": row.usage_event_id, "step_id": row.step_id, "cost_type": row.cost_type,
                "base_currency_cost": format_decimal_plain(row.base_currency_cost), "base_currency": row.base_currency,
            }
            for row in await rows(CostEvent)
        ],
        "expected_estimates": [
            {
                "step_id": item.step_id, "resource_type": item.resource_type, "usage_unit": item.usage_unit,
                "quantity": format_decimal_plain(item.quantity),
            }
            for item in _submit_estimates(run, await current_plan(session, run.run_id))
        ],
    }


async def _confirm(session: AsyncSession, state_store: RunStateStore, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    reviewer, reason = args.reviewer.strip(), args.reason.strip()
    if not reviewer or len(reviewer) > MAX_REVIEWER_LENGTH:
        return EXIT_REFUSED, _error("invalid_reviewer", f"--reviewer must be 1-{MAX_REVIEWER_LENGTH} characters.")
    if not reason or len(reason) > MAX_REASON_LENGTH:
        return EXIT_REFUSED, _error("invalid_reason", f"--reason must be 1-{MAX_REASON_LENGTH} characters.")
    current = select(AgentRun).where(AgentRun.run_id == args.run).execution_options(populate_existing=True)
    if await session.scalar(current) is None:
        return EXIT_REFUSED, _error("run_not_found", "There is no such run.", run_id=args.run)
    if args.apply:
        status = await confirm_submission(session, state_store, args.run, reviewer=reviewer, reason=reason)
        if status is not None:
            return 0, {"action": "confirm", "run_id": args.run, "applied": True, "status": status}
    run = await session.scalar(current)
    if run is None:
        return EXIT_REFUSED, _error("run_not_found", "There is no such run.", run_id=args.run)
    base = {"run_id": run.run_id, "tenant_id": run.tenant_id, "status": run.status}
    problem = await confirmation_problem(session, run)
    if problem == "decided":
        return 0, {
            "action": "confirm", **base, "applied": False, "notice": "Nothing to do: the budget decision of this run is recorded.",
        }
    if problem:
        return EXIT_NOT_APPLICABLE, _error(problem, "This run cannot be confirmed; see --help.", **base)
    return 0, {
        "action": "confirm", **base, "applied": False, **await _ledger(session, run),
        "notice": "Preview: nothing was changed. Repeat the command with --apply to decide the budget on these rows.",
    }


async def run_command(
    args: argparse.Namespace, session_factory: async_sessionmaker[AsyncSession], state_store: RunStateStore
) -> tuple[int, dict[str, Any]]:
    async with session_factory() as session:
        return await (_list(session, args) if args.command == "list" else _confirm(session, state_store, args))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.jobs.run_submission", description=__doc__, allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    listing_help = "read-only: open runs without a verified budget decision; finished and denied runs need none and are left out"
    listing = sub.add_parser("list", allow_abbrev=False, help=listing_help, description=listing_help)
    listing.add_argument("--tenant", default=None)
    confirm_help = "decide the budget of an unverified run on its ledger rows (a preview without --apply)"
    confirm = sub.add_parser("confirm", allow_abbrev=False, help=confirm_help, description=confirm_help)
    confirm.add_argument("--run", required=True, help="the run ID")
    confirm.add_argument("--reviewer", required=True, help="who checked the ledger rows")
    confirm.add_argument("--reason", required=True)
    confirm.add_argument("--apply", action="store_true", help="decide and record; without it nothing is changed")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    state_store: RunStateStore | None = None,
) -> int:
    args = build_parser().parse_args(argv)

    async def _run() -> tuple[int, dict[str, Any]]:
        if session_factory is not None and state_store is not None:
            return await run_command(args, session_factory, state_store)
        from app.infra import postgres
        from app.infra.redis import get_redis

        current = settings or get_settings()  # inside the try below: an invalid setting is quoted in its error
        postgres.init_engine(current)
        redis = get_redis(current)
        try:
            return await run_command(args, postgres.SessionLocal, RedisRunStateStore(redis))
        finally:
            await redis.aclose()
            await postgres.close_engine()

    try:
        code, payload = asyncio.run(_run())
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - only the type: the text of an error can quote a row
        message = f"The command failed ({type(exc).__name__}). Repeat it without --apply to see the current state."
        code, payload = EXIT_FAILED, {"action": args.command, "error": {"code": "run_submission_job_failed", "message": message}}
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
