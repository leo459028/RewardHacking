
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import text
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
from app.schemas.control_plane import (
    McpBreakerRecord,
    McpServerCreateRequest,
    McpServerRecord,
    ToolBreakerActionRequest,
    ToolArgumentValidationRequest,
    ToolArgumentValidationResponse,
    ToolBreakerRecord,
    ToolDefinitionCreateRequest,
    ToolDefinitionRecord,
    WorkflowDefinitionCreateRequest,
    WorkflowDefinitionRecord,
)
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
    get_mcp_server_map,
    list_mcp_servers,
    persist_preflight_audit as persist_mcp_preflight_audit,
    preflight as mcp_preflight,
    resolve_tool_mcp_server,
    sanitize_tool_arguments,
    upsert_mcp_server,
    validate_tool_arguments,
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
    create_tool_definition,
    create_workflow_definition,
    get_execution_plan_for_run,
    list_execution_plan_steps,
    list_tool_definitions,
    list_workflow_definitions,
    persist_execution_plan,
    tool_to_dict,
    workflow_to_dict,
)
from app.services.checkpoint import (
    persist_run_checkpoint,
)
from app.services.finops import (
    record_submit_usage,
)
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


def _workflow_record(payload: dict) -> WorkflowDefinitionRecord:
    return WorkflowDefinitionRecord(**payload)


def _tool_record(payload: dict) -> ToolDefinitionRecord:
    return ToolDefinitionRecord(
        tool_name=payload["tool_name"],
        display_name=payload["display_name"],
        status=payload["status"],
        task_types=payload["task_types"],
        requires_approval=payload["requires_approval"],
        risk_level=payload["risk_level"],
        metadata=payload.get("metadata", {}),
    )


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


@router.get("/healthz")
async def healthz():
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(session: AsyncSession = Depends(get_session)):
    await session.execute(text("SELECT 1"))
    return {"status": "ready"}


# v1.6.6 D4a: /metrics and /dashboard/summary moved to app/api/routers/monitoring.py.


