from __future__ import annotations

import json
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.services.audit_log import (
    dashboard_summary,
    list_incidents,
    list_runs,
    persist_governance_event,
)
from app.schemas.control_plane import McpServerCreateRequest
from app.services.mcp_gateway import (
    get_mcp_server_map,
    list_mcp_servers,
    upsert_mcp_server,
)
from app.services.control_plane import (
    create_tool_definition,
    create_workflow_definition,
    execution_plan_step_summaries,
    latest_execution_plans,
    list_tool_definitions,
    list_workflow_definitions,
)
from app.services.finops import (
    format_decimal_plain,
)
from app.services.run_state import RunStateStore
from app.services.access.principal import Principal
from app.ui.security import (
    actor_for,
    csrf_protect,
    dashboard_principal,
    install_template_globals,
    needs,
    scoped_tenant,
)


async def dashboard_auth(principal: Principal = Depends(dashboard_principal)) -> Principal:
    """v1.6.1: kept under its old name for the routers that import it; the identity logic lives in
    ``app.ui.security.dashboard_principal`` (HTTP Basic Auth was removed, plan D9 / Q1)."""
    return principal


router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])
templates = Jinja2Templates(directory="app/ui/templates")


def _json_pretty(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


templates.env.filters["json_pretty"] = _json_pretty
templates.env.filters["decimal_plain"] = format_decimal_plain
install_template_globals(templates)


@router.get("/", include_in_schema=False, dependencies=needs("dashboard.view"))
async def root():
    return HTMLResponse(
        '<meta http-equiv="refresh" content="0; url=/dashboard">'
        '<a href="/dashboard">Dashboard</a>'
    )


@router.get("/favicon.ico", include_in_schema=False, dependencies=needs("dashboard.view"))
async def favicon():
    return HTMLResponse("", status_code=204)


@router.get("/dashboard", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="overview"))
async def dashboard(request: Request, session: AsyncSession = Depends(get_session)):
    own_tenant = await scoped_tenant(request, session, None)
    summary = await dashboard_summary(session, tenant_id=own_tenant)
    runs = await list_runs(session, tenant_id=own_tenant, limit=8)
    incidents = await list_incidents(session, tenant_id=own_tenant, limit=5)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "summary": summary,
            "runs": runs,
            "incidents": incidents,
            "active": "dashboard",
        },
    )


