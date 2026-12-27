"""Worker dead-letter queue (moved from ``app/api/routes.py`` in v1.6.6 D4a, router split rule)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.common import _query_tenant, _transition_actor, run_missing
from app.api.deps import get_event_publisher, get_state_store
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.schemas.audit import DlqResolveRequest, RunRecord, WorkerAttemptRecord
from app.services.audit_log import get_run, get_run_tenant, list_worker_attempts, requeue_dlq_run, resolve_dlq_run
from app.services.auth import AuthContext, get_auth_context, require_role, require_tenant_scope
from app.services.events import EventPublisher
from app.services.finops.leases import apply_lease_effects
from app.services.run_state import RunStateStore
from app.services.run_submission import require_submission, show_run_state
from app.services.run_transitions import RunTransitionError
from app.workers.producer import make_event

router = APIRouter(prefix="/v1", tags=["agent"])


@router.get("/worker/dlq", response_model=list[WorkerAttemptRecord])
async def get_worker_dlq(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    # v1.6.6 D5a: a platform caller sees every tenant, everyone else only their own.
    tenant_id = require_tenant_scope(auth_context, None, platform_may_cross=True, code="tenant_mismatch")
    return await list_worker_attempts(session, status="dlq", tenant_id=tenant_id)


@router.post("/worker/dlq/{run_id}/requeue", response_model=RunRecord)
async def post_worker_dlq_requeue(
    run_id: str,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    require_role(auth_context, "operator", "admin")
    # v1.6.6 D5a: the tenant before the requeue, because the requeue commits.
    target_tenant = await get_run_tenant(session, run_id)
    if target_tenant is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    _query_tenant(target_tenant, auth_context)
    actor = _transition_actor(auth_context)
    try:
        await require_submission(session, state_store, run_id, "requeue", actor=actor)
        run = await requeue_dlq_run(session, run_id, actor)
    except RunTransitionError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found.")
    await apply_lease_effects(session, state_store)
    await show_run_state(state_store, run.run_id, run.status)
    event = make_event("agent.requested", run.run_id, {"request": run.request_payload})
    await event_publisher.publish(get_settings().kafka_request_topic, run.run_id, event)
    return run


@router.post("/worker/dlq/{run_id}/resolve", response_model=list[WorkerAttemptRecord])
async def post_worker_dlq_resolve(
    run_id: str,
    payload: DlqResolveRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "operator", "admin")
    run = await get_run(session, run_id)
    if run is None:
        raise await run_missing(session, run_id, auth_context)
    _query_tenant(run.tenant_id, auth_context)
    reason = payload.reason if payload is not None else "Resolved by operator"
    try:
        attempts = await resolve_dlq_run(session, run_id, reason=reason, actor=_transition_actor(auth_context))
    except RunTransitionError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc
    await apply_lease_effects(session, state_store)
    return attempts