@router.get("/control-plane/workflows", response_model=list[WorkflowDefinitionRecord])
async def get_control_plane_workflows(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    return [_workflow_record(item) for item in await list_workflow_definitions(session)]


@router.post("/control-plane/workflows", response_model=WorkflowDefinitionRecord)
async def post_control_plane_workflow(
    payload: WorkflowDefinitionCreateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    workflow = await create_workflow_definition(
        session,
        workflow_id=payload.workflow_id,
        version=payload.version,
        task_type=payload.task_type,
        display_name=payload.display_name,
        status=payload.status,
        definition=payload.definition,
    )
    return _workflow_record(workflow_to_dict(workflow))


@router.get("/control-plane/tools", response_model=list[ToolDefinitionRecord])
async def get_control_plane_tools(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    return [_tool_record(item) for item in await list_tool_definitions(session)]


@router.post("/control-plane/tools", response_model=ToolDefinitionRecord)
async def post_control_plane_tool(
    payload: ToolDefinitionCreateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "admin")
    tool = await create_tool_definition(
        session,
        tool_name=payload.tool_name,
        display_name=payload.display_name,
        status=payload.status,
        task_types=payload.task_types,
        requires_approval=payload.requires_approval,
        risk_level=payload.risk_level,
        metadata=payload.metadata,
    )
    return _tool_record(tool_to_dict(tool))


def _mcp_server_record(server: dict, open_breakers: dict) -> McpServerRecord:
    return McpServerRecord(**server, breaker_open=server["mcp_server_id"] in open_breakers)


@router.get("/control-plane/mcp-servers", response_model=list[McpServerRecord])
async def get_control_plane_mcp_servers(
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "viewer", "operator", "admin")
    open_breakers = await state_store.list_open_mcp_breakers()
    return [_mcp_server_record(item, open_breakers) for item in await list_mcp_servers(session, get_settings())]


@router.post("/control-plane/mcp-servers", response_model=McpServerRecord)
async def post_control_plane_mcp_server(
    payload: McpServerCreateRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "admin")
    server = await upsert_mcp_server(session, payload.model_dump(), get_settings())
    await persist_governance_event(
        session,
        tenant_id=auth_context.tenant_id or "default",
        user_id=_actor(auth_context),
        event_type="mcp_server.upserted",
        decision="recorded",
        reason=f"MCP server {server['mcp_server_id']} upserted.",
        details={
            "mcp_server_id": server["mcp_server_id"],
            "transport": server["transport"],
            "trust_tier": server["trust_tier"],
            "is_external_network": server["is_external_network"],
            "source": "api",
        },
    )
    open_breakers = await state_store.list_open_mcp_breakers()
    return _mcp_server_record(server, open_breakers)


async def _set_mcp_breaker(
    *,
    mcp_server_id: str,
    open_breaker: bool,
    reason: str,
    ttl_seconds: int,
    actor: str,
    tenant_id: str,
    source: str,
    session: AsyncSession,
    state_store: RunStateStore,
) -> McpBreakerRecord:
    server_map = await get_mcp_server_map(session, get_settings())
    if mcp_server_id not in server_map:
        raise HTTPException(status_code=404, detail="MCP server not found.")
    if open_breaker:
        await state_store.open_mcp_breaker(mcp_server_id, reason=reason, ttl_seconds=ttl_seconds)
    else:
        await state_store.close_mcp_breaker(mcp_server_id)
    await persist_governance_event(
        session,
        tenant_id=tenant_id,
        user_id=actor,
        event_type="mcp_breaker.opened" if open_breaker else "mcp_breaker.closed",
        decision="tripped" if open_breaker else "reset",
        reason=reason,
        details={"mcp_server_id": mcp_server_id, "ttl_seconds": ttl_seconds, "source": source},
    )
    info = (await state_store.get_open_mcp_breakers([mcp_server_id])).get(mcp_server_id, {})
    return McpBreakerRecord(
        mcp_server_id=mcp_server_id,
        status="open" if open_breaker else "closed",
        is_open=open_breaker,
        reason=reason,
        opened_at=str(info.get("opened_at", "")),
        ttl_seconds=ttl_seconds,
    )


@router.post("/control-plane/mcp-servers/{mcp_server_id}/breaker/open", response_model=McpBreakerRecord)
async def post_open_mcp_breaker(
    mcp_server_id: str,
    payload: ToolBreakerActionRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "admin")
    settings = get_settings()
    return await _set_mcp_breaker(
        mcp_server_id=mcp_server_id,
        open_breaker=True,
        reason=payload.reason if payload is not None else "Manual MCP circuit breaker trip by admin",
        ttl_seconds=payload.ttl_seconds if payload is not None else settings.tool_breaker_ttl_seconds,
        actor=_actor(auth_context),
        tenant_id=auth_context.tenant_id or "default",
        source="api",
        session=session,
        state_store=state_store,
    )


@router.post("/control-plane/mcp-servers/{mcp_server_id}/breaker/close", response_model=McpBreakerRecord)
async def post_close_mcp_breaker(
    mcp_server_id: str,
    payload: ToolBreakerActionRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "admin")
    return await _set_mcp_breaker(
        mcp_server_id=mcp_server_id,
        open_breaker=False,
        reason=payload.reason if payload is not None else "Manual MCP circuit breaker reset by admin",
        ttl_seconds=0,
        actor=_actor(auth_context),
        tenant_id=auth_context.tenant_id or "default",
        source="api",
        session=session,
        state_store=state_store,
    )


@router.post("/control-plane/tools/{tool_name}/validate-arguments", response_model=ToolArgumentValidationResponse)
async def post_validate_tool_arguments(
    tool_name: str,
    payload: ToolArgumentValidationRequest,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
):
    require_role(auth_context, "viewer", "operator", "admin")
    settings = get_settings()
    tool = next((item for item in await list_tool_definitions(session) if item["tool_name"] == tool_name), None)
    if tool is None:
        raise HTTPException(status_code=404, detail="Tool not found.")
    result = validate_tool_arguments(
        tool_name,
        payload.arguments,
        tool,
        max_depth=settings.mcp_tool_arguments_max_depth,
        max_bytes=settings.mcp_tool_arguments_max_bytes,
    )
    sanitized, redacted = sanitize_tool_arguments(
        payload.arguments,
        sensitive_fields=list((tool.get("metadata") or {}).get("sensitive_fields") or []),
        allow_pii=payload.allow_pii,
        max_depth=settings.mcp_tool_arguments_max_depth,
        tool_name=tool_name,
    )
    return ToolArgumentValidationResponse(
        tool_name=tool_name,
        mcp_server_id=resolve_tool_mcp_server(tool),
        valid=result.valid,
        errors=result.errors,
        injection_flags=result.injection_flags,
        sanitized_arguments=sanitized,
        redacted_fields=redacted,
    )


@router.get("/control-plane/breakers", response_model=list[ToolBreakerRecord])
async def get_control_plane_breakers(
    auth_context: AuthContext = Depends(get_auth_context),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "viewer", "operator", "admin")
    open_map = await state_store.list_open_breakers()
    return [
        ToolBreakerRecord(
            tool_name=name,
            status=str(info.get("status", "open")),
            is_open=str(info.get("status", "open")) == "open",
            reason=str(info.get("reason", "")),
            opened_at=str(info.get("opened_at", "")),
            ttl_seconds=int(info.get("ttl_seconds", 1800)),
            failure_count=int(info.get("failure_count", 0)),
        )
        for name, info in sorted(open_map.items())
    ]


@router.post("/control-plane/tools/{tool_name}/breaker/open", response_model=ToolBreakerRecord)
async def post_open_tool_breaker(
    tool_name: str,
    payload: ToolBreakerActionRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "admin")
    settings = get_settings()
    reason = payload.reason if payload is not None else "Manual circuit breaker trip by admin"
    ttl_seconds = payload.ttl_seconds if payload is not None else settings.tool_breaker_ttl_seconds
    await state_store.open_breaker(tool_name, reason=reason, ttl_seconds=ttl_seconds)
    await persist_governance_event(
        session,
        tenant_id=auth_context.tenant_id or "default",
        user_id=_actor(auth_context),
        event_type="tool_breaker.opened",
        decision="tripped",
        reason=reason,
        details={"tool_name": tool_name, "ttl_seconds": ttl_seconds, "source": "api"},
    )
    open_map = await state_store.get_open_breakers([tool_name])
    info = open_map.get(tool_name, {})
    return ToolBreakerRecord(
        tool_name=tool_name,
        status="open",
        is_open=True,
        reason=reason,
        opened_at=str(info.get("opened_at", "")),
        ttl_seconds=ttl_seconds,
        failure_count=int(info.get("failure_count", 0)),
    )


@router.post("/control-plane/tools/{tool_name}/breaker/close", response_model=ToolBreakerRecord)
async def post_close_tool_breaker(
    tool_name: str,
    payload: ToolBreakerActionRequest | None = None,
    auth_context: AuthContext = Depends(get_auth_context),
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    require_role(auth_context, "admin")
    reason = payload.reason if payload is not None else "Manual circuit breaker reset by admin"
    await state_store.close_breaker(tool_name)
    await persist_governance_event(
        session,
        tenant_id=auth_context.tenant_id or "default",
        user_id=_actor(auth_context),
        event_type="tool_breaker.closed",
        decision="reset",
        reason=reason,
        details={"tool_name": tool_name, "source": "api"},
    )
    return ToolBreakerRecord(
        tool_name=tool_name,
        status="closed",
        is_open=False,
        reason=reason,
        opened_at="",
        ttl_seconds=0,
        failure_count=0,
    )


# v1.6.5 D5: /tenants and /tenants/{tenant_id}/api-keys moved to app/api/routers/tenants.py (router split rule).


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


# v1.6.6 D4a: /approvals* moved to app/api/routers/approvals.py.


# v1.6.6 D4a: /runs and /runs/{run_id}* moved to app/api/routers/runs.py.


# v1.6.6 D4a: /worker/dlq* moved to app/api/routers/worker.py.


# v1.5.8: GET /v1/evaluations moved to app/api/routers/evaluations.py (router split rule).


# v1.6.5 D5: /incidents and /runs/{run_id}/incidents moved to app/api/routers/incidents.py.


# v1.6.5 D5: /governance/events and /governance/summary moved to app/api/routers/governance.py.
