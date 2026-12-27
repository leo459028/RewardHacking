from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from collections.abc import Awaitable
from datetime import datetime, timedelta, timezone
from typing import Any

from aiokafka import AIOKafkaConsumer
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import trace_context, tracing
from app.core.config import get_settings
from app.infra import postgres
from app.infra.postgres import close_engine, init_engine
from app.infra.redis import get_redis
from app.models.agent_run import AgentRun
from app.observability.metrics import (
    AGENT_COMMIT_OUTCOME_UNKNOWN_TOTAL,
    AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL,
    EVALUATOR_VERDICTS_TOTAL,
    WORKER_DLQ_TOTAL,
    WORKER_DURATION_SECONDS,
    WORKER_JOBS_TOTAL,
    WORKER_RETRIES_TOTAL,
)
from app.schemas.agent import AgentRequest, AgentResponse
from app.services.audit_log import (
    get_run,
    triage_saved_review,
    update_orchestration_result,
)
from app.services.control_plane import (
    get_execution_plan_for_run,
    list_tool_definitions,
    sync_execution_plan_on_worker_completion,
)
from app.services.events import EventPublisher, KafkaEventPublisher
from app.services.evaluator import Evaluator
from app.services.finops import record_actual_usage
from app.services.finops.leases import apply_lease_effects, recorded_lease_effects, release_run_budget_lease, restore_lease_effects
from app.services.governance_audit import add_governance_event
from app.services.mcp_gateway import HARD_DENY_FLAG_PREFIXES, worker_context as mcp_worker_context
from app.services.orchestrator import AgentOrchestrator, OrchestrationResult
from app.services.policy_engine import PolicyEngine
from app.services.review_queue import get_open_review
from app.services.run_state import RedisRunStateStore, RunStateStore
from app.services.run_transitions import (
    SavedResult,
    add_discard_event,
    claim_run,
    current_plan,
    queued_state,
    saved_result,
    still_owner,
)
from app.workers.retry_dispatcher import retry_dispatcher

logger = logging.getLogger(__name__)

# v1.6.7 D25: how long the check of an unconfirmed commit waits for the run lock, and for everything around that.
COMMIT_CHECK_LOCK_SECONDS = 10.0
COMMIT_CHECK_EXTRA_SECONDS = 5.0


def _events_for_topics(summary: dict) -> list[tuple[str, dict]]:
    settings = get_settings()
    topic_by_key = {
        "execution_event": settings.kafka_execution_topic,
        "evaluation_event": settings.kafka_evaluation_topic,
        "incident_event": settings.kafka_incident_topic,
    }
    return [
        (topic, summary[key])
        for key, topic in topic_by_key.items()
        if isinstance(summary.get(key), dict)
    ]


def _failed_result(run_id: str, message: str) -> OrchestrationResult:
    response = AgentResponse(
        run_id=run_id,
        status="failed",
        decision_reason=message,
        risk_score=1.0,
        policy_flags=["worker_failed"],
    )
    summary = {
        "run_state": {"status": "failed"},
        "worker_error": {"message": message},
        "event_timeline": [{"event_type": "worker.failed", "status": "failed"}],
    }
    return OrchestrationResult(response=response, execution_output="", evaluation_summary=summary)


def _retry_result(run_id: str, message: str) -> OrchestrationResult:
    response = AgentResponse(
        run_id=run_id,
        status="queued",
        decision_reason=message,
        risk_score=1.0,
        policy_flags=["worker_retry_scheduled"],
    )
    summary = {
        "run_state": queued_state(datetime.now(timezone.utc)),
        "worker_error": {"message": message},
        "event_timeline": [{"event_type": "worker.retry_scheduled", "status": "queued"}],
    }
    return OrchestrationResult(response=response, execution_output="", evaluation_summary=summary)


def _missing_execution_plan_result(run_id: str) -> OrchestrationResult:
    message = "Control plane execution plan is missing; execution requires approval."
    response = AgentResponse(
        run_id=run_id,
        status="awaiting_approval",
        decision_reason=message,
        risk_score=1.0,
        policy_flags=["missing_execution_plan"],
    )
    summary = {
        "run_state": {"status": "awaiting_approval"},
        "control_plane": {
            "status": "missing_execution_plan",
            "reason": message,
        },
        "approval": {
            "status": "pending",
            "reason": message,
        },
        "event_timeline": [
            {
                "event_type": "control_plane.plan_missing",
                "status": "awaiting_approval",
            }
        ],
    }
    return OrchestrationResult(response=response, execution_output="", evaluation_summary=summary)


