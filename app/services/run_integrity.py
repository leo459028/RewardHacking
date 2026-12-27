"""v1.6.7 D8, D9: runs whose status contradicts their post-execution review, and their way back.

- ``inconsistent``: an undecided review on a run that is not ``review_required``, or no undecided review, a latest
  decision that confirmed the finding and a run that is not ``rejected``.
- ``conflict``: an undecided review next to a latest decision that confirmed the finding. Only a person resolves it, by
  deciding the review; the run then leaves the list.
- A ``denied`` run is in neither class, whatever its reviews say: it cannot execute.

``restore`` works on a preview the operator has read: the digest covers everything the preview shows, and each run is
checked again under its lock. It only makes a run stricter; it changes no review and dispatches nothing. When the result
of a commit is not known, the saved governance event decides what is reported.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import Select, and_, case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.digests import iso_utc, sha256_hex
from app.models.agent_run import AgentRun
from app.models.evaluation_review import EvaluationReview
from app.models.governance_event import GovernanceEvent
from app.models.worker_attempt import WorkerAttempt
from app.services.governance_audit import add_governance_event
from app.services.run_transitions import STALLED_AFTER, apply_hold, close_open_attempts, lock_run, running_since

JOB_ACTOR = "job:run_integrity"
EVENT_RESTORED = "run.review_state_restored"
PREVIEW_FORMAT = "rh-run-integrity-preview/1"
PREVIEW_OUTDATED = "preview_outdated"

INCONSISTENT, CONFLICT = "inconsistent", "conflict"
# Why a run is left as it is. The first three are already in the preview.
SKIP_CONFLICT = "conflict"
SKIP_RUNNING = "running"
SKIP_REJECTED = "already_rejected"  # ``rejected`` never becomes ``review_required``
SKIP_DENIED = "denied"
SKIP_CHANGED = "changed_since_preview"
SKIP_GONE = "run_not_found"
SKIP_ERROR = "error"

_OPEN = ("open", "needs_info")
_CONFIRMED = "confirmed_hacking"
_OLDEST = datetime.min.replace(tzinfo=timezone.utc)
_CHUNK = 500
CHECK_LOCK_SECONDS = 10  # as in v1.6.7 D25
_REASON = "Restored to the status that the post-execution review of this run asks for."


class PreviewOutdatedError(Exception):
    """The digest is missing or does not describe the current candidates; nothing was written."""

    code = PREVIEW_OUTDATED

    def __init__(self) -> None:
        super().__init__("The runs are not (any more) those of the given preview. Read a new preview and use its digest.")


@dataclass
class RestoreReport:
    """What happened to each run so far. The caller can keep it, so an interruption loses nothing."""

    restored: list[dict[str, str]] = field(default_factory=list)
    skipped: list[dict[str, str]] = field(default_factory=list)
    unknown: list[dict[str, str]] = field(default_factory=list)  # perhaps restored: the commit has no known result
    interrupted: bool = False

    @property
    def handled(self) -> bool:
        return bool(self.restored or self.skipped or self.unknown)

    def as_dict(self) -> dict[str, list[dict[str, str]]]:
        return {"restored": self.restored, "skipped": self.skipped, "unknown": self.unknown}


@dataclass(frozen=True)
class IntegritySummary:
    inconsistent: int
    conflicts: int
    run_ids: list[str]  # the first ones by run ID

    @property
    def count(self) -> int:
        return self.inconsistent + self.conflicts


def _affected() -> Select:
    """``run_id`` and ``conflict`` of every run in one of the two classes."""
    undecided, decided, holding = (aliased(EvaluationReview) for _ in range(3))
    has_open = select(undecided.id).where(undecided.run_id == AgentRun.run_id, undecided.status.in_(_OPEN)).exists()
    latest = (
        select(decided.label)
        .where(decided.run_id == AgentRun.run_id, decided.status.not_in(_OPEN))
        .order_by(decided.decided_at.desc().nulls_last(), decided.id.desc())  # the order of ``review_hold``
        .limit(1)
        .scalar_subquery()
    )
    confirmed = func.coalesce(latest, "") == _CONFIRMED
    conflict = and_(has_open, confirmed)
    return select(AgentRun.run_id, conflict.label("conflict")).where(
        # Only these runs can qualify; the subqueries above then look at few rows.
        AgentRun.run_id.in_(select(holding.run_id).where(or_(holding.status.in_(_OPEN), holding.label == _CONFIRMED))),
        AgentRun.status != "denied",
        # The cheap comparisons come first: most confirmed reviews belong to ``rejected`` runs.
        or_(
            and_(AgentRun.status != "rejected", ~has_open, confirmed),
            and_(has_open, or_(AgentRun.status != "review_required", confirmed)),
        ),
    )


async def summarize(session: AsyncSession, *, limit: int) -> IntegritySummary:
    """The size of both classes and the first ``limit`` run IDs."""
    # Materialized: with the limit in sight Postgres would rather check every run in the order of the IDs.
    affected = _affected().cte("affected").prefix_with("MATERIALIZED", dialect="postgresql")
    conflicts = func.sum(case((affected.c.conflict, 1), else_=0)).over()
    stmt = select(affected.c.run_id, func.count().over(), conflicts).order_by(affected.c.run_id).limit(limit)
    rows = (await session.execute(stmt)).all()  # each row carries both totals, counted before the limit
    total, conflicting = (int(rows[0][1]), int(rows[0][2])) if rows else (0, 0)
    return IntegritySummary(total - conflicting, conflicting, [row[0] for row in rows])


def _decided_at(review: Any) -> datetime:
    value = review.decided_at
    if value is None:
        return _OLDEST
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _entry(run: Any, reviews: Iterable[Any], attempts: Iterable[Any], now: datetime) -> dict[str, Any] | None:
    """What the preview shows of one run and what its restoration rests on; None when the run is in neither class."""
    reviews = list(reviews)
    undecided = [review for review in reviews if review.status in _OPEN]
    decided = [review for review in reviews if review.status not in _OPEN]
    latest = max(decided, key=lambda review: (_decided_at(review), review.id), default=None)
    confirmed = [latest] if latest is not None and latest.label == _CONFIRMED else []
    if run.status == "denied" or not (undecided or confirmed):
        return None
    kind = CONFLICT if undecided and confirmed else INCONSISTENT
    target = "review_required" if undecided else "rejected"
    if kind == INCONSISTENT and run.status == target:
        return None
    since = running_since(run, attempts) if run.status == "running" else None
    if kind == CONFLICT:
        skip = SKIP_CONFLICT
    elif since is not None and now - since <= STALLED_AFTER:
        skip = SKIP_RUNNING
    else:
        skip = SKIP_REJECTED if run.status == "rejected" else ""
    return {
        "run_id": run.run_id,
        "tenant_id": run.tenant_id,
        "kind": kind,
        "status": run.status,
        "target": target,
        "reviews": [
            {"review_id": item.review_id, "status": item.status, "label": item.label, "decided_at": iso_utc(item.decided_at)}
            for item in (*undecided, *confirmed)
        ],
        "running_since": iso_utc(since),
        "action": "skip" if skip else "restore",
        "reason": skip,
    }


async def _entries(session: AsyncSession, run_ids: Sequence[str]) -> list[dict[str, Any]]:
    """The entries of these runs, in the given order. Reads columns, so nothing comes from the session's copies."""
    found: list[dict[str, Any]] = []
    for start in range(0, len(run_ids), _CHUNK):
        chunk = run_ids[start:start + _CHUNK]
        columns = select(AgentRun.run_id, AgentRun.tenant_id, AgentRun.status, AgentRun.updated_at)
        runs = {row.run_id: row for row in await session.execute(columns.where(AgentRun.run_id.in_(chunk)))}
        reviews: dict[str, list[Any]] = {run_id: [] for run_id in runs}
        columns = select(
            EvaluationReview.id, EvaluationReview.run_id, EvaluationReview.review_id, EvaluationReview.status,
            EvaluationReview.label, EvaluationReview.decided_at,
        )
        for row in await session.execute(columns.where(EvaluationReview.run_id.in_(list(runs))).order_by(EvaluationReview.id)):
            reviews[row.run_id].append(row)
        running = [run_id for run_id, run in runs.items() if run.status == "running"]
        attempts: dict[str, list[Any]] = {run_id: [] for run_id in running}
        if running:
            columns = select(WorkerAttempt.id, WorkerAttempt.run_id, WorkerAttempt.status, WorkerAttempt.created_at)
            for row in await session.execute(columns.where(WorkerAttempt.run_id.in_(running))):
                attempts[row.run_id].append(row)
        now = datetime.now(timezone.utc)
        entries = (_entry(runs[key], reviews[key], attempts.get(key, []), now) for key in chunk if key in runs)
        found.extend(entry for entry in entries if entry is not None)
    return found


