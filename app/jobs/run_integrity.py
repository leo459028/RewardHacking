"""Run integrity job (v1.6.7 D8, D9): ``python -m app.jobs.run_integrity list | restore``.

- ``list``: the runs whose status contradicts their post-execution review, and those with conflicting reviews.
- ``restore``: a preview. It writes nothing and prints each run, its status, the status its reviews ask for, those
  reviews, what would happen to it, and the SHA-256 of the whole preview.
- ``restore --apply --preview SHA256``: restores the runs of that preview. Without the digest, or when the candidates
  differ from the preview in any way, the whole batch is refused with ``preview_outdated`` and nothing is written.
  A run that changed after that check is skipped with its reason. Conflicts are never restored: decide the review.
  A run whose commit has no known result is listed under ``unknown``: read a new preview. After Ctrl-C the runs handled
  so far are still printed, with ``interrupted``.

Output is one JSON object without any run content. Exit codes: 0 done (``list``: the list was read; ``restore``: every
run can be or was restored), 1 at least one run is skipped, unknown or in conflict, or
the job was interrupted, 2 refused or the job could not run.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.services import run_integrity


def _applied(result: dict[str, Any], *, interrupted: bool = False) -> tuple[int, dict[str, Any]]:
    body: dict[str, Any] = {"action": "restore", "applied": True, **result}
    if interrupted:
        body["interrupted"] = True
    if interrupted or result["unknown"]:
        body["message"] = "Not every result is known or every run handled. Read a new preview to see what is left."
    return (1 if interrupted or result["skipped"] or result["unknown"] else 0), body


async def run_job(
    args: argparse.Namespace, session_factory: async_sessionmaker[AsyncSession], report: run_integrity.RestoreReport
) -> tuple[int, dict[str, Any]]:
    if args.command == "restore" and args.apply:
        try:
            result = await run_integrity.restore(session_factory, args.preview or "", report)
        except run_integrity.PreviewOutdatedError as exc:
            return 2, {"action": "restore", "applied": False, "error": {"code": exc.code, "message": str(exc)}}
        return _applied(result)
    async with session_factory() as session:
        entries = await run_integrity.candidates(session)
    conflicts = sum(entry["kind"] == run_integrity.CONFLICT for entry in entries)
    counts = {"inconsistent_count": len(entries) - conflicts, "conflict_count": conflicts}
    if args.command == "list":
        return 0, {"action": "list", **counts, "runs": entries}
    body = {"action": "restore", "applied": False, **counts, "runs": entries, "preview": run_integrity.preview_digest(entries)}
    return (1 if any(entry["reason"] for entry in entries) else 0), body


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.jobs.run_integrity", description=__doc__.splitlines()[0], allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show the affected runs (read-only)", allow_abbrev=False)
    restore = commands.add_parser("restore", help="preview the restoration, or apply a preview", allow_abbrev=False)
    restore.add_argument("--apply", action="store_true", help="write; needs --preview")
    restore.add_argument("--preview", metavar="SHA256", default=None, help="the digest that the preview printed")
    args = parser.parse_args(argv)
    if args.command == "restore" and args.preview is not None and not args.apply:
        parser.error("--preview is only used together with --apply")

    report = run_integrity.RestoreReport()
    answer: tuple[int, dict[str, Any]] | None = None

    async def _run() -> None:
        nonlocal answer
        if session_factory is not None:
            answer = await run_job(args, session_factory, report)
            return
        from app.infra import postgres

        postgres.init_engine(settings or get_settings())
        try:
            answer = await run_job(args, postgres.SessionLocal, report)
        finally:
            await postgres.close_engine()

    try:
        asyncio.run(_run())
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - an error is exit 2, never a traceback with data
        interrupted = report.interrupted or isinstance(exc, KeyboardInterrupt)
        if answer is None and report.handled:
            answer = _applied(report.as_dict(), interrupted=interrupted)
        elif answer is None and interrupted:
            raise
        elif answer is None:
            answer = 2, {"action": args.command, "error": {"code": "run_integrity_job_failed", "message": type(exc).__name__}}
    code, payload = answer
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