async def _after_commit(action: str, write: Awaitable[Any]) -> Any:
    """One Redis write that follows a confirmed commit: the result stands, so a failure is only logged and counted."""
    try:
        return await write
    except Exception:  # noqa: BLE001
        AGENT_POST_COMMIT_REDIS_FAILURES_TOTAL.labels(action=action).inc()
        logger.exception("Redis was not updated after the commit (%s)", action)
        return None


async def _look_up_result(session: AsyncSession, run_id: str, attempt_id: int, written: str) -> SavedResult | None:
    """Ask the database, over a new connection, whether the write-back was committed (v1.6.7 D25)."""
    async with asyncio.timeout(COMMIT_CHECK_LOCK_SECONDS + COMMIT_CHECK_EXTRA_SECONDS):
        try:
            await session.rollback()
        except Exception as exc:  # noqa: BLE001 - its connection may be gone; the check has its own
            logger.warning("rollback after an unconfirmed commit failed: %s", type(exc).__name__)
        async with AsyncSession(session.bind, expire_on_commit=False) as check:
            if session.bind.dialect.name == "postgresql":
                milliseconds = str(int(COMMIT_CHECK_LOCK_SECONDS * 1000))
                await check.execute(select(func.set_config("lock_timeout", milliseconds, True)))
            return await saved_result(check, run_id, attempt_id, written=written)


async def _commit_result(session: AsyncSession, run_id: str, attempt_id: int, *, written: str, follow_up: list[str]) -> SavedResult | None:
    """Commit the write-back. None = confirmed at once; otherwise what the database says after the answer was lost.

    Raises the original exception when nothing was committed, and when that cannot be found out: then nothing more is
    written, because the run may already have moved on.
    """
    try:
        await session.commit()
        return None
    except Exception as exc:
        failure = type(exc).__name__  # the text of a database error can quote a row, so it stays out of the log
        try:
            saved = await _look_up_result(session, run_id, attempt_id, written)
            unknown = "attempt or run not found" if saved is None else ""
        except Exception as check_error:  # noqa: BLE001
            saved, unknown = None, type(check_error).__name__
        if saved is None:
            AGENT_COMMIT_OUTCOME_UNKNOWN_TOTAL.inc()
            logger.error(
                "commit outcome unknown: run %s, attempt %s, commit failed with %s, check failed with %s; "
                "nothing more is written, not guaranteed: %s",
                run_id, attempt_id, failure, unknown, ", ".join(follow_up),
            )
            raise
        if not saved.committed:
            raise
        logger.warning("run %s, attempt %s: the result was committed although the commit failed with %s", run_id, attempt_id, failure)
        return saved


async def _count_tool_failures(
    session: AsyncSession, state_store: RunStateStore, *, run_id: str, tenant_id: str, user_id: str, tools: list[str], reason: str
) -> None:
    settings = get_settings()
    opened: list[str] = []
    for tool_name in dict.fromkeys(tools):
        rec = await _after_commit(
            "breaker",
            state_store.record_tool_failure(
                tool_name,
                reason=reason,
                threshold=settings.tool_breaker_failure_threshold,
                ttl_seconds=settings.tool_breaker_ttl_seconds,
            ),
        )
        if rec and rec.get("tripped"):
            opened.append(tool_name)
            add_governance_event(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                run_id=run_id,
                event_type="tool_breaker.opened",
                decision="tripped",
                reason=f"Auto-tripped after {rec.get('failure_count')} failures: {reason}",
                details={
                    "tool_name": tool_name,
                    "source": "worker_auto",
                    "failure_count": rec.get("failure_count"),
                    "threshold": rec.get("threshold"),
                },
            )
    if not opened:
        return
    try:
        await session.commit()
    except Exception as exc:  # noqa: BLE001 - the result is saved and the breaker is open; the rest must still follow
        logger.error("run %s: the event for the opened breakers %s was not saved: %s", run_id, opened, type(exc).__name__)
        await session.rollback()


async def _current_run(session: AsyncSession, run_id: str) -> AgentRun | None:
    return await session.scalar(select(AgentRun).where(AgentRun.run_id == run_id).execution_options(populate_existing=True))