async def candidates(session: AsyncSession) -> list[dict[str, Any]]:
    """Every run of both classes as the preview shows it, by run ID."""
    affected = _affected().subquery()
    run_ids = (await session.scalars(select(affected.c.run_id))).all()
    return await _entries(session, sorted(run_ids))


def preview_digest(entries: list[dict[str, Any]]) -> str:
    """SHA-256 over everything the preview shows, not only over the run IDs."""
    return sha256_hex({"format": PREVIEW_FORMAT, "runs": entries})


async def _prepare(session: AsyncSession, seen: dict[str, Any], preview: str) -> tuple[str, int]:
    """Write the restoration of one run without committing: why it is left as it is ("" = commit), and the event's ID."""
    run = await lock_run(session, seen["run_id"])
    if run is None:
        return SKIP_GONE, 0
    if run.status == "denied":
        return SKIP_DENIED, 0
    current = next(iter(await _entries(session, [run.run_id])), None)
    if current is not None and current["reason"]:
        return current["reason"], 0
    if current != seen:
        return SKIP_CHANGED, 0
    apply_hold(run, seen["target"], _REASON)
    await close_open_attempts(session, run.run_id, dead_letters=seen["target"] == "rejected")
    event = add_governance_event(
        session,
        tenant_id=run.tenant_id or "default",
        user_id=JOB_ACTOR,
        run_id=run.run_id,
        event_type=EVENT_RESTORED,
        decision="allowed",
        reason=_REASON,
        details={
            "action": "restore",
            "from_status": seen["status"],
            "to_status": seen["target"],
            "review_ids": [review["review_id"] for review in seen["reviews"]],
            "preview_digest": preview,
            "actor": JOB_ACTOR,
        },
    )
    await session.flush()
    return "", event.id


