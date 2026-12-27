"""Shared helpers for the ``/v1`` API routers (v1.6.0: extracted from ``app/api/routes.py``)."""

from __future__ import annotations

from fastapi import HTTPException, Request

from app.services.auth import AuthContext, require_tenant_scope
from app.services.run_transitions import Actor


def _query_tenant(tenant_id: str | None, auth_context: AuthContext) -> str | None:
    """v1.6.6 D3: the caller's own tenant, for platform keys too; the target unchanged while authentication is off."""
    return require_tenant_scope(auth_context, tenant_id, platform_may_cross=False, code="tenant_mismatch")


def _actor(auth_context: AuthContext) -> str:
    if auth_context.key_id:
        return f"key:{auth_context.key_id}"
    if auth_context.enabled:
        return f"tenant:{auth_context.tenant_id or 'default'}"
    return "dashboard"


def _event_actor(auth_context: AuthContext) -> str:
    """v1.6.4 D13: the governance event actor. Blank while API authentication is off: the caller is unknown then, and
    api_key_provenance reports such keys as ``no_actor`` (v1.6.3) instead of crediting a Dashboard user."""
    return _actor(auth_context) if auth_context.enabled else ""


def _transition_actor(auth_context: AuthContext, *, claimed_by: str = "") -> Actor:
    """v1.6.7 D7: who changes a run's state. ``auth_disabled`` names nobody; ``claimed_by`` is what the client filled in."""
    return Actor(key_id=_actor(auth_context) if auth_context.enabled else "auth_disabled", claimed_by=claimed_by)


def _trace_id(request: Request) -> str:
    return str(getattr(request.state, "trace_id", ""))


class RunPurgedError(Exception):
    """v1.6.0 D17: the run was removed by a retention purge; rendered as 410 ``run_purged`` with its tombstone."""

    def __init__(self, tombstone: dict) -> None:
        super().__init__("run_purged")
        self.tombstone = tombstone


async def raise_if_purged(session, run_id: str, auth_context: AuthContext) -> None:
    """Raise ``RunPurgedError`` when ``run_id`` has a tombstone (tenant-scoped like a live run)."""
    from app.services import retention

    tombstone = await retention.tombstone_for(session, run_id)
    if tombstone is None:
        return
    _query_tenant(tombstone.tenant_id, auth_context)
    raise RunPurgedError(retention.tombstone_summary(tombstone))


async def run_missing(session, run_id: str, auth_context: AuthContext) -> Exception:
    """Error for a run that is not in ``agent_runs``: 410 when it was purged, else the historical 404."""
    await raise_if_purged(session, run_id, auth_context)
    return HTTPException(status_code=404, detail="Run not found.")