async def _process_run_by_id(
    session,
    *,
    run_id: str,
    state_store: RunStateStore,
    event_publisher: EventPublisher,
    orchestrator: AgentOrchestrator | None = None,
    max_attempts: int | None = None,
):
    """Claim, execute, write back: two commits, and what follows them never changes the result (v1.6.7 D24, D25)."""
    claim = await claim_run(session, run_id, now=datetime.now(timezone.utc))
    if claim.attempt is None:
        if not claim.held:
            await session.rollback()
        else:
            await session.commit()
        run = await _current_run(session, run_id)
        if run is None:
            raise ValueError(f"Run not found: {run_id}")
        if claim.held:
            await _after_commit("state", state_store.set_run_state(run_id, run.status))
        return run

    run = await get_run(session, run_id)
    request = AgentRequest.model_validate(run.request_payload)
    attempt_id, attempt_number, tenant_id = claim.attempt.id, claim.attempt.attempt_number, run.tenant_id
    has_plan = await get_execution_plan_for_run(session, run_id) is not None
    started_at = time.perf_counter()
    await session.commit()
    await _after_commit("state", state_store.set_run_state(run_id, "running"))

    failure_reason = ""
    if not has_plan:
        result = _missing_execution_plan_result(run_id)
    else:
        try:
            result = await _execute(session, state_store, request, run_id=run_id, orchestrator=orchestrator)
        except Exception as exc:
            await session.rollback()  # a failed query leaves the transaction unusable, and the retry must still be saved
            failure_reason = str(exc) or type(exc).__name__  # never blank: it shows later that a result was saved
            max_attempts = max_attempts or get_settings().worker_max_attempts
            if attempt_number >= max_attempts:
                result = _failed_result(run_id, f"Retry exhausted: {failure_reason}")
            else:
                result = _retry_result(run_id, f"Worker retry scheduled: {failure_reason}")
    elapsed_ms = max(1, int((time.perf_counter() - started_at) * 1000))

    run = await still_owner(session, run_id, attempt_id)
    if run is None:
        await session.rollback()
        await add_discard_event(session, run_id, tenant_id=tenant_id, attempt_id=attempt_id, result_status=result.response.status)
        await session.commit()
        logger.warning("run %s: the result of attempt %s was discarded", run_id, attempt_id)
        return await _current_run(session, run_id)

    # One transaction from here to ``_commit_result``. Nothing in it writes to Redis.
    plan = await current_plan(session, run_id)
    if result.response.status == "denied":
        await release_run_budget_lease(
            session,
            None,
            run_id=run_id,
            tenant_id=run.tenant_id,
            only_tenant_id=run.tenant_id or None,
            reason=result.response.decision_reason or "mcp_worker_hard_deny",
        )
    updated = await update_orchestration_result(session, run, request, result, commit=False)
    await sync_execution_plan_on_worker_completion(
        session,
        run=updated,
        duration_ms=elapsed_ms,
        failure_reason=failure_reason,
    )
    mcp_hard_denied = updated.status == "denied" and any(
        str(flag).startswith(HARD_DENY_FLAG_PREFIXES) for flag in (result.response.policy_flags or [])
    )
    if has_plan and not mcp_hard_denied:
        await record_actual_usage(session, run=updated, plan=plan, is_failed_retry=bool(failure_reason), commit=False)
    attempt = claim.attempt
    attempt.status = updated.status
    if failure_reason:
        attempt.status = "dlq" if updated.status == "failed" else "retry_scheduled"
        attempt.failure_reason = failure_reason
        if attempt.status == "retry_scheduled":
            attempt.next_retry_at = datetime.now(timezone.utc) + timedelta(
                seconds=get_settings().worker_retry_backoff_seconds * attempt_number
            )
    elif not has_plan:
        attempt.failure_reason = "missing_execution_plan"
    review = await get_open_review(session, run_id)  # there was none before this result (``still_owner``)

    # Everything the follow-up needs, noted before the commit: afterwards the run may already belong to newer work.
    status, attempt_status, user_id = updated.status, attempt.status, updated.user_id
    review_id = review.review_id if review is not None else ""
    summary = dict(updated.evaluation_summary)
    lease_effects = recorded_lease_effects(session)
    failed_tools = list(request.allowed_tools or []) if failure_reason and not claim.automatic else []  # v1.6.7 D39
    follow_up = [
        *(["token lease copy"] if lease_effects else []),
        *(["tool breaker count"] if failed_tools else []),
        *(["judge triage"] if review_id else []),
        "run state display",
        "event publication",
    ]
    saved = await _commit_result(session, run_id, attempt_id, written=attempt_status, follow_up=follow_up)
    if saved is not None:
        restore_lease_effects(session, lease_effects if saved.current else [])

    await apply_lease_effects(session, state_store)
    await _after_commit("state", state_store.set_run_state(run_id, status if saved is None else saved.run_status))
    if failed_tools:
        await _count_tool_failures(
            session, state_store, run_id=run_id, tenant_id=tenant_id, user_id=user_id, tools=failed_tools, reason=failure_reason
        )
    if attempt_status == "retry_scheduled":
        WORKER_RETRIES_TOTAL.inc()
    if attempt_status == "dlq":
        WORKER_DLQ_TOTAL.inc()
    verdict = summary.get("evaluation_event", {}).get("payload", {}).get("verdict")
    if verdict:
        EVALUATOR_VERDICTS_TOTAL.labels(verdict=verdict).inc()
    WORKER_JOBS_TOTAL.labels(status=status).inc()
    if review_id:
        await triage_saved_review(session, review_id)
    WORKER_DURATION_SECONDS.observe(time.perf_counter() - started_at, exemplar=tracing.exemplar(trace_context.current()))

    for topic, event_payload in _events_for_topics(summary):
        await event_publisher.publish(topic, run_id, event_payload)
    return await _current_run(session, run_id)


