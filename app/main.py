from contextlib import asynccontextmanager
from time import perf_counter

from fastapi import FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.routers.approvals import router as approvals_router
from app.api.routers.audit_chain import router as audit_chain_router
from app.api.routers.benchmark import router as benchmark_router
from app.api.routers.change_requests import router as change_requests_router
from app.api.routers.evaluations import router as evaluations_router
from app.api.routers.finops import router as finops_router
from app.api.routers.governance import router as governance_router
from app.api.routers.incidents import router as incidents_router
from app.api.routers.monitoring import router as monitoring_router
from app.api.routers.operations import router as operations_router
from app.api.routers.retention import router as retention_router
from app.api.routers.runs import router as runs_router
from app.api.routers.sandbox import router as sandbox_router
from app.api.routers.submit import router as submit_router
from app.api.routers.tenants import router as tenants_router
from app.api.routers.verification import router as verification_router
from app.api.routers.worker import router as worker_router
from app.api.common import RunPurgedError
from app.api.routes import router
from app.core import trace_context, tracing
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.infra import postgres
from app.infra.postgres import close_engine, init_engine
from app.services import audit_chain, change_requests, judge_activation, startup_guard
from app.services.finops import FinOpsValueOutOfRange
from app.services.retention import RetentionError
from app.api.routers.replay import router as replay_router
from app.services.verification.errors import VerificationError
from app.services.evaluation.judges.profiles import load_profiles
from app.observability.metrics import HTTP_REQUEST_DURATION_SECONDS, HTTP_REQUESTS_TOTAL
from app.ui.routers.access import router as access_ui_router
from app.ui.routers.approvals import router as approvals_ui_router
from app.ui.routers.audit_chain import router as audit_chain_ui_router
from app.ui.routers.benchmark import router as benchmark_ui_router
from app.ui.routers.change_requests import router as change_requests_ui_router
from app.ui.routers.finops import router as finops_ui_router
from app.ui.routers.governance import router as governance_ui_router
from app.ui.routers.judges import router as judges_ui_router
from app.ui.routers.operations import router as operations_ui_router
from app.ui.routers.playground import router as playground_ui_router
from app.ui.routers.replay import router as replay_ui_router
from app.ui.routers.retention import router as retention_ui_router
from app.ui.routers.reviews import router as reviews_ui_router
from app.ui.routers.runs import router as runs_ui_router
from app.ui.routers.sandbox import router as sandbox_ui_router
from app.ui.routers.verification import router as verification_ui_router
from app.ui.routers.worker import router as worker_ui_router
from app.ui.routes import router as ui_router
from app.ui.security import (
    ACCOUNT_PATH,
    DashboardForbidden,
    DashboardSignInRequired,
    LoginCsrfInvalid,
    PasswordChangeRequired,
    StepUpRequired,
    login_redirect_url,
    principal_of,
    reauth_redirect_url,
)

settings = get_settings()
configure_logging(settings.log_level)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # v1.6.3 D4 / D17: a production-like APP_ENV with the API or Dashboard authentication off refuses to start.
    startup_guard.enforce_startup_security(get_settings())
    startup_guard.report_app_env_source(get_settings())
    # v1.5.11: invalid judge profiles (secrets inline, unknown fields, bad values) fail fast at startup.
    load_profiles(get_settings())
    init_engine(settings)
    # v1.6.3 D2 / D16: notices only (refused environment keys, no API key at all); never blocks startup.
    await startup_guard.report_api_key_status(get_settings(), postgres.SessionLocal)
    tracing.configure(get_settings(), service_name="rewardhacking-api")
    # v1.5.12 (D2, D7): load probe / activation state; auto-probe the environment-selected profile in the background.
    if judge_activation.RUN_ON_STARTUP:
        await judge_activation.startup(get_settings())
    yield
    await close_engine()
    tracing.shutdown()


app = FastAPI(
    title=settings.app_name,
    version="1.6.9",
    description="Guardrail service for preventing reward hacking in agent systems.",
    lifespan=lifespan,
)


# v1.6.1 D27: response headers for every /dashboard response (the /v1 API is unchanged).
DASHBOARD_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}


def _is_dashboard_path(path: str) -> bool:
    return path == "/dashboard" or path.startswith("/dashboard/")


@app.middleware("http")
async def dashboard_security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    if _is_dashboard_path(request.url.path):
        for name, value in DASHBOARD_SECURITY_HEADERS.items():
            response.headers[name] = value
    return response


