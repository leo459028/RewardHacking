"""Dashboard: FinOps (cost views, token leases, adjustments, violations, budget policies, pricing catalog and import).

v1.6.4: moved here from ``app/ui/routes.py`` without changing paths or responses (Router Split Rule), because D5 adds
range errors to the budget form.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_state_store
from app.infra.postgres import get_session
from app.services.audit_log import get_run_tenant
from app.services.finops import (
    FinOpsValueOutOfRange,
    acknowledge_budget_violation,
    create_budget_policy,
    create_cost_adjustment,
    disable_budget_policy,
    disable_pricing_item,
    export_tenant_cost_ledger,
    get_budget_policy,
    get_budget_violation,
    get_pricing_item,
    list_budget_policies,
    list_budget_violations,
    list_pricing_items,
    list_tenant_token_leases,
    release_run_budget_lease,
    render_cost_ledger_csv,
    resolve_budget_violation,
    tenant_cost_summary,
    update_pricing_item,
)
from app.models.finops import PricingChangeLog, PricingImportBatch, PricingSourceDocument
from app.schemas.finops import (
    BudgetPolicyCreateRequest,
    CostAdjustmentCreateRequest,
    PricingCatalogUpdateRequest,
)
from app.services.finops.leases import apply_lease_effects
from app.services.finops.pricing import _price_visible_to
from app.services.pricing_import import apply_pricing_seed, dry_run_pricing_seed, load_pricing_seed
from app.services.run_state import RunStateStore
from app.services.run_transitions import lock_run
from app.ui.security import (
    actor_for,
    csrf_protect,
    ensure_permission,
    ensure_tenant_access,
    needs,
    principal_of,
    scoped_tenant,
)
from app.ui.routers.runs import refusal_page
from app.ui.routes import dashboard_auth, templates

router = APIRouter(tags=["dashboard"], dependencies=[Depends(dashboard_auth), Depends(csrf_protect)])

# v1.6.4 D5: the only error codes the budget and pricing forms echo back from the query string.
FORM_ERRORS = {"amount_out_of_range", "unit_price_out_of_range"}


def _form_error(error: str | None) -> str:
    return error if error in FORM_ERRORS else ""


@router.get("/dashboard/costs", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="costs"))
async def dashboard_costs(
    request: Request,
    tenant_id: str | None = None,
    project_id: str | None = None,
    cost_center: str | None = None,
    resolution_status: str | None = None,
    mcp_server_id: str | None = None,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    selected_tenant = await scoped_tenant(request, session, tenant_id) or "default"
    summary = await tenant_cost_summary(
        session,
        tenant_id=selected_tenant,
        project_id=project_id or None,
        cost_center=cost_center or None,
        mcp_server_id=mcp_server_id or None,
    )
    leases = await list_tenant_token_leases(session, state_store, tenant_id=selected_tenant)
    # v1.6.6 D5b: the rule of the API price lists; platform users see the whole catalog, whichever tenant they selected.
    price_tenant = None if principal_of(request).is_platform else selected_tenant
    pricing = [item for item in await list_pricing_items(session) if _price_visible_to(item, price_tenant)]
    violations = await list_budget_violations(
        session,
        tenant_id=selected_tenant,
        resolution_status=resolution_status or None,
        limit=25,
    )
    budgets = await list_budget_policies(session, tenant_id=selected_tenant)
    return templates.TemplateResponse(
        request,
        "costs.html",
        {
            "summary": summary,
            "leases": leases,
            "pricing": pricing,
            "violations": violations,
            "budgets": budgets,
            "tenant_id": selected_tenant,
            "project_id": project_id or "",
            "cost_center": cost_center or "",
            "mcp_server_id": mcp_server_id or "",
            "resolution_status": resolution_status or "",
            "active": "costs",
        },
    )


@router.post("/dashboard/costs/leases/{run_id}/release", response_class=HTMLResponse, dependencies=needs("finops.manage"))
async def dashboard_costs_lease_release(
    run_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    state_store: RunStateStore = Depends(get_state_store),
):
    form = await request.form()
    tenant_id = await scoped_tenant(request, session, str(form.get("tenant_id", "")), permission="finops.manage") or "default"
    reason = str(form.get("reason", "Manual lease release from Costs Dashboard")).strip() or "Manual lease release"
    run_tenant = await get_run_tenant(session, run_id)
    run = None
    if run_tenant is not None:
        await ensure_tenant_access(request, session, run_tenant, permission="finops.manage")
        run = await lock_run(session, run_id)  # v1.6.7 D35: the release works on the row as it is now
        if run is not None and run.status == "running":
            return refusal_page("run_currently_running", run.status, "/dashboard/costs")
    released = await release_run_budget_lease(
        session,
        None,
        run_id=run_id,
        tenant_id=run.tenant_id if run is not None else tenant_id,
        reason=reason,
        actor=actor_for(request, "dashboard-finops-admin"),
        record_governance_event=True,
    )
    await session.commit()
    await apply_lease_effects(session, state_store)
    eff_tenant = released.tenant_id if released is not None else tenant_id
    return RedirectResponse(f"/dashboard/costs?tenant_id={eff_tenant}", status_code=303)


@router.get("/dashboard/costs/export", dependencies=needs("finops.export", view="costs"))
async def dashboard_costs_export(
    request: Request,
    tenant_id: str = "default",
    format: str = Query(default="csv", pattern="^(json|csv)$"),
    project_id: str | None = None,
    cost_center: str | None = None,
    cost_type: str | None = None,
    provider: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    settled_only: bool = False,
    mcp_server_id: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    selected_tenant = await scoped_tenant(request, session, tenant_id, permission="finops.export") or "default"
    export_data = await export_tenant_cost_ledger(
        session,
        tenant_id=selected_tenant,
        project_id=project_id or None,
        cost_center=cost_center or None,
        cost_type=cost_type or None,
        provider=provider or None,
        start_date=start_date or None,
        end_date=end_date or None,
        settled_only=settled_only,
        export_format=format,
        mcp_server_id=mcp_server_id or None,
    )
    if format == "csv":
        csv_text = render_cost_ledger_csv(export_data)
        safe_tenant = re.sub(r"[^A-Za-z0-9._-]", "_", selected_tenant)
        headers = {
            "Content-Disposition": f'attachment; filename="finops_ledger_{safe_tenant}.csv"',
        }
        if export_data.truncated:
            headers["X-Export-Truncated"] = "true"
        return Response(content=csv_text, media_type="text/csv; charset=utf-8", headers=headers)
    return export_data


@router.post("/dashboard/costs/adjustments", response_class=HTMLResponse, dependencies=needs("finops.manage"))
async def dashboard_costs_adjustment_create(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    tenant_id = await scoped_tenant(request, session, str(form.get("tenant_id", "")), permission="finops.manage") or "default"
    amount_str = str(form.get("amount", "0")).strip() or "0"
    currency_str = str(form.get("currency", "USD")).strip().upper() or "USD"
    tax_rate_str = str(form.get("tax_rate", "")).strip()
    fx_rate_str = str(form.get("fx_rate", "")).strip()
    payload = CostAdjustmentCreateRequest(
        tenant_id=tenant_id,
        org_id=str(form.get("org_id", "")).strip(),
        project_id=str(form.get("project_id", "")).strip(),
        cost_center=str(form.get("cost_center", "")).strip(),
        environment=str(form.get("environment", "prod")).strip() or "prod",
        run_id=str(form.get("run_id", "")).strip(),
        provider=str(form.get("provider", "internal")).strip() or "internal",
        model_name=str(form.get("model_name", "")).strip(),
        amount=amount_str,
        currency=currency_str,
        tax_rate=tax_rate_str if tax_rate_str else None,
        fx_rate=fx_rate_str if fx_rate_str else None,
        provider_invoice_id=str(form.get("provider_invoice_id", "")).strip(),
        reverses_cost_id=str(form.get("reverses_cost_id", "")).strip() or None,
        reason=str(form.get("reason", "Manual adjustment from dashboard")).strip()
        or "Manual adjustment from dashboard",
        created_by=actor_for(request, "dashboard-finops-admin"),
    )
    await create_cost_adjustment(session, payload, actor=actor_for(request, "dashboard-finops-admin"))
    return RedirectResponse(f"/dashboard/costs?tenant_id={tenant_id}", status_code=303)


@router.post("/dashboard/costs/violations/{violation_id}/acknowledge", response_class=HTMLResponse, dependencies=needs("finops.acknowledge"))
async def dashboard_acknowledge_violation(
    request: Request,
    violation_id: str,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    violation = await get_budget_violation(session, violation_id)
    if violation is not None:
        await ensure_tenant_access(request, session, violation.tenant_id, permission="finops.acknowledge")
    notes = str(form.get("notes", "Acknowledged from dashboard"))
    resolved_by = actor_for(request, str(form.get("resolved_by", "dashboard-operator")))
    await acknowledge_budget_violation(
        session,
        violation_id,
        resolved_by=resolved_by,
        notes=notes,
    )
    return RedirectResponse("/dashboard/costs", status_code=303)


@router.post("/dashboard/costs/violations/{violation_id}/resolve", response_class=HTMLResponse, dependencies=needs("finops.manage"))
async def dashboard_resolve_violation(
    request: Request,
    violation_id: str,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    resolution_status = str(form.get("resolution_status", "resolved"))
    if resolution_status not in {"resolved", "ignored"}:
        resolution_status = "resolved"
    violation = await get_budget_violation(session, violation_id)
    if violation is not None:
        await ensure_tenant_access(request, session, violation.tenant_id, permission="finops.manage")
    notes = str(form.get("notes", f"Marked {resolution_status} from dashboard"))
    resolved_by = actor_for(request, str(form.get("resolved_by", "dashboard-finops-admin")))
    await resolve_budget_violation(
        session,
        violation_id,
        resolution_status=resolution_status,
        resolved_by=resolved_by,
        notes=notes,
    )
    return RedirectResponse("/dashboard/costs", status_code=303)


@router.get("/dashboard/admin/finops/budgets", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="budgets"))
async def dashboard_admin_finops_budgets(
    request: Request,
    tenant_id: str | None = None,
    active_only: bool = False,
    session: AsyncSession = Depends(get_session),
):
    tenant_id = await scoped_tenant(request, session, tenant_id)
    budgets = await list_budget_policies(
        session,
        tenant_id=tenant_id or None,
        active_only=active_only,
    )
    violations = await list_budget_violations(
        session,
        tenant_id=tenant_id or None,
        limit=25,
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_budgets.html",
        {
            "budgets": budgets,
            "violations": violations,
            "tenant_id": tenant_id or "",
            "active_only": active_only,
            "error": _form_error(request.query_params.get("error")),
            "active": "admin-finops",
        },
    )


@router.post("/dashboard/admin/finops/budgets", response_class=HTMLResponse, dependencies=needs("finops.manage"))
async def dashboard_admin_finops_budgets_create(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    soft_actions = [
        item.strip()
        for item in str(form.get("actions_on_soft_limit", "warn,record_violation")).split(",")
        if item.strip()
    ]
    hard_actions = [
        item.strip()
        for item in str(form.get("actions_on_hard_limit", "record_violation,fail_closed")).split(",")
        if item.strip()
    ]
    soft_val = str(form.get("soft_limit_amount", "")).strip()
    hard_val = str(form.get("hard_limit_amount", "")).strip()
    fallback_tier = str(form.get("fallback_model_tier", "")).strip() or None
    budget_tenant = await scoped_tenant(request, session, str(form.get("tenant_id", "")), permission="finops.manage") or "default"
    try:
        await create_budget_policy(
            session,
            BudgetPolicyCreateRequest(
                name=str(form.get("name", "Dashboard Budget Policy")),
                tenant_id=budget_tenant,
                scope_type=str(form.get("scope_type", "tenant")) or "tenant",
                scope_id=str(form.get("scope_id", "default")) or "default",
                period=str(form.get("period", "monthly")) or "monthly",
                soft_limit_amount=soft_val if soft_val else None,
                hard_limit_amount=hard_val if hard_val else "0",
                currency=str(form.get("currency", "USD")) or "USD",
                actions_on_soft_limit=soft_actions,
                actions_on_hard_limit=hard_actions,
                fallback_model_tier=fallback_tier,
                include_dev_environment=True,
                is_active=True,
            ),
            supersede_existing=True,
        )
    except FinOpsValueOutOfRange as exc:
        return RedirectResponse(f"/dashboard/admin/finops/budgets?error={exc.code}", status_code=303)
    return RedirectResponse("/dashboard/admin/finops/budgets", status_code=303)


@router.post("/dashboard/admin/finops/budgets/{budget_id}/disable", response_class=HTMLResponse, dependencies=needs("finops.manage"))
async def dashboard_admin_finops_budgets_disable(
    request: Request,
    budget_id: str,
    session: AsyncSession = Depends(get_session),
):
    budget = await get_budget_policy(session, budget_id)
    if budget is not None:
        await ensure_tenant_access(request, session, budget.tenant_id, permission="finops.manage")
    await disable_budget_policy(session, budget_id)
    return RedirectResponse("/dashboard/admin/finops/budgets", status_code=303)


@router.get("/dashboard/admin/finops/pricing", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="pricing"))
async def dashboard_admin_finops_pricing(
    request: Request,
    provider: str | None = None,
    model: str | None = None,
    resource_type: str | None = None,
    pricing_mode: str | None = None,
    token_type: str | None = None,
    active_only: bool = False,
    scope_type: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    pricing = await list_pricing_items(
        session,
        active_only=active_only,
        provider=provider or None,
        model_name=model or None,
        resource_type=resource_type or None,
        pricing_mode=pricing_mode or None,
        token_type=token_type or None,
        scope_type=scope_type or None,
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_pricing.html",
        {
            "pricing": pricing,
            "filters": {
                "provider": provider or "",
                "model": model or "",
                "resource_type": resource_type or "",
                "pricing_mode": pricing_mode or "",
                "token_type": token_type or "",
                "active_only": active_only,
                "scope_type": scope_type or "",
            },
            "active": "admin-finops",
        },
    )


@router.get("/dashboard/admin/finops/pricing/import", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="pricing"))
async def dashboard_admin_finops_import(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    batches = list(
        (
            await session.scalars(
                select(PricingImportBatch).order_by(PricingImportBatch.created_at.desc())
            )
        ).all()
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_import.html",
        {
            "file_path": "app/seeds/model_pricing_seed.yaml",
            "report": None,
            "batches": batches,
            "active": "admin-finops",
        },
    )


@router.post("/dashboard/admin/finops/pricing/import", response_class=HTMLResponse, dependencies=needs("pricing.manage", view="pricing"))
async def dashboard_admin_finops_import_post(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    file_path = str(form.get("file_path", "app/seeds/model_pricing_seed.yaml"))
    mode = str(form.get("mode", "dry_run"))
    strict = str(form.get("strict", "")) == "on"
    allow_warnings = str(form.get("allow_warnings", "")) == "on" if strict else True
    if mode == "apply":
        await ensure_permission(request, session, "pricing.import_apply")
    seed = load_pricing_seed(file_path)
    if mode == "apply":
        report = await apply_pricing_seed(
            session,
            seed,
            created_by=actor_for(request, "dashboard"),
            strict=strict,
            allow_warnings=allow_warnings,
        )
    else:
        report = await dry_run_pricing_seed(
            session,
            seed,
            created_by=actor_for(request, "dashboard"),
            strict=strict,
            allow_warnings=allow_warnings,
        )
    batches = list(
        (
            await session.scalars(
                select(PricingImportBatch).order_by(PricingImportBatch.created_at.desc())
            )
        ).all()
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_import.html",
        {
            "file_path": file_path,
            "report": report,
            "batches": batches,
            "active": "admin-finops",
        },
    )


@router.get("/dashboard/admin/finops/pricing/sources", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="pricing"))
async def dashboard_admin_finops_sources(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    sources = list(
        (
            await session.scalars(
                select(PricingSourceDocument).order_by(PricingSourceDocument.created_at.desc())
            )
        ).all()
    )
    changes = list(
        (
            await session.scalars(
                select(PricingChangeLog).order_by(PricingChangeLog.changed_at.desc())
            )
        ).all()
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_sources.html",
        {
            "sources": sources,
            "changes": changes,
            "active": "admin-finops",
        },
    )


@router.get("/dashboard/admin/finops/pricing/{pricing_id}", response_class=HTMLResponse, dependencies=needs("dashboard.view", view="pricing"))
async def dashboard_admin_finops_pricing_detail(
    request: Request,
    pricing_id: str,
    session: AsyncSession = Depends(get_session),
):
    item = await get_pricing_item(session, pricing_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Pricing item not found.")
    changes = list(
        (
            await session.scalars(
                select(PricingChangeLog)
                .where(
                    (PricingChangeLog.pricing_id_old == pricing_id)
                    | (PricingChangeLog.pricing_id_new == pricing_id)
                )
                .order_by(PricingChangeLog.changed_at.desc())
            )
        ).all()
    )
    return templates.TemplateResponse(
        request,
        "admin_finops_pricing_detail.html",
        {
            "item": item,
            "changes": changes,
            "error": _form_error(request.query_params.get("error")),
            "active": "admin-finops",
        },
    )


@router.post("/dashboard/admin/finops/pricing/{pricing_id}/edit", response_class=HTMLResponse, dependencies=needs("pricing.manage", view="pricing"))
async def dashboard_admin_finops_pricing_edit(
    request: Request,
    pricing_id: str,
    session: AsyncSession = Depends(get_session),
):
    form = await request.form()
    existing = await get_pricing_item(session, pricing_id)
    merged_meta = dict((existing.metadata_payload if existing is not None else {}) or {})
    if "tax_rate" in form:
        tax_rate_val = str(form.get("tax_rate", "")).strip()
        if tax_rate_val:
            merged_meta["tax_rate"] = tax_rate_val
        else:
            merged_meta.pop("tax_rate", None)
    if "fx_rate" in form:
        fx_rate_val = str(form.get("fx_rate", "")).strip()
        if fx_rate_val:
            merged_meta["fx_rate"] = fx_rate_val
        else:
            merged_meta.pop("fx_rate", None)
    try:
        updated = await update_pricing_item(
            session,
            pricing_id,
            PricingCatalogUpdateRequest(
                unit_price=str(form.get("unit_price", "")),
                currency=str(form.get("currency", "USD")),
                tax_included=str(form.get("tax_included", "")) == "on",
                effective_from=str(form.get("effective_from", "")) or None,
                effective_to=str(form.get("effective_to", "")) or None,
                is_active=str(form.get("is_active", "")) == "on",
                change_reason=str(form.get("change_reason", "")),
                updated_by=actor_for(request, "dashboard"),
                supersede_existing=str(form.get("supersede_existing", "")) == "on",
                metadata=merged_meta,
            ),
            updated_by=actor_for(request, "dashboard"),
        )
    except FinOpsValueOutOfRange as exc:
        return RedirectResponse(f"/dashboard/admin/finops/pricing/{pricing_id}?error={exc.code}", status_code=303)
    target_id = updated.pricing_id if updated is not None else pricing_id
    return RedirectResponse(f"/dashboard/admin/finops/pricing/{target_id}", status_code=303)


@router.post("/dashboard/admin/finops/pricing/{pricing_id}/disable", response_class=HTMLResponse, dependencies=needs("pricing.manage", view="pricing"))
async def dashboard_admin_finops_pricing_disable(
    request: Request,
    pricing_id: str,
    session: AsyncSession = Depends(get_session),
):
    await disable_pricing_item(session, pricing_id, updated_by=actor_for(request, "dashboard"))
    return RedirectResponse(f"/dashboard/admin/finops/pricing/{pricing_id}", status_code=303)