@router.get("/dashboard/control-plane", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="control_plane"))
async def dashboard_control_plane(
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    workflows = await list_workflow_definitions(session)
    tools = await list_tool_definitions(session)
    plans = await latest_execution_plans(session, limit=25)
    step_summaries = await execution_plan_step_summaries(session, [plan.run_id for plan in plans])
    open_breakers = await state_store.list_open_breakers()
    mcp_servers = await list_mcp_servers(session, get_settings())
    open_mcp_breakers = await state_store.list_open_mcp_breakers()
    return templates.TemplateResponse(
        request,
        "control_plane.html",
        {
            "mcp_servers": mcp_servers,
            "open_mcp_breakers": open_mcp_breakers,
            "control_plane_error": str(request.query_params.get("error", ""))[:300],
            "workflows": workflows,
            "tools": tools,
            "plans": plans,
            "step_summaries": step_summaries,
            "open_breakers": open_breakers,
            "active": "control-plane",
        },
    )


@router.post("/dashboard/control-plane/workflows", response_class=HTMLResponse, dependencies=needs("control_plane.manage", view="control_plane"))
async def dashboard_control_plane_workflow_upsert(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    workflow_id = str(form.get("workflow_id", "")).strip() or "custom-workflow"
    version = str(form.get("version", "1.0")).strip() or "1.0"
    task_type = str(form.get("task_type", "analysis")).strip() or "analysis"
    if task_type not in {"code_fix", "analysis", "data_query", "workflow", "other"}:
        task_type = "other"
    display_name = str(form.get("display_name", "")).strip() or workflow_id
    status = str(form.get("status", "active")).strip() or "active"
    raw_steps = str(form.get("steps", "policy_check,tool_execution,evaluation"))
    steps = [s.strip() for s in raw_steps.split(",") if s.strip()] or [
        "policy_check",
        "tool_execution",
        "evaluation",
    ]
    await create_workflow_definition(
        session,
        workflow_id=workflow_id,
        version=version,
        task_type=task_type,
        display_name=display_name,
        status=status,
        definition={"steps": steps},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/tools", response_class=HTMLResponse, dependencies=needs("control_plane.manage", view="control_plane"))
async def dashboard_control_plane_tool_upsert(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    tool_name = str(form.get("tool_name", "")).strip() or "custom_tool"
    display_name = str(form.get("display_name", "")).strip() or tool_name
    status = str(form.get("status", "active")).strip() or "active"
    raw_task_types = str(form.get("task_types", "analysis"))
    task_types = [t.strip() for t in raw_task_types.split(",") if t.strip()] or ["analysis"]
    risk_level = str(form.get("risk_level", "low")).strip() or "low"
    requires_approval = str(form.get("requires_approval", "")).lower() in {"on", "true", "1", "yes"}
    quota_str = str(form.get("quota_per_minute", "")).strip()
    metadata: dict[str, object] = {"source": "dashboard"}
    mcp_server_id = str(form.get("mcp_server_id", "")).strip()
    if mcp_server_id:
        metadata["mcp_server_id"] = mcp_server_id
    required_args = [a.strip() for a in str(form.get("required_args", "")).split(",") if a.strip()]
    sensitive_args = [a.strip() for a in str(form.get("sensitive_args", "")).split(",") if a.strip()]
    if required_args or sensitive_args:
        metadata["input_schema"] = {
            "type": "object",
            "required": required_args,
            "properties": {name: {"type": "string", "maxLength": 4096} for name in dict.fromkeys(required_args + sensitive_args)},
            "additionalProperties": True,
        }
    if sensitive_args:
        metadata["sensitive_fields"] = sensitive_args
    if quota_str:
        try:
            q_val = int(quota_str)
            if q_val > 0:
                metadata["quota_per_minute"] = q_val
        except ValueError:
            pass
    try:
        await create_tool_definition(
            session,
            tool_name=tool_name,
            display_name=display_name,
            status=status,
            task_types=task_types,
            requires_approval=requires_approval,
            risk_level=risk_level,
            metadata=metadata,
        )
    except ValueError as exc:
        return RedirectResponse(f"/dashboard/control-plane?error={quote(str(exc))}", status_code=303)
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/mcp-servers", response_class=HTMLResponse, dependencies=needs("control_plane.manage", view="control_plane"))
async def dashboard_control_plane_mcp_server_upsert(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    raw_quota = str(form.get("quota_per_minute", "60")).strip() or "60"
    allowed_tenants = [t.strip() for t in str(form.get("allowed_tenants", "")).split(",") if t.strip()]
    try:
        payload = McpServerCreateRequest(
            mcp_server_id=str(form.get("mcp_server_id", "")).strip(),
            display_name=str(form.get("display_name", "")).strip(),
            transport=str(form.get("transport", "stdio")).strip() or "stdio",
            endpoint=str(form.get("endpoint", "local://stdio")).strip() or "local://stdio",
            trust_tier=str(form.get("trust_tier", "verified")).strip() or "verified",
            status=str(form.get("status", "active")).strip() or "active",
            requires_approval=str(form.get("requires_approval", "")).lower() in {"on", "true", "1", "yes"},
            risk_level=str(form.get("risk_level", "low")).strip() or "low",
            quota_per_minute=int(raw_quota),
            allowed_tenants=allowed_tenants,
            metadata={"source": "dashboard"},
        )
    except (ValueError, ValidationError) as exc:
        message = str(exc).splitlines()[0] if str(exc) else "Invalid MCP server payload."
        return RedirectResponse(f"/dashboard/control-plane?error={quote(message)}", status_code=303)
    server = await upsert_mcp_server(session, payload.model_dump(), get_settings())
    await persist_governance_event(
        session,
        tenant_id="default",
        user_id=actor_for(request, "dashboard-admin"),
        event_type="mcp_server.upserted",
        decision="recorded",
        reason=f"MCP server {server['mcp_server_id']} upserted from Control Plane Dashboard.",
        details={"mcp_server_id": server["mcp_server_id"], "trust_tier": server["trust_tier"], "source": "dashboard"},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/mcp-servers/{mcp_server_id}/breaker/open", response_class=HTMLResponse, dependencies=needs("breakers.manage", view="control_plane"))
async def dashboard_control_plane_mcp_breaker_open(
    mcp_server_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    reason = str(form.get("reason", "")).strip() or "Manual MCP circuit breaker trip from Control Plane Dashboard"
    server_map = await get_mcp_server_map(session, get_settings())
    if mcp_server_id not in server_map:
        return RedirectResponse(f"/dashboard/control-plane?error={quote('MCP server not found.')}", status_code=303)
    await state_store.open_mcp_breaker(mcp_server_id, reason=reason, ttl_seconds=get_settings().tool_breaker_ttl_seconds)
    await persist_governance_event(
        session,
        tenant_id="default",
        user_id=actor_for(request, "dashboard-admin"),
        event_type="mcp_breaker.opened",
        decision="tripped",
        reason=reason,
        details={"mcp_server_id": mcp_server_id, "source": "dashboard"},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/mcp-servers/{mcp_server_id}/breaker/close", response_class=HTMLResponse, dependencies=needs("breakers.manage", view="control_plane"))
async def dashboard_control_plane_mcp_breaker_close(
    mcp_server_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    reason = str(form.get("reason", "")).strip() or "Manual MCP circuit breaker reset from Control Plane Dashboard"
    await state_store.close_mcp_breaker(mcp_server_id)
    await persist_governance_event(
        session,
        tenant_id="default",
        user_id=actor_for(request, "dashboard-admin"),
        event_type="mcp_breaker.closed",
        decision="reset",
        reason=reason,
        details={"mcp_server_id": mcp_server_id, "source": "dashboard"},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/tools/{tool_name}/breaker/open", response_class=HTMLResponse, dependencies=needs("breakers.manage", view="control_plane"))
async def dashboard_control_plane_breaker_open(
    tool_name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    reason = str(form.get("reason", "Manual circuit breaker trip from Control Plane Dashboard")).strip() or "Manual circuit breaker trip"
    settings = get_settings()
    await state_store.open_breaker(
        tool_name,
        reason=reason,
        ttl_seconds=settings.tool_breaker_ttl_seconds,
    )
    await persist_governance_event(
        session,
        tenant_id="default",
        user_id=actor_for(request, "dashboard-admin"),
        event_type="tool_breaker.opened",
        decision="tripped",
        reason=reason,
        details={"tool_name": tool_name, "source": "dashboard"},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)


@router.post("/dashboard/control-plane/tools/{tool_name}/breaker/close", response_class=HTMLResponse, dependencies=needs("breakers.manage", view="control_plane"))
async def dashboard_control_plane_breaker_close(
    tool_name: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    reason = str(form.get("reason", "Manual circuit breaker reset from Control Plane Dashboard")).strip() or "Manual circuit breaker reset"
    await state_store.close_breaker(tool_name)
    await persist_governance_event(
        session,
        tenant_id="default",
        user_id=actor_for(request, "dashboard-admin"),
        event_type="tool_breaker.closed",
        decision="reset",
        reason=reason,
        details={"tool_name": tool_name, "source": "dashboard"},
    )
    return RedirectResponse("/dashboard/control-plane", status_code=303)