@app.middleware("http")
async def trace_id_middleware(request: Request, call_next):
    # v1.6.0 D2: W3C ``traceparent`` wins; a client ``X-Trace-Id`` is still echoed unchanged (v0.8 behaviour).
    context = trace_context.context_from_http(
        request.headers.get(trace_context.TRACEPARENT_HEADER),
        request.headers.get(trace_context.TRACESTATE_HEADER),
        request.headers.get("X-Trace-Id"),
    )
    trace_id = context.public_id
    request.state.trace_id = trace_id
    request.state.trace_context = context
    start = perf_counter()
    with tracing.start_span(f"{request.method} {request.url.path}", kind=tracing.SPAN_KIND_SERVER, context=context, new_span=False) as span:
        response = await call_next(request)
        span.set_attributes(
            {
                "http.request.method": request.method,
                "url.path": request.url.path,
                "http.response.status_code": response.status_code,
                "rh.legacy_trace_id": context.display_id or None,
            }
        )
    response.headers["X-Trace-Id"] = trace_id
    response.headers[trace_context.TRACEPARENT_HEADER] = context.traceparent
    duration = perf_counter() - start
    labels = {
        "method": request.method,
        "path": request.url.path,
        "status": str(response.status_code),
    }
    HTTP_REQUESTS_TOTAL.labels(**labels).inc()
    # v1.6.0 D8: exemplar (trace id) only when exporting; visible in the OpenMetrics format of /v1/metrics.
    HTTP_REQUEST_DURATION_SECONDS.labels(**labels).observe(duration, exemplar=tracing.exemplar(context))
    return response


def _safe_validation_errors(errors) -> list:
    """v1.5.12: never echo the value of a field the schema forbids (e.g. an ``api_key`` sent to a judge profile)."""
    safe = []
    for error in errors:
        item = dict(error)
        if item.get("type") == "extra_forbidden":
            item.pop("input", None)
        safe.append(item)
    return safe


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "validation_error",
                "message": "Request validation failed.",
                "details": jsonable_encoder(_safe_validation_errors(exc.errors())),
            }
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    if isinstance(exc.detail, dict) and "code" in exc.detail:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": exc.detail},
            headers=exc.headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": {
                "code": "http_error",
                "message": str(exc.detail),
            }
        },
        headers=exc.headers,
    )


@app.exception_handler(RetentionError)
async def retention_exception_handler(request: Request, exc: RetentionError):
    """v1.6.0: refused retention / legal hold operations keep the shared ``{"error": {"code"}}`` shape."""
    error = {"code": exc.code, "message": exc.message}
    if exc.details:
        error["details"] = jsonable_encoder(exc.details)
    return JSONResponse(status_code=exc.status_code, content={"error": error})


@app.exception_handler(FinOpsValueOutOfRange)
async def finops_range_exception_handler(request: Request, exc: FinOpsValueOutOfRange):
    """v1.6.4 D5: an amount or unit price the FinOps columns cannot hold is refused before anything is written."""
    error = {"code": exc.code, "message": str(exc), "details": {"field": exc.field}}
    return JSONResponse(status_code=422, content={"error": error})


@app.exception_handler(VerificationError)
async def verification_exception_handler(request: Request, exc: VerificationError):
    """v1.6.2: refused suite and re-run operations keep the shared ``{"error": {"code"}}`` shape."""
    return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})


@app.exception_handler(audit_chain.AuditChainError)
async def audit_chain_exception_handler(request: Request, exc: audit_chain.AuditChainError):
    """v1.6.1 P5: refused audit-chain operations keep the shared ``{"error": {"code"}}`` shape."""
    return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})


@app.exception_handler(change_requests.ChangeRequestError)
async def change_request_exception_handler(request: Request, exc: change_requests.ChangeRequestError):
    """v1.6.1 P6: refused change-request operations keep the shared ``{"error": {"code"}}`` shape."""
    error = {"code": exc.code, "message": exc.message}
    if exc.details:
        error["details"] = jsonable_encoder(exc.details)
    return JSONResponse(status_code=exc.status_code, content={"error": error})


@app.exception_handler(DashboardSignInRequired)
async def dashboard_sign_in_required_handler(request: Request, exc: DashboardSignInRequired):
    """v1.6.1 feature five: pages redirect to the sign-in page; any other method gets 401 and nothing runs."""
    if request.method in {"GET", "HEAD"}:
        return RedirectResponse(login_redirect_url(exc.next_path), status_code=303)
    return JSONResponse(
        status_code=401,
        content={"error": {"code": "dashboard_sign_in_required", "message": "Sign in to the Dashboard first."}},
    )