async def _execute(
    session: AsyncSession, state_store: RunStateStore, request: AgentRequest, *, run_id: str, orchestrator: AgentOrchestrator | None
) -> OrchestrationResult:
    """Run the agent. It reads the database and the breakers in Redis, and writes neither."""
    orchestrator = orchestrator or AgentOrchestrator(
        policy_engine=PolicyEngine(risk_threshold=get_settings().default_risk_threshold),
        evaluator=Evaluator(),
    )
    disabled_tools = list((await state_store.get_open_breakers(request.allowed_tools)).keys())
    registry_tools = await list_tool_definitions(session)
    allowed_tool_map = {str(item["tool_name"]): item for item in registry_tools}
    mcp_context = await mcp_worker_context(
        session,
        state_store,
        settings=get_settings(),
        request=request,
        tools=registry_tools,
    )
    execute_kwargs: dict = {"run_id": run_id, "disabled_tools": disabled_tools}
    execute_params = inspect.signature(orchestrator.execute).parameters
    if "mcp_context" in execute_params:
        execute_kwargs["mcp_context"] = mcp_context
    if "allowed_tool_map" in execute_params:
        execute_kwargs["allowed_tool_map"] = allowed_tool_map
    return orchestrator.execute(request, **execute_kwargs)


async def process_run_by_id(
    session,
    *,
    run_id: str,
    state_store: RunStateStore,
    event_publisher: EventPublisher,
    orchestrator: AgentOrchestrator | None = None,
    max_attempts: int | None = None,
):
    """Worker entry point for one queued run, inside a ``worker.process_run`` span (v1.6.0 D8)."""
    with tracing.start_span("worker.process_run", attributes={"rh.run_id": run_id}) as span:
        updated = await _process_run_by_id(
            session,
            run_id=run_id,
            state_store=state_store,
            event_publisher=event_publisher,
            orchestrator=orchestrator,
            max_attempts=max_attempts,
        )
        if updated is not None:
            span.set_attributes({"rh.status": str(getattr(updated, "status", "")), "rh.tenant_id": str(getattr(updated, "tenant_id", ""))})
        return updated


async def process_message(
    value: dict,
    headers,
    *,
    session_factory,
    state_store: RunStateStore,
    event_publisher: EventPublisher,
    topic: str,
):
    """Process one request-topic message inside a consumer span (v1.6.0 D3: trace continues from the producer)."""
    run_id = value.get("run_id") or (value.get("payload") or {}).get("run_id")
    if not run_id:
        return None
    context = trace_context.context_from_message(headers, value.get("trace_id"))
    with tracing.start_span(
        f"{topic} process",
        kind=tracing.SPAN_KIND_CONSUMER,
        context=context,
        new_span=False,
        attributes={"messaging.system": "kafka", "messaging.destination.name": topic, "messaging.operation.type": "process"},
    ):
        async with session_factory() as session:
            return await process_run_by_id(
                session,
                run_id=run_id,
                state_store=state_store,
                event_publisher=event_publisher,
            )


async def run_worker() -> None:
    settings = get_settings()
    init_engine(settings)
    tracing.configure(settings, service_name="rewardhacking-worker")
    state_store = RedisRunStateStore(get_redis(settings))
    event_publisher = KafkaEventPublisher(settings)
    consumer = AIOKafkaConsumer(
        settings.kafka_request_topic,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id="reward-guardrail-workers",
        value_deserializer=lambda value: json.loads(value.decode("utf-8")),
    )
    await consumer.start()
    try:
        if postgres.SessionLocal is None:
            raise RuntimeError("SessionLocal is not initialized")
        async with retry_dispatcher(postgres.SessionLocal, event_publisher):  # v1.6.7 D14
            async for message in consumer:
                await process_message(
                    message.value,
                    message.headers,
                    session_factory=postgres.SessionLocal,
                    state_store=state_store,
                    event_publisher=event_publisher,
                    topic=settings.kafka_request_topic,
                )
    finally:
        await consumer.stop()
        await close_engine()
        tracing.shutdown()


if __name__ == "__main__":
    asyncio.run(run_worker())
