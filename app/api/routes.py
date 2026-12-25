
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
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
from app.services.auth import (
    AuthContext,
    get_auth_context,
    require_role,
)
from app.services.audit_log import (
    persist_governance_event,
)
from app.services.mcp_gateway import (
    get_mcp_server_map,
    list_mcp_servers,
    resolve_tool_mcp_server,
    sanitize_tool_arguments,
    upsert_mcp_server,
    validate_tool_arguments,
)
from app.services.run_state import RunStateStore
from app.services.control_plane import (
    create_tool_definition,
    create_workflow_definition,
    list_tool_definitions,
    list_workflow_definitions,
    tool_to_dict,
    workflow_to_dict,
)
from app.api.common import _actor

router = APIRouter(prefix="/v1", tags=["agent"])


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


# v1.6.7 D38: /agent/submit and /agent/submit-with-details moved to app/api/routers/submit.py.


# v1.6.6 D4a: /approvals* moved to app/api/routers/approvals.py.


# v1.6.6 D4a: /runs and /runs/{run_id}* moved to app/api/routers/runs.py.


# v1.6.6 D4a: /worker/dlq* moved to app/api/routers/worker.py.


# v1.5.8: GET /v1/evaluations moved to app/api/routers/evaluations.py (router split rule).


# v1.6.5 D5: /incidents and /runs/{run_id}/incidents moved to app/api/routers/incidents.py.


# v1.6.5 D5: /governance/events and /governance/summary moved to app/api/routers/governance.py.