@app.exception_handler(PasswordChangeRequired)
async def password_change_required_handler(request: Request, exc: PasswordChangeRequired):
    """v1.6.1 D13: until the password is changed, only the account page and sign-out are reachable."""
    if request.method in {"GET", "HEAD"}:
        return RedirectResponse(f"{ACCOUNT_PATH}?must_change=1", status_code=303)
    return JSONResponse(
        status_code=403,
        content={"error": {"code": "password_change_required", "message": "Change your password first."}},
    )


@app.exception_handler(LoginCsrfInvalid)
async def login_csrf_invalid_handler(request: Request, exc: LoginCsrfInvalid):
    """v1.6.1 D24: the sign-in form came without a valid token; show it again (403) with a fresh one."""
    from app.ui.routers.access import expired_login_form

    return expired_login_form(request, exc.next_path)


@app.exception_handler(StepUpRequired)
async def step_up_required_handler(request: Request, exc: StepUpRequired):
    """v1.6.1 D26: send the user to re-authenticate; the action did not run and is not replayed afterwards."""
    return RedirectResponse(reauth_redirect_url(exc.next_path), status_code=303)


@app.exception_handler(DashboardForbidden)
async def dashboard_forbidden_handler(request: Request, exc: DashboardForbidden):
    """v1.6.1 P3 (feature six): GET / HEAD render the 403 page naming the permission; other methods get a 403 JSON
    error. The handler ran nothing: the refusal is raised before the route body or before its first write."""
    if request.method in {"GET", "HEAD"}:
        from app.ui.routes import templates

        return templates.TemplateResponse(
            request,
            "forbidden.html",
            {"permission": exc.permission, "reason": exc.reason, "principal": principal_of(request), "active": ""},
            status_code=403,
        )
    return JSONResponse(
        status_code=403,
        content={
            "error": {
                "code": exc.code,
                "message": "This Dashboard action is not allowed for your account.",
                "permission": exc.permission,
                "reason": exc.reason,
            }
        },
    )


@app.exception_handler(RunPurgedError)
async def run_purged_exception_handler(request: Request, exc: RunPurgedError):
    """v1.6.0 D17: a purged run answers 410 with its hash-only tombstone summary."""
    return JSONResponse(
        status_code=410,
        content={
            "error": {"code": "run_purged", "message": "This run was removed by the audit retention policy."},
            "tombstone": jsonable_encoder(exc.tombstone),
        },
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_server_error",
                "message": "Unexpected server error.",
            }
        },
    )


app.include_router(router)
app.include_router(submit_router)  # v1.6.7 D38
app.include_router(approvals_router)  # v1.6.6 D4a
app.include_router(worker_router)  # v1.6.6 D4a
app.include_router(runs_router)  # v1.6.6 D4a
app.include_router(monitoring_router)  # v1.6.6 D4a
app.include_router(tenants_router)  # v1.6.5 D5
app.include_router(incidents_router)  # v1.6.5 D5
app.include_router(governance_router)  # v1.6.5 D5
app.include_router(finops_router)
app.include_router(evaluations_router)
app.include_router(benchmark_router)
app.include_router(operations_router)
app.include_router(retention_router)
app.include_router(replay_router)
app.include_router(sandbox_router)
app.include_router(verification_router)
app.include_router(audit_chain_router)
app.include_router(change_requests_router)
app.include_router(access_ui_router)
app.include_router(ui_router)
app.include_router(runs_ui_router)  # v1.6.7 D38
app.include_router(approvals_ui_router)  # v1.6.7 D38
app.include_router(worker_ui_router)  # v1.6.7 D38
app.include_router(playground_ui_router)  # v1.6.7 D38
app.include_router(finops_ui_router)
app.include_router(governance_ui_router)
app.include_router(reviews_ui_router)
app.include_router(benchmark_ui_router)
app.include_router(judges_ui_router)
app.include_router(operations_ui_router)
app.include_router(retention_ui_router)
app.include_router(audit_chain_ui_router)
app.include_router(change_requests_ui_router)
app.include_router(replay_ui_router)
app.include_router(sandbox_ui_router)
app.include_router(verification_ui_router)