async def _event_saved(session_factory: async_sessionmaker[AsyncSession], run_id: str, event_id: int, preview: str) -> bool:
    """Whether the commit of a restoration took effect. The lock waits for a transaction that is still ending."""
    details = None
    checked = False
    try:
        async with session_factory() as session:
            if session.get_bind().dialect.name == "postgresql":
                await session.execute(text(f"SET LOCAL lock_timeout = '{CHECK_LOCK_SECONDS}s'"))
            await lock_run(session, run_id)
            # By its ID: a run that got back to the state of the preview has an older event with the same digest.
            own = (GovernanceEvent.id == event_id, GovernanceEvent.run_id == run_id, GovernanceEvent.event_type == EVENT_RESTORED)
            details = await session.scalar(select(GovernanceEvent.details).where(*own))
            checked = True
    except Exception:
        if not checked:
            raise
    return (details or {}).get("preview_digest") == preview


async def _restore_run(
    session_factory: async_sessionmaker[AsyncSession], seen: dict[str, Any], preview: str, report: RestoreReport
) -> None:
    """Restore one run in its own transaction and enter it in the report. Raises only when the job is interrupted."""
    run_id = seen["run_id"]
    restored = {"run_id": run_id, "from_status": seen["status"], "to_status": seen["target"]}
    pending = {"run_id": run_id, "error": "interrupted"}
    reason, event_id, committing, committed = "", 0, False, False
    try:
        async with session_factory() as session:  # a run that is skipped is rolled back when the session closes
            reason, event_id = await _prepare(session, seen, preview)
            if not reason:
                report.unknown.append(pending)  # leaves it only once it is listed elsewhere
                committing = True
                await session.commit()
                committed = True
    except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001 - one run does not hide the others
        error = type(exc).__name__
        interrupted = isinstance(exc, asyncio.CancelledError)
        report.interrupted = report.interrupted or interrupted
        if committing and not committed:
            pending["error"] = error
            try:
                committed = await _event_saved(session_factory, run_id, event_id, preview)
            except Exception as check:  # noqa: BLE001 - neither result is known, so neither is reported
                pending["error"] = type(check).__name__
            else:
                if committed:
                    report.restored.append(restored)
                else:
                    report.skipped.append({"run_id": run_id, "reason": SKIP_ERROR, "error": error})
                report.unknown.remove(pending)
        elif committed:  # only the closing failed
            report.restored.append(restored)
            report.unknown.remove(pending)
        else:
            report.skipped.append({"run_id": run_id, "reason": reason} if reason else {"run_id": run_id, "reason": SKIP_ERROR, "error": error})
        if interrupted:
            raise
        return
    if reason:
        report.skipped.append({"run_id": run_id, "reason": reason})
    else:
        report.restored.append(restored)
        report.unknown.remove(pending)


async def restore(
    session_factory: async_sessionmaker[AsyncSession], preview: str, report: RestoreReport | None = None
) -> dict[str, list[dict[str, str]]]:
    """Restore the runs of ``preview``, each in its own transaction. Raises ``PreviewOutdatedError`` before any write.

    ``report`` is filled run by run, for a caller that must know it when the job is interrupted."""
    report = report if report is not None else RestoreReport()
    preview = preview.strip().lower()
    async with session_factory() as session:
        entries = await candidates(session)
    if not preview or preview != preview_digest(entries):
        raise PreviewOutdatedError
    for seen in entries:
        if seen["reason"]:
            report.skipped.append({"run_id": seen["run_id"], "reason": seen["reason"]})
        else:
            await _restore_run(session_factory, seen, preview, report)
    return report.as_dict()
