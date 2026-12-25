"""Dashboard playground (moved from ``app/ui/routes.py`` in v1.6.7 D38, router split rule; paths are unchanged)."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_control_plane_planner,
    get_event_publisher,
    get_orchestrator,
    get_state_store,
)
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.services.events import EventPublisher
from app.schemas.agent import AgentConstraints, AgentRequest
from app.services.audit_log import (
    get_run,
    get_tenant,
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
from app.services.run_state import RunStateStore
from app.ui.routes import dashboard_auth, templates
from app.ui.security import (
    actor_for,
    csrf_protect,
    needs,
    scoped_tenant,
)
from app.workers.producer import make_event

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])


async def _attach_execution_plan(
    session: AsyncSession,
    *,
    planner: ControlPlanePlanner,
    agent_request: AgentRequest,
    result: OrchestrationResult,
) -> None:
    plan = planner.plan(
        request=agent_request,
        run_id=result.response.run_id,
        policy_snapshot=dict(result.evaluation_summary.get("policy", {})),
        trace_id=str(agent_request.metadata.get("trace_id", "")),
        workflows=await list_workflow_definitions(session),
        tools=await list_tool_definitions(session),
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


@router.get("/dashboard/playground", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="playground"))
async def playground(request: Request):
    return templates.TemplateResponse(
        request,
        "playground.html",
        {
            "active": "playground",
            "submitted": False,
            "error": "",
            "result": None,
        },
    )


@router.post("/dashboard/playground", response_class=HTMLResponse, dependencies=needs("runs.submit", view="playground"))
async def submit_playground(
    request: Request,
    session: AsyncSession = Depends(get_session),
    orchestrator: AgentOrchestrator = Depends(get_orchestrator),
    planner: ControlPlanePlanner = Depends(get_control_plane_planner),
    state_store: RunStateStore = Depends(get_state_store),
    event_publisher: EventPublisher = Depends(get_event_publisher),
):
    form = await request.form()
    allowed_tools = [
        tool.strip()
        for tool in str(form.get("allowed_tools", "")).split(",")
        if tool.strip()
    ]
    try:
        raw_tool_args = str(form.get("tool_arguments", "") or "").strip()
        parsed_tool_args: dict = {}
        if raw_tool_args:
            try:
                parsed_tool_args = json.loads(raw_tool_args)
            except json.JSONDecodeError as exc:
                raise ValueError(f"tool_arguments must be valid JSON: {exc.msg}") from exc
            if not isinstance(parsed_tool_args, dict) or not all(isinstance(v, dict) for v in parsed_tool_args.values()):
                raise ValueError("tool_arguments must be a JSON object mapping tool_name to an argument object.")
        playground_tenant = await scoped_tenant(request, session, str(form.get("tenant_id", "")), permission="runs.submit")
        agent_request = AgentRequest(
            tool_arguments=parsed_tool_args,
            tenant_id=playground_tenant or "default",
            user_id=str(form.get("user_id", "demo-user")),
            task_type=str(form.get("task_type", "analysis")),
            prompt=str(form.get("prompt", "")),
            goal=str(form.get("goal", "")),
            allowed_tools=allowed_tools,
            constraints=AgentConstraints(
                no_external_network=form.get("no_external_network") == "on",
                requires_human_approval=form.get("requires_human_approval") == "on",
                max_tool_calls=int(str(form.get("max_tool_calls", "8"))),
                allow_destructive_actions=form.get("allow_destructive_actions") == "on",
                allow_pii_access=form.get("allow_pii_access") == "on",
            ),
            metadata={
                "source": "dashboard_playground",
                "trace_id": str(getattr(request.state, "trace_id", "")),
                **(
                    {"provider": str(form.get("provider")).strip()}
                    if str(form.get("provider", "")).strip()
                    else {}
                ),
                **(
                    {"model_name": str(form.get("model_name")).strip()}
                    if str(form.get("model_name", "")).strip()
                    else {}
                ),
                **(
                    {"pricing_mode": str(form.get("pricing_mode")).strip()}
                    if str(form.get("pricing_mode", "")).strip()
                    else {}
                ),
                **(
                    {"project_id": str(form.get("project_id")).strip()}
                    if str(form.get("project_id", "")).strip()
                    else {}
                ),
                **(
                    {"cost_center": str(form.get("cost_center")).strip()}
                    if str(form.get("cost_center", "")).strip()
                    else {}
                ),
                **(
                    {"org_id": str(form.get("org_id")).strip()}
                    if str(form.get("org_id", "")).strip()
                    else {}
                ),
            },
        )
        settings = get_settings()
        tenant_row = await get_tenant(session, agent_request.tenant_id or "default")
        req_limit = tenant_row.request_limit_per_minute if tenant_row else None
        hr_limit = tenant_row.high_risk_limit_per_hour if tenant_row else None
        if settings.quota_enabled:
            q_res = await check_request_quota(
                state_store,
                settings=settings,
                tenant_id=agent_request.tenant_id or "default",
                limit=req_limit,
            )
            if not q_res.allowed:
                await persist_governance_event(
                    session,
                    tenant_id=agent_request.tenant_id or "default",
                    user_id=agent_request.user_id,
                    event_type="request_quota_exceeded",
                    decision="blocked",
                    reason="Tenant request quota exceeded.",
                    limit_value=q_res.limit,
                    used=q_res.used,
                    remaining=q_res.remaining,
                    details={"bucket": q_res.bucket, "source": "playground"},
                )
                return templates.TemplateResponse(
                    request,
                    "playground.html",
                    {
                        "active": "playground",
                        "submitted": False,
                        "error": "tenant_request_quota_exceeded: Tenant request quota exceeded.",
                        "result": None,
                        "form": form,
                    },
                )
            u_res = await check_user_request_quota(
                state_store,
                settings=settings,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
            )
            if not u_res.allowed:
                await persist_governance_event(
                    session,
                    tenant_id=agent_request.tenant_id or "default",
                    user_id=agent_request.user_id,
                    event_type="user_request_quota_exceeded",
                    decision="blocked",
                    reason="User request quota exceeded.",
                    limit_value=u_res.limit,
                    used=u_res.used,
                    remaining=u_res.remaining,
                    details={"bucket": u_res.bucket, "source": "playground"},
                )
                return templates.TemplateResponse(
                    request,
                    "playground.html",
                    {
                        "active": "playground",
                        "submitted": False,
                        "error": "user_request_quota_exceeded: User request quota exceeded.",
                        "result": None,
                        "form": form,
                    },
                )
            tool_limits: dict[str, int] = {}
            for item in await list_tool_definitions(session):
                raw_q = (item.get("metadata") or {}).get("quota_per_minute")
                if raw_q is not None:
                    try:
                        if int(raw_q) > 0:
                            tool_limits[str(item["tool_name"])] = int(raw_q)
                    except (TypeError, ValueError):
                        pass
            t_allowed, blocked_tool, t_res = await check_tool_quotas(
                state_store,
                settings=settings,
                tenant_id=agent_request.tenant_id or "default",
                user_id=agent_request.user_id,
                allowed_tools=agent_request.allowed_tools,
                tool_limits=tool_limits,
            )
            if not t_allowed and t_res is not None:
                await persist_governance_event(
                    session,
                    tenant_id=agent_request.tenant_id or "default",
                    user_id=agent_request.user_id,
                    event_type="tool_quota_exceeded",
                    decision="blocked",
                    reason=f"Tool call quota exceeded for {blocked_tool}.",
                    limit_value=t_res.limit,
                    used=t_res.used,
                    remaining=t_res.remaining,
                    details={"bucket": t_res.bucket, "tool_name": blocked_tool, "source": "playground"},
                )
                return templates.TemplateResponse(
                    request,
                    "playground.html",
                    {
                        "active": "playground",
                        "submitted": False,
                        "error": f"tool_quota_exceeded: Tool call quota exceeded for {blocked_tool}.",
                        "result": None,
                        "form": form,
                    },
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
                details={
                    "bucket": mcp_quota.bucket,
                    "mcp_server_id": mcp_result.quota_error["mcp_server_id"],
                    "source": "playground",
                },
            )
            return templates.TemplateResponse(
                request,
                "playground.html",
                {
                    "active": "playground",
                    "submitted": False,
                    "error": f"mcp_server_quota_exceeded: {mcp_result.quota_error['message']}",
                    "result": None,
                    "form": form,
                },
            )
        agent_request = mcp_result.sanitized_request
        disabled_tools = list((await state_store.get_open_breakers(agent_request.allowed_tools)).keys())
        result = orchestrator.submit(agent_request, disabled_tools=disabled_tools, mcp_context=mcp_result.context)
        if settings.quota_enabled:
            hr_res = await check_high_risk_quota(
                state_store,
                settings=settings,
                request=agent_request,
                risk_score=result.response.risk_score,
                limit=hr_limit,
            )
            if hr_res is not None and not hr_res.allowed:
                result.response.status = "awaiting_approval"
                result.response.decision_reason = "Tenant high-risk quota exceeded."
                if "tenant_high_risk_quota_exceeded" not in result.response.policy_flags:
                    result.response.policy_flags.append("tenant_high_risk_quota_exceeded")
                result.evaluation_summary["run_state"] = {"status": "awaiting_approval"}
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
                    limit_value=hr_res.limit,
                    used=hr_res.used,
                    remaining=hr_res.remaining,
                    details={"bucket": hr_res.bucket, "source": "playground"},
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
                resume_cursor="worker_queue" if run.status == "queued" else "approval_queue",
                created_by=actor_for(request, "dashboard"),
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
        error = ""
    except (ValueError, ValidationError) as exc:
        agent_request = None
        result = None
        error = str(exc)

    return templates.TemplateResponse(
        request,
        "playground.html",
        {
            "active": "playground",
            "submitted": result is not None,
            "error": error,
            "result": result,
            "form": form,
        },
    )
