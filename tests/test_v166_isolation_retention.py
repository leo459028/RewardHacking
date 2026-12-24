"""v1.6.6 D5a items 6 and 7: what a non-platform caller reads from retention plans and purge receipts.

Retention runs for the whole installation and its records belong to no tenant. A non-platform caller therefore gets the
counts without run IDs and without actors; the details of its own tenant come from ``GET /v1/retention/tombstones``.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from app.api.routers import retention as retention_router
from app.models.retention import RetentionPurge
from app.schemas.retention import RetentionPurgeRecord
from app.services import retention
from app.services.auth import AuthContext
from tests.test_v166_behavior_lock import exact, expect, pick
from tests.v166_fixtures import LONG_AGO, SLUG_A, SLUG_B, World, world  # noqa: F401 - pytest fixture

# Every field of the record is on one side. A new field fails the test below until somebody decides where it belongs.
PROJECTED = {"candidate_run_ids", "skipped_at_apply", "failures", "excluded_summary", "created_by", "applied_by"}
KEPT = {
    "purge_id", "status", "plan_digest", "cutoff_at", "expires_at", "settings_snapshot", "estimated_counts", "scan_summary",
    "created_at", "applied_at", "applied_counts", "receipt_digest",
}
COUNTS = {
    "estimated_counts": {"agent_runs": 7, "incidents": 2},
    "scan_summary": {"scanned_runs": 9, "excluded_runs": 1, "recent_activity_runs": 1, "truncated": False},
    "applied_counts": {"agent_runs": 5, "runs": 5},
}


def projected(full: dict[str, Any]) -> dict[str, Any]:
    """The expected answer for a non-platform caller, from the platform answer to the same request."""
    return {
        **full,
        "candidate_run_ids": [],
        "skipped_at_apply": [],
        "failures": [],
        "excluded_summary": {reason: {"count": entry["count"], "examples": []} for reason, entry in full["excluded_summary"].items()},
        "created_by": "platform" if full["created_by"] else full["created_by"],
        "applied_by": "platform" if full["applied_by"] else full["applied_by"],
    }


def test_every_field_of_the_record_is_classified():
    assert not PROJECTED & KEPT
    assert set(RetentionPurgeRecord.model_fields) == PROJECTED | KEPT


@pytest.mark.parametrize("side", ["a", "b"])
def test_operator_reads_one_plan_without_run_ids_and_actors(world: World, side):  # noqa: F811
    made = world.both("retention_purge", **COUNTS)
    before = world.snapshot()
    for purge in (made.a, made.b):
        path = f"/v1/retention/plans/{purge.id}"
        full = expect(world.call("admin", "GET", path), 200)
        assert full["candidate_run_ids"] == [purge.run_id] and full["excluded_summary"]["legal_hold"]["examples"] == [purge.run_id]
        body = expect(world.call("operator", "GET", path, tenant=getattr(world, side)), 200)
        assert body == projected(full)
        assert {name: body[name] for name in COUNTS} == COUNTS
        assert (body["created_by"], body["applied_by"]) == ("platform", "platform")
        assert purge.run_id not in str(body) and "key_" not in str(body)
        assert expect(world.call("admin", "GET", path), 200) == full
    assert world.diff(before) == {}
    expect(world.call("operator", "GET", "/v1/retention/plans/missing"), 404, "retention_plan_not_found")


@pytest.mark.parametrize("side", ["a", "b"])
def test_operator_lists_purges_without_run_ids_and_actors(world: World, side):  # noqa: F811
    made = world.both("retention_purge", **COUNTS)
    applied = world.create("retention_purge", world.b, status="applied")
    before = world.snapshot()
    for query, ids in (("", made.ids | {applied.id}), ("?status=applied", {applied.id}), ("?limit=1", {applied.id})):
        full = expect(world.call("admin", "GET", f"/v1/retention/purges{query}"), 200)
        body = expect(world.call("operator", "GET", f"/v1/retention/purges{query}", tenant=getattr(world, side)), 200)
        exact(pick("purge_id")(body), ids)
        assert body == [projected(item) for item in full]
        assert not [run_id for run_id in (made.a.run_id, made.b.run_id, applied.run_id) if run_id in str(body)]
        assert "key_" not in str(body)
    assert world.diff(before) == {}


def test_an_empty_actor_stays_empty(world: World):  # noqa: F811
    purge = world.create("retention_purge", world.b, created_by="", applied_by="")
    for item in (
        expect(world.call("operator", "GET", f"/v1/retention/plans/{purge.id}"), 200),
        *expect(world.call("operator", "GET", "/v1/retention/purges"), 200),
    ):
        assert (item["purge_id"], item["created_by"], item["applied_by"]) == (purge.id, "", "")


@pytest.mark.parametrize("role", ["admin", "super_admin", None])
def test_platform_callers_read_the_full_record(world: World, role):  # noqa: F811
    world.configure(AUTH_ENABLED="false" if role is None else "true")
    purge = world.create("retention_purge", world.b, **COUNTS)
    actor = f"key:{world.b.key_ids['admin']}"
    single = expect(world.call(role, "GET", f"/v1/retention/plans/{purge.id}"), 200)
    assert expect(world.call(role, "GET", "/v1/retention/purges"), 200) == [single]
    assert {name: single[name] for name in PROJECTED} == {
        "candidate_run_ids": [purge.run_id],
        "skipped_at_apply": [{"run_id": purge.run_id, "reasons": ["legal_hold"]}],
        "failures": [{"run_id": purge.run_id, "error": "x"}],
        "excluded_summary": {"legal_hold": {"count": 1, "examples": [purge.run_id]}},
        "created_by": actor,
        "applied_by": actor,
    }


def test_a_real_receipt_names_no_run_tenant_or_key(world: World, monkeypatch):  # noqa: F811
    """A plan and a receipt written by the service, with runs in every list a receipt has."""
    world.configure(AUDIT_RETENTION_PURGE_MODE="apply")
    purged, held, skipped, failing = (world.both("run", created_at=LONG_AGO, updated_at=LONG_AGO) for _ in range(4))
    for tenant, run in ((world.a, held.a), (world.b, held.b)):
        world.create("legal_hold", tenant, scope_type="run", scope_id=run.id)
    plan = expect(world.call("admin", "POST", "/v1/retention/plans"), 200)
    exact(plan["candidate_run_ids"], purged.ids | skipped.ids | failing.ids)
    for tenant, run in ((world.a, skipped.a), (world.b, skipped.b)):
        world.create("legal_hold", tenant, scope_type="run", scope_id=run.id)
    purge_one = retention._purge_one

    async def fail_some(session, purge_id, cutoff, run_id, *args):
        if run_id in failing.ids:
            raise RuntimeError(run_id)
        return await purge_one(session, purge_id, cutoff, run_id, *args)

    monkeypatch.setattr(retention, "_purge_one", fail_some)
    path = f"/v1/retention/plans/{plan['purge_id']}"
    receipt = expect(world.call("admin", "POST", f"{path}/apply", json={"plan_digest": plan["plan_digest"], "confirm": True}), 200)
    exact(pick("run_id", "skipped_at_apply")(receipt), skipped.ids)
    exact(pick("run_id", "failures")(receipt), failing.ids)
    exact(receipt["excluded_summary"]["legal_hold"]["examples"], held.ids)

    single = expect(world.call("operator", "GET", path), 200)
    assert expect(world.call("operator", "GET", "/v1/retention/purges"), 200) == [single]
    assert single == projected(receipt)
    assert (single["status"], single["applied_counts"]["runs"]) == ("partial", 2)
    assert (single["estimated_counts"]["agent_runs"], single["excluded_summary"]) == (6, {"legal_hold": {"count": 2, "examples": []}})
    assert not [slug for slug in (SLUG_A, SLUG_B) if slug in str(single)]

    # The details of the caller's own tenant stay available.
    own = expect(world.call("operator", "GET", f"/v1/retention/tombstones?purge_id={plan['purge_id']}"), 200)
    exact(pick("run_id")(own), {purged.a.id})


def test_the_projection_leaves_the_stored_row_alone():
    """``purge_to_dict`` copies one level only, so the nested entries of the answer are those of the row."""
    values = {
        "purge_id": "purge_x", "status": "applied", "plan_digest": "d", "candidate_run_ids": ["run_x"],
        "excluded_summary": {"legal_hold": {"count": 1, "examples": ["run_x"]}},
        "skipped_at_apply": [{"run_id": "run_x", "reasons": ["legal_hold"]}], "failures": [{"run_id": "run_x", "error": "x"}],
        "created_by": "key:x", "applied_by": "key:x", **deepcopy(COUNTS),
    }
    purge = RetentionPurge(**deepcopy(values))
    record = retention_router._purge_record(purge, AuthContext(enabled=True, tenant_id="t", role="operator"))
    assert record["excluded_summary"] == {"legal_hold": {"count": 1, "examples": []}}
    assert {name: getattr(purge, name) for name in values} == values


@pytest.mark.parametrize(("entry", "count"), (({"count": 2, "run_ids": ["run_x"]}, 2), ({}, 0), (3, 0), (None, 0), (["run_x"], 0)))
def test_only_the_count_of_a_summary_entry_is_shown(entry, count):
    """An entry with an unknown shape neither fails the answer nor adds a field to it."""
    purge = RetentionPurge(purge_id="purge_x", excluded_summary={"legal_hold": entry}, candidate_run_ids=[], skipped_at_apply=[], failures=[])
    record = retention_router._purge_record(purge, AuthContext(enabled=True, tenant_id="t", role="operator"))
    assert record["excluded_summary"] == {"legal_hold": {"count": count, "examples": []}}
