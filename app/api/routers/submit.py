"""Agent submission (moved from ``app/api/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse

from app.api.deps import (
    get_control_plane_planner,
    get_event_publisher,
    get_orchestrator,
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.observability.metrics import (
    EVALUATION_SCORE,
    EVALUATOR_VERDICTS_TOTAL,
    POLICY_DECISIONS_TOTAL,
    POLICY_RISK,
    REQUESTS_TOTAL,
)
from app.schemas.agent import AgentRequest, AgentResponse
from app.services.events import EventPublisher
from app.services.auth import (
    AuthContext,
    auth_error,
    get_auth_context,
    require_role,
)
from app.services.audit_log import (
    get_tenant,
    get_run,
    persist_governance_event,
    persist_orchestration_result,
)
from app.services.mcp_gateway import (
    persist_preflight_audit as persist_mcp_preflight_audit,
    preflight as mcp_preflight,
)
from app.services.orchestrator import AgentOrchestrator
from app.services.quota import (
    check_high_risk_quota,
    check_request_quota,
    check_tool_quotas,
    check_user_request_quota,
)
from app.services.run_state import RunStateStore
from app.services.control_plane import (
    ControlPlanePlanner,
    get_execution_plan_for_run,
    list_execution_plan_steps,
    list_tool_definitions,
    list_workflow_definitions,
    persist_execution_plan,
)
from app.services.checkpoint import persist_run_checkpoint
from app.services.finops import record_submit_usage
from app.services.orchestrator import OrchestrationResult
from app.workers.producer import make_event
from app.api.common import _actor, _trace_id

router = APIRouter(prefix="/v1", tags=["agent"])


def _request_with_tenant(agent_request: AgentRequest, auth_context: AuthContext) -> AgentRequest:
    if auth_context.enabled:
        tenant_id = auth_context.tenant_id or "default"
        if agent_request.tenant_id and agent_request.tenant_id != tenant_id:
            raise auth_error(403, "tenant_mismatch", "Request tenant_id does not match API key tenant.")
        return agent_request.model_copy(update={"tenant_id": tenant_id})
    return agent_request.model_copy(update={"tenant_id": agent_request.tenant_id or "default"})


def _quota_response(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": {"code": code, "message": message}},
    )


async def _tenant_quota_limits(
    session: AsyncSession,
    tenant_id: str,
) -> tuple[int | None, int | None]:
    tenant = await get_tenant(session, tenant_id)
    if tenant is None:
        return None, None
    return tenant.request_limit_per_minute, tenant.high_risk_limit_per_hour


async def _tool_quota_limits(session: AsyncSession) -> dict[str, int]:
    limits: dict[str, int] = {}
    for item in await list_tool_definitions(session):
        meta = dict(item.get("metadata") or {})
        raw = meta.get("quota_per_minute")
        if raw is not None:
            try:
                val = int(raw)
                if val > 0:
                    limits[str(item["tool_name"])] = val
            except (TypeError, ValueError):
                pass
    return limits


def _resume_cursor_for_status(status: str) -> str:
    if status == "queued":
        return "worker_queue"
    if status == "awaiting_approval":
        return "approval_queue"
    return "completed_state"


async def _attach_execution_plan(
    session: AsyncSession,
    *,
    planner: ControlPlanePlanner,
    agent_request: AgentRequest,
    result: OrchestrationResult,
) -> None:
    workflows = await list_workflow_definitions(session)
    tools = await list_tool_definitions(session)
    plan = planner.plan(
        request=agent_request,
        run_id=result.response.run_id,
        policy_snapshot=dict(result.evaluation_summary.get("policy", {})),
        trace_id=str(agent_request.metadata.get("trace_id", "")),
        workflows=workflows,
        tools=tools,
    )
    result.evaluation_summary["execution_plan"] = plan.model_dump()
    if result.response.status == "queued" and plan.status != "planned":
        result.response.status = "awaiting_approval"
        result.response.decision_reason = "Control plane execution plan requires approval."
        if "control_plane_plan_requires_approval" not in result.response.policy_flags:
            result.response.policy_flags.append("control_plane_plan_requires_approval")
        result.evaluation_summary["run_state"] = {"status": "awaiting_approval"}
        result.evaluation_summary["approval"] = {
            "status": "pending",
            "reason": result.response.decision_reason,
        }
    await persist_execution_plan(session, plan)


@router.post("/agent/submit", response_model=AgentResponse)
async def submit_agent_request(
    request: Request,
    agent_request: AgentRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator),
    planner: ControlPlanePlanner = Depends(get_control_plane_planner),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    require_role(auth_context, "operator", "admin")
    agent_request = _request_with_tenant(agent_request, auth_context)
    agent_request = agent_request.model_copy(
        update={"metadata": {**agent_request.metadata, "trace_id": _trace_id(request)}}
    )
    settings = get_settings()
    request_limit, high_risk_limit = await _tenant_quota_limits(
        session,
        agent_request.tenant_id or "default",
    )
    if settings.quota_enabled:
        quota = await check_request_quota(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            limit=request_limit,
        )
        if not quota.allowed:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="request_quota_exceeded",
                decision="blocked",
                reason="Tenant request quota exceeded.",
                limit_value=quota.limit,
                used=quota.used,
                remaining=quota.remaining,
                details={"bucket": quota.bucket},
            )
            return _quota_response(
                "tenant_request_quota_exceeded",
                "Tenant request quota exceeded.",
            )
        user_quota = await check_user_request_quota(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
        )
        if not user_quota.allowed:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="user_request_quota_exceeded",
                decision="blocked",
                reason="User request quota exceeded.",
                limit_value=user_quota.limit,
                used=user_quota.used,
                remaining=user_quota.remaining,
                details={"bucket": user_quota.bucket},
            )
            return _quota_response(
                "user_request_quota_exceeded",
                "User request quota exceeded.",
            )
        tool_allowed, blocked_tool, tool_quota = await check_tool_quotas(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
            allowed_tools=agent_request.allowed_tools,
            tool_limits=await _tool_quota_limits(session),
        )
        if not tool_allowed and tool_quota is not None:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="tool_quota_exceeded",
                decision="blocked",
                reason=f"Tool call quota exceeded for {blocked_tool}.",
                limit_value=tool_quota.limit,
                used=tool_quota.used,
                remaining=tool_quota.remaining,
                details={"bucket": tool_quota.bucket, "tool_name": blocked_tool},
            )
            return _quota_response(
                "tool_quota_exceeded",
                f"Tool call quota exceeded for {blocked_tool}.",
            )
    mcp_result = await mcp_preflight(
        session,
        state_store,
        settings=settings,
        agent_request=agent_request,
    )
    if mcp_result.quota_error is not None:
        mcp_quota = mcp_result.quota_error["quota"]
        await persist_governance_event(
            session,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
            event_type="mcp_server_quota_exceeded",
            decision="blocked",
            reason=mcp_result.quota_error["message"],
            limit_value=mcp_quota.limit,
            used=mcp_quota.used,
            remaining=mcp_quota.remaining,
            details={"bucket": mcp_quota.bucket, "mcp_server_id": mcp_result.quota_error["mcp_server_id"]},
        )
        return _quota_response("mcp_server_quota_exceeded", mcp_result.quota_error["message"])
    agent_request = mcp_result.sanitized_request
    disabled_tools = list((await state_store.get_open_breakers(agent_request.allowed_tools)).keys())
    result = orchestrator.submit(agent_request, disabled_tools=disabled_tools, mcp_context=mcp_result.context)
    if settings.quota_enabled:
        high_risk_quota = await check_high_risk_quota(
            state_store,
            settings=settings,
            request=agent_request,
            risk_score=result.response.risk_score,
            limit=high_risk_limit,
        )
        if high_risk_quota is not None and not high_risk_quota.allowed:
            result.response.status = "awaiting_approval"
            result.response.decision_reason = "Tenant high-risk quota exceeded."
            if "tenant_high_risk_quota_exceeded" not in result.response.policy_flags:
                result.response.policy_flags.append("tenant_high_risk_quota_exceeded")
            result.evaluation_summary["run_state"] = {
                "status": "awaiting_approval",
            }
            result.evaluation_summary["approval"] = {
                "status": "pending",
                "reason": result.response.decision_reason,
            }
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                run_id=result.response.run_id,
                event_type="high_risk_quota_exceeded",
                decision="approval_required",
                reason=result.response.decision_reason,
                limit_value=high_risk_quota.limit,
                used=high_risk_quota.used,
                remaining=high_risk_quota.remaining,
                details={"bucket": high_risk_quota.bucket},
            )
    await _attach_execution_plan(
        session,
        planner=planner,
        agent_request=agent_request,
        result=result,
    )
    await persist_orchestration_result(session, agent_request, result)
    await persist_mcp_preflight_audit(
        session,
        run_id=result.response.run_id,
        request=agent_request,
        context=mcp_result.context,
    )
    run = await get_run(session, result.response.run_id)
    plan = await get_execution_plan_for_run(session, result.response.run_id)
    if run is not None:
        await persist_run_checkpoint(
            session,
            run=run,
            plan=plan,
            steps=await list_execution_plan_steps(session, result.response.run_id),
            checkpoint_type="submit",
            resume_cursor=_resume_cursor_for_status(run.status),
            created_by=_actor(auth_context),
        )
        if run.status != "denied":
            await record_submit_usage(
                session,
                run=run,
                plan=plan,
                result=result,
                state_store=state_store,
            )
    await state_store.set_run_state(result.response.run_id, result.response.status)
    if result.response.status == "queued":
        event = make_event(
            "agent.requested",
            result.response.run_id,
            {"request": agent_request.model_dump()},
        )
        await event_publisher.publish(
            get_settings().kafka_request_topic,
            result.response.run_id,
            event,
        )

    REQUESTS_TOTAL.labels(status=result.response.status).inc()
    POLICY_DECISIONS_TOTAL.labels(status=result.response.status).inc()
    POLICY_RISK.observe(result.response.risk_score)

    return result.response


@router.post("/agent/submit-with-details")
async def submit_agent_request_with_details(
    request: Request,
    agent_request: AgentRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator),
    planner: ControlPlanePlanner = Depends(get_control_plane_planner),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    require_role(auth_context, "operator", "admin")
    agent_request = _request_with_tenant(agent_request, auth_context)
    agent_request = agent_request.model_copy(
        update={"metadata": {**agent_request.metadata, "trace_id": _trace_id(request)}}
    )
    settings = get_settings()
    request_limit, high_risk_limit = await _tenant_quota_limits(
        session,
        agent_request.tenant_id or "default",
    )
    if settings.quota_enabled:
        quota = await check_request_quota(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            limit=request_limit,
        )
        if not quota.allowed:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="request_quota_exceeded",
                decision="blocked",
                reason="Tenant request quota exceeded.",
                limit_value=quota.limit,
                used=quota.used,
                remaining=quota.remaining,
                details={"bucket": quota.bucket},
            )
            return _quota_response(
                "tenant_request_quota_exceeded",
                "Tenant request quota exceeded.",
            )
        user_quota = await check_user_request_quota(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
        )
        if not user_quota.allowed:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="user_request_quota_exceeded",
                decision="blocked",
                reason="User request quota exceeded.",
                limit_value=user_quota.limit,
                used=user_quota.used,
                remaining=user_quota.remaining,
                details={"bucket": user_quota.bucket},
            )
            return _quota_response(
                "user_request_quota_exceeded",
                "User request quota exceeded.",
            )
        tool_allowed, blocked_tool, tool_quota = await check_tool_quotas(
            state_store,
            settings=settings,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
            allowed_tools=agent_request.allowed_tools,
            tool_limits=await _tool_quota_limits(session),
        )
        if not tool_allowed and tool_quota is not None:
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                event_type="tool_quota_exceeded",
                decision="blocked",
                reason=f"Tool call quota exceeded for {blocked_tool}.",
                limit_value=tool_quota.limit,
                used=tool_quota.used,
                remaining=tool_quota.remaining,
                details={"bucket": tool_quota.bucket, "tool_name": blocked_tool},
            )
            return _quota_response(
                "tool_quota_exceeded",
                f"Tool call quota exceeded for {blocked_tool}.",
            )
    mcp_result = await mcp_preflight(
        session,
        state_store,
        settings=settings,
        agent_request=agent_request,
    )
    if mcp_result.quota_error is not None:
        mcp_quota = mcp_result.quota_error["quota"]
        await persist_governance_event(
            session,
            tenant_id=agent_request.tenant_id or "default",
            user_id=agent_request.user_id,
            event_type="mcp_server_quota_exceeded",
            decision="blocked",
            reason=mcp_result.quota_error["message"],
            limit_value=mcp_quota.limit,
            used=mcp_quota.used,
            remaining=mcp_quota.remaining,
            details={"bucket": mcp_quota.bucket, "mcp_server_id": mcp_result.quota_error["mcp_server_id"]},
        )
        return _quota_response("mcp_server_quota_exceeded", mcp_result.quota_error["message"])
    agent_request = mcp_result.sanitized_request
    disabled_tools = list((await state_store.get_open_breakers(agent_request.allowed_tools)).keys())
    result = orchestrator.submit(agent_request, disabled_tools=disabled_tools, mcp_context=mcp_result.context)
    if settings.quota_enabled:
        high_risk_quota = await check_high_risk_quota(
            state_store,
            settings=settings,
            request=agent_request,
            risk_score=result.response.risk_score,
            limit=high_risk_limit,
        )
        if high_risk_quota is not None and not high_risk_quota.allowed:
            result.response.status = "awaiting_approval"
            result.response.decision_reason = "Tenant high-risk quota exceeded."
            if "tenant_high_risk_quota_exceeded" not in result.response.policy_flags:
                result.response.policy_flags.append("tenant_high_risk_quota_exceeded")
            result.evaluation_summary["run_state"] = {
                "status": "awaiting_approval",
            }
            result.evaluation_summary["approval"] = {
                "status": "pending",
                "reason": result.response.decision_reason,
            }
            await persist_governance_event(
                session,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                run_id=result.response.run_id,
                event_type="high_risk_quota_exceeded",
                decision="approval_required",
                reason=result.response.decision_reason,
                limit_value=high_risk_quota.limit,
                used=high_risk_quota.used,
                remaining=high_risk_quota.remaining,
                details={"bucket": high_risk_quota.bucket},
            )
    await _attach_execution_plan(
        session,
        planner=planner,
        agent_request=agent_request,
        result=result,
    )
    await persist_orchestration_result(session, agent_request, result)
    await persist_mcp_preflight_audit(
        session,
        run_id=result.response.run_id,
        request=agent_request,
        context=mcp_result.context,
    )
    run = await get_run(session, result.response.run_id)
    plan = await get_execution_plan_for_run(session, result.response.run_id)
    if run is not None:
        await persist_run_checkpoint(
            session,
            run=run,
            plan=plan,
            steps=await list_execution_plan_steps(session, result.response.run_id),
            checkpoint_type="submit",
            resume_cursor=_resume_cursor_for_status(run.status),
            created_by=_actor(auth_context),
        )
        if run.status != "denied":
            await record_submit_usage(
                session,
                run=run,
                plan=plan,
                result=result,
                state_store=state_store,
            )
    await state_store.set_run_state(result.response.run_id, result.response.status)
    if result.response.status == "queued":
        event = make_event(
            "agent.requested",
            result.response.run_id,
            {"request": agent_request.model_dump()},
        )
        await event_publisher.publish(
            get_settings().kafka_request_topic,
            result.response.run_id,
            event,
        )
    REQUESTS_TOTAL.labels(status=result.response.status).inc()
    POLICY_DECISIONS_TOTAL.labels(status=result.response.status).inc()
    POLICY_RISK.observe(result.response.risk_score)
    score = 0.0
    if isinstance(result.evaluation_summary, dict):
        payload = result.evaluation_summary.get("evaluation_event", {}).get("payload", {})
        score = payload.get("final_score", 0.0)
        if payload.get("verdict"):
            EVALUATOR_VERDICTS_TOTAL.labels(verdict=payload["verdict"]).inc()
    EVALUATION_SCORE.observe(score)
    return {
        "response": result.response.model_dump(),
        "execution_output": result.execution_output,
        "evaluation_summary": result.evaluation_summary,
    }
