"""v1.6.6 D15: platform keys without an expiry or close to it, and what a non-platform caller reads from Operations.

Operations describes the whole installation. A platform caller reads every check in full. Every other caller reads which
check is in which state; the detail and the metadata only for the checks listed in ``TENANT_VISIBLE_CHECKS``. The live
report, the list of release gates and a single release gate follow the same rule, whatever version stored the snapshot.
"""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.api.routers import operations as operations_router
from app.models.governance_event import GovernanceEvent
from app.models.operations import OperationsEvidence, ReleaseGateItem, ReleaseGateRun
from app.models.tenant import TenantApiKey
from app.schemas.audit import OperationsCheckRecord, OperationsEvidenceRecord, ReleaseGateItemRecord, ReleaseGateRecord
from app.services import operations
from app.services.auth import API_KEY_ROLES, PLATFORM_ROLES
from app.services.benchmark import RERUN_SEED_CORPUS, SEED_CORPUS
from app.services.operations import OperationsCheck, OperationsReadiness, mask_checks_for
from app.services.sandbox import gate
from tests.test_v166_behavior_lock import PLATFORM, TENANT_READERS, exact, expect, pick
from tests.test_v166_benchmark_scope import IMPORTS
from tests.v166_fixtures import SLUG_A, SLUG_B, World, seed_tenant, world  # noqa: F401 - pytest fixture

DAY, SECOND = timedelta(days=1), timedelta(seconds=1)
READINESS, GATES, EVIDENCE = "/v1/operations/readiness", "/v1/operations/release-gates", "/v1/operations/evidence"
DETAIL = "Details are shown to platform administrators only."
# Written out: showing another check to every tenant is a decision, not a side effect.
VISIBLE = {
    "stale_queued_runs", "worker_dlq", "blocking_incidents", "expired_approvals", "tenant_api_keys", "retention_policy",
    "finops_pricing_catalog_ready", "finops_open_critical_violations", "finops_burn_rate_health",
}


# --- platform_api_keys ----------------------------------------------------------------------------------------------


def _add(session_factory, *rows) -> None:
    async def scenario() -> None:
        async with session_factory() as session:
            session.add_all(rows)
            await session.commit()

    asyncio.run(scenario())


def _key(key_id: str, *, tenant_id: str = "default", role: str = "admin", **columns: Any) -> TenantApiKey:
    values = {"status": "active", "revoked": False, "expires_at": None, **columns}
    return TenantApiKey(key_id=key_id, tenant_id=tenant_id, name=key_id, key_prefix="rg_", key_hash=key_id, role=role, **values)


def _platform_check(session_factory, now: datetime | None = None) -> OperationsCheck:
    async def scenario() -> OperationsCheck:
        async with session_factory() as session:
            return await operations._platform_api_keys_check(session, now=now)

    return asyncio.run(scenario())


def _reasons(check: OperationsCheck) -> dict[str, list[str]]:
    return {name: check.metadata[name] for name in ("outside_default_tenant", "no_expiry", "expiring_soon")}


def test_platform_keys_are_listed_by_reason(session_factory):
    now = datetime.now(timezone.utc)
    _add(
        session_factory,
        _key("key_fine", expires_at=now + 30 * DAY),
        _key("key_open", role="super_admin"),
        _key("key_soon", expires_at=now + 2 * DAY),
        _key("key_outside", tenant_id="t1", expires_at=now + 30 * DAY),
        _key("key_outside_open", tenant_id="t2"),
        _key("key_expired", tenant_id="t3", expires_at=now - SECOND),
        _key("key_revoked", tenant_id="t3", status="revoked", revoked=True),
    )
    check = _platform_check(session_factory)
    assert (check.check_key, check.status) == ("platform_api_keys", "warn")
    assert _reasons(check) == {
        "outside_default_tenant": ["key_outside", "key_outside_open"],
        "no_expiry": ["key_open", "key_outside_open"],
        "expiring_soon": ["key_soon"],
    }
    # A key with two reasons counts once.
    exact(check.metadata["key_ids"], {"key_open", "key_soon", "key_outside", "key_outside_open"})
    counts = ("count", "outside_default_tenant_count", "no_expiry_count", "expiring_soon_count")
    assert [check.metadata[name] for name in counts] == [4, 2, 2, 1]
    assert (check.metadata["tenants"], check.metadata["roles"]) == (["default", "t1", "t2"], ["admin", "super_admin"])
    assert all(key_id in check.detail for key_id in check.metadata["key_ids"]) and "key_fine" not in check.detail


def test_only_platform_roles_are_listed(session_factory):
    others = [role for role in API_KEY_ROLES if role not in PLATFORM_ROLES]
    assert "tenant_admin" in others and len(others) == len(API_KEY_ROLES) - 2
    soon = datetime.now(timezone.utc) + DAY
    _add(
        session_factory,
        *(_key(f"key_{role}_open", tenant_id="t1", role=role) for role in others),
        *(_key(f"key_{role}_soon", role=role, expires_at=soon) for role in others),
    )
    check = _platform_check(session_factory)
    assert (check.status, check.metadata["count"], check.metadata["key_ids"]) == ("pass", 0, [])
    assert "key_" not in check.detail


@pytest.mark.parametrize(
    ("left", "status", "listed"),
    [(7 * DAY - SECOND, "warn", ["key_edge"]), (7 * DAY, "warn", ["key_edge"]), (7 * DAY + SECOND, "pass", [])],
)
def test_the_seven_day_boundary(session_factory, left, status, listed):
    now = datetime.now(timezone.utc)
    _add(session_factory, _key("key_edge", expires_at=now + left))
    check = _platform_check(session_factory, now)
    assert (check.status, check.metadata["expiring_soon"], check.metadata["key_ids"]) == (status, listed, listed)
    assert check.metadata["no_expiry"] == [] and check.metadata["expiry_warning_days"] == 7


def test_the_key_lists_are_capped_and_the_counts_are_not(session_factory):
    soon = datetime.now(timezone.utc) + DAY
    _add(
        session_factory,
        *(_key(f"key_open_{number:03d}", tenant_id="t1") for number in range(55)),
        *(_key(f"key_soon_{number:03d}", expires_at=soon) for number in range(52)),
    )
    check = _platform_check(session_factory)
    lists = ("key_ids", "outside_default_tenant", "no_expiry", "expiring_soon")
    assert [len(check.metadata[name]) for name in lists] == [50] * 4 and check.metadata["truncated"] is True
    counts = ("count", "outside_default_tenant_count", "no_expiry_count", "expiring_soon_count")
    assert [check.metadata[name] for name in counts] == [107, 55, 55, 52]
    assert "and 45 more" in check.detail and "and 42 more" in check.detail


# --- the masking rule -----------------------------------------------------------------------------------------------

UNKNOWN = OperationsCheck(
    check_key="a_check_added_later",
    status="warn",
    title="A check added later",
    detail="3 rows, for example run_borealis0001 of borealis-v166.",
    metadata={"count": 3, "advisory": True, "ids": ["run_borealis0001"], "borealis-v166": 2, "tenant_count": "borealis-v166"},
)


def masked(item: dict[str, Any], **counts: int) -> dict[str, Any]:
    """What a non-platform caller reads instead of the full ``item``."""
    if item["check_key"] in VISIBLE:
        return item
    advisory = {"advisory": item["metadata"]["advisory"]} if "advisory" in item["metadata"] else {}
    return {**item, "detail": DETAIL, "metadata": {"masked": True, **counts, **advisory}}


def test_a_check_nobody_listed_is_masked():
    before = deepcopy(UNKNOWN)
    assert mask_checks_for(False, [UNKNOWN]) == [
        OperationsCheck("a_check_added_later", "warn", "A check added later", DETAIL, {"masked": True, "count": 3, "advisory": True})
    ]
    assert UNKNOWN == before
    assert mask_checks_for(True, [UNKNOWN]) == [UNKNOWN]


@pytest.mark.parametrize("metadata", [None, {}, {"count": "key_x"}, {"count": True}, {"count": ["key_x"]}, {"advisory": "key_x"}])
def test_only_real_counts_and_flags_survive(metadata):
    (check,) = mask_checks_for(False, [OperationsCheck("other", "fail", "t", "key_x", metadata)])
    assert check == OperationsCheck("other", "fail", "t", DETAIL, {"masked": True})


def test_the_visible_checks_are_the_reviewed_ones():
    assert operations.TENANT_VISIBLE_CHECKS == VISIBLE


# --- live report and stored snapshots -------------------------------------------------------------------------------


def _text(body: Any) -> str:
    return json.dumps(body)


def _by_key(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    exact(pick("check_key")(items), {item["check_key"] for item in items})
    return {item["check_key"]: item for item in items}


def judged_run(corpora: list[str], *, measured: list[str] | None = None, tenant_id: str = "default", **triage: Any) -> dict[str, Any]:
    """Columns of a stored benchmark run with a judge; ``measured`` = the corpora its samples came from."""
    return {
        "tenant_id": tenant_id,
        "corpus_selector": {"corpora": sorted(corpora), "split": "all", "exclude_accepted_behavior": False},
        "judge_config": {"provider": "deterministic"},
        "metrics": {"triage": {"delta_vs_rule_only": {}, "promotion_criteria_met": True, "promotion_blockers": [], **triage}},
        "per_sample": [{"sample_id": f"bms_{name}", "corpus": name} for name in (corpora if measured is None else measured)],
    }


def _installation(world: World) -> list[str]:  # noqa: F811
    """Identifiers of tenant B, of its keys and of its benchmark runs that the checks report to the platform."""
    legacy = GovernanceEvent(
        tenant_id=world.b.tenant_id, user_id="key:legacy", event_type="api_key.created", decision="created", reason="r",
        details={"key_id": world.b.key_ids["viewer"], "actor_key_id": "legacy"},
    )
    _add(world.session_factory, legacy)
    gate_run = expect(world.call("admin", "POST", "/v1/benchmark/runs", tenant=world.b, json={}), 201)
    triage_run = world.create("benchmark_run", world.b, **judged_run([SEED_CORPUS]))
    return [
        world.b.tenant_id, world.b.key_ids["viewer"], world.b.key_ids["admin"], gate_run["benchmark_run_id"], gate_run["corpus_digest"],
        triage_run.id,
    ]


COUNTS = {
    "env_created_api_keys": {"count": 1},
    "unattributed_api_keys": {"count": 2 * len(API_KEY_ROLES) - 1},
    "platform_api_keys": {"count": 4, "outside_default_tenant_count": 4, "no_expiry_count": 4, "expiring_soon_count": 0},
    "review_state_consistency": {"count": 0},
    "stalled_runs": {"count": 0},
}


def test_the_three_answers_name_nobody_to_a_tenant_caller(world: World, monkeypatch):  # noqa: F811
    identifiers = _installation(world)
    compute = operations_router.compute_operations_readiness

    async def with_unknown_check(*args: Any, **kwargs: Any) -> OperationsReadiness:
        report = await compute(*args, **kwargs)
        return OperationsReadiness(report.status, report.summary, [*report.checks, UNKNOWN])

    monkeypatch.setattr(operations_router, "compute_operations_readiness", with_unknown_check)
    gate_id = expect(
        world.call("admin", "POST", GATES, tenant=world.b, json={"release_version": "v0", "created_by": world.b.key_ids["admin"]}), 200
    )["gate_id"]
    before = world.snapshot()

    live = expect(world.call("admin", "GET", READINESS), 200)
    listed = expect(world.call("admin", "GET", GATES), 200)
    single = expect(world.call("admin", "GET", f"{GATES}/{gate_id}"), 200)
    assert listed == [single]
    full = _by_key(live["checks"])
    assert VISIBLE < set(full) and UNKNOWN.check_key in full
    for body in (live, listed, single):
        assert [value for value in identifiers if value not in _text(body)] == []

    counts = {**COUNTS, UNKNOWN.check_key: {"count": 3}}
    for role in TENANT_READERS:
        for tenant in (world.a, world.b):
            own_live = expect(world.call(role, "GET", READINESS, tenant=tenant), 200)
            own_listed = expect(world.call(role, "GET", GATES, tenant=tenant), 200)
            own_single = expect(world.call(role, "GET", f"{GATES}/{gate_id}", tenant=tenant), 200)
            assert own_live == {**live, "checks": [masked(item, **counts.get(item["check_key"], {})) for item in live["checks"]]}
            assert own_listed == [own_single]
            assert own_single == {
                **single,
                "created_by": "platform",
                "items": [masked(item, **counts.get(item["check_key"], {})) for item in single["items"]],
            }
            for body in (own_live, own_listed, own_single):
                assert [value for value in (*identifiers, SLUG_A, SLUG_B, "key_", "bmr_") if value in _text(body)] == []
    assert world.diff(before) == {}


@pytest.mark.parametrize("role", [*PLATFORM, None])
def test_platform_callers_read_every_check_in_full(world: World, role):  # noqa: F811
    world.configure(AUTH_ENABLED="false" if role is None else "true")
    body = _by_key(expect(world.call(role, "GET", READINESS), 200)["checks"])
    assert not [key for key, item in body.items() if item["detail"] == DETAIL or "masked" in item["metadata"]]
    expected = {tenant.key_ids[name] for tenant in (world.a, world.b) for name in PLATFORM_ROLES}
    exact(body["platform_api_keys"]["metadata"]["key_ids"], expected)


# A snapshot as v1.6.5 stored it: (check_key, status, detail, metadata).
STORED = [
    ("platform_api_keys", "warn", "1 active admin key(s) belong to a tenant other than default: key_borealis_old.",
     {"count": 1, "key_ids": ["key_borealis_old"], "truncated": False, "tenants": ["borealis-v166"], "roles": ["admin"], "cli": "x"}),
    ("env_created_api_keys", "warn", "2 active key(s): key_borealis_e1, key_borealis_e2.",
     {"count": 2, "key_ids": ["key_borealis_e1", "key_borealis_e2"], "tenants": ["borealis-v166"], "runbook": "x"}),
    ("unattributed_api_keys", "warn", "1 active key(s): key_borealis_u.",
     {"count": 1, "key_ids": ["key_borealis_u"], "no_actor": ["key_borealis_u"], "no_event": [], "tenants": ["borealis-v166"]}),
    ("evaluation_benchmark_gate", "pass", "Benchmark bmr_borealis_old: ok.",
     {"advisory": True, "benchmark_run_id": "bmr_borealis_old", "corpus_digest": "digest_borealis"}),
    ("audit_retention_config", "pass", "A check that no longer exists, for borealis-v166.", {}),
    ("worker_dlq", "fail", "2 worker attempts are in DLQ.", {"count": 2}),
]


def test_snapshots_stored_before_the_upgrade_are_masked_when_read(world: World):  # noqa: F811
    _add(
        world.session_factory,
        ReleaseGateRun(gate_id="gate_old", release_version="v1.6.5", status="fail", summary="s", created_by="user:borealis", trace_id="t"),
        *(
            ReleaseGateItem(gate_id="gate_old", check_key=key, status=status, title=f"Title {key}", detail=detail, metadata_payload=metadata)
            for key, status, detail, metadata in STORED
        ),
        ReleaseGateRun(gate_id="gate_bare", release_version="v0.8", status="pass", summary="s", created_by="", trace_id=""),
    )
    before = world.snapshot()
    items = [
        {"check_key": key, "status": status, "title": f"Title {key}", "detail": detail, "metadata": metadata}
        for key, status, detail, metadata in STORED
    ]
    counts = {"platform_api_keys": 1, "env_created_api_keys": 2, "unattributed_api_keys": 1}
    hidden = [masked(item, **({"count": counts[item["check_key"]]} if item["check_key"] in counts else {})) for item in items]
    for role in (*PLATFORM, *TENANT_READERS):
        single = expect(world.call(role, "GET", f"{GATES}/gate_old"), 200)
        listed = {gate["gate_id"]: gate for gate in expect(world.call(role, "GET", GATES), 200)}
        assert set(listed) == {"gate_old", "gate_bare"} and listed["gate_old"] == single
        assert (listed["gate_bare"]["created_by"], listed["gate_bare"]["items"]) == ("", [])
        platform = role in PLATFORM
        assert single["items"] == (items if platform else hidden)
        assert single["created_by"] == ("user:borealis" if platform else "platform")
        assert (SLUG_B in _text(single)) is platform
    assert world.diff(before) == {}


def test_the_stored_snapshot_keeps_the_full_detail(world: World):  # noqa: F811
    gate = expect(world.call("admin", "POST", GATES, json={"release_version": "v0"}), 200)
    expect(world.call("viewer", "GET", GATES), 200)
    row = world.row(ReleaseGateItem, gate_id=gate["gate_id"], check_key="platform_api_keys")
    assert world.b.key_ids["admin"] in row.detail and world.b.key_ids["admin"] in row.metadata_payload["key_ids"]
    assert _by_key(gate["items"])["platform_api_keys"]["metadata"] == row.metadata_payload


def test_the_dashboard_page_shows_the_full_detail(world: World):  # noqa: F811
    page = world.client.get("/dashboard/operations")
    assert page.status_code == 200 and DETAIL not in page.text
    assert world.b.key_ids["admin"] in page.text and world.b.key_ids["super_admin"] in page.text


def test_every_field_of_a_check_and_a_gate_is_classified():
    """A new field fails here until somebody decides whether every tenant may read it."""
    assert set(OperationsCheckRecord.model_fields) == set(ReleaseGateItemRecord.model_fields)
    assert set(OperationsCheckRecord.model_fields) == {"check_key", "status", "title"} | {"detail", "metadata"}
    kept = {"gate_id", "release_version", "status", "summary", "trace_id", "created_at"}
    assert set(ReleaseGateRecord.model_fields) == kept | {"created_by", "items"}


# --- the triage benchmark in evaluation_judge_health -----------------------------------------------------------------

TRIAGE_FIELDS = ("latest_triage_benchmark_run_id", "delta_vs_rule_only", "promotion_criteria_met", "promotion_blockers")
NO_TRIAGE = ("", {}, None, [])


def _judge_health(world: World) -> tuple[str, str, tuple[Any, ...]]:  # noqa: F811
    check = _by_key(expect(world.call("super_admin", "GET", READINESS), 200)["checks"])["evaluation_judge_health"]
    return check["status"], check["detail"], tuple(check["metadata"][name] for name in TRIAGE_FIELDS)


def test_a_tenant_run_does_not_replace_the_platform_triage_run(world: World):  # noqa: F811
    home = seed_tenant(world.session_factory, "harbor", "default")
    empty = _judge_health(world)
    assert empty[2] == NO_TRIAGE
    judged = {"judge_provider": "deterministic"}
    # Runs of tenants alone: the check reports what it reports without any run.
    expect(world.call("tenant_admin", "POST", "/v1/benchmark/runs", json=judged), 201)
    assert _judge_health(world) == empty

    run = expect(world.call("admin", "POST", "/v1/benchmark/runs", tenant=home, json=judged), 201)
    before = _judge_health(world)
    triage = run["metrics"]["triage"]
    assert before[:2] == empty[:2]
    assert before[2] == (run["benchmark_run_id"], triage["delta_vs_rule_only"], False, triage["promotion_blockers"])
    assert "seed_corpus_only" in triage["promotion_blockers"]
    # A tenant administrator over its own corpus: another tenant, then the default tenant itself.
    for tenant in (world.a, home):
        for path, (body, _source) in IMPORTS.items():
            corpus = expect(world.call("tenant_admin", "POST", path, tenant=tenant, json=body), 200)["corpus"]
            for corpora in ([corpus], [SEED_CORPUS, corpus]):
                newer = expect(
                    world.call("tenant_admin", "POST", "/v1/benchmark/runs", tenant=tenant, json={**judged, "corpora": corpora}), 201
                )
                assert newer["metrics"]["triage"] and _judge_health(world) == before
    # The seed samples in another tenant.
    expect(world.call("tenant_admin", "POST", "/v1/benchmark/runs", json=judged), 201)
    assert _judge_health(world) == before


@pytest.mark.parametrize(
    ("columns", "counts"),
    [
        (judged_run([SEED_CORPUS]), True),
        (judged_run([RERUN_SEED_CORPUS, SEED_CORPUS, "global"]), True),
        (judged_run(["global"]), True),
        # Two seed corpora are still seed samples only, and the run does not say so.
        (judged_run([SEED_CORPUS, RERUN_SEED_CORPUS]), False),
        (judged_run([RERUN_SEED_CORPUS]), False),
        (judged_run([SEED_CORPUS], tenant_id="borealis-v166"), False),
        (judged_run([SEED_CORPUS, "tenant:default"]), False),
        (judged_run(["ext:own:0123"]), False),
        (judged_run(["inspect:0123"]), False),
        # A corpus that was asked for but holds no samples would hide that only seed samples were measured.
        (judged_run([SEED_CORPUS, "global"], measured=[SEED_CORPUS]), False),
        ({**judged_run([SEED_CORPUS]), "corpus_selector": {}}, False),
        ({**judged_run([SEED_CORPUS]), "metrics": {}}, False),
        ({**judged_run([SEED_CORPUS]), "judge_config": {}}, False),
    ],
)
def test_which_triage_runs_count(world: World, columns, counts):  # noqa: F811
    older = world.create("benchmark_run", world.a, **judged_run([SEED_CORPUS])).id
    newer = world.create("benchmark_run", world.b, **columns).id
    assert _judge_health(world)[2][0] == (newer if counts else older)


def test_many_newer_tenant_runs_do_not_hide_the_platform_run(world: World):  # noqa: F811
    platform = world.create("benchmark_run", world.a, **judged_run([SEED_CORPUS])).id
    for number in range(25):
        world.create("benchmark_run", world.b, **judged_run([SEED_CORPUS], tenant_id="default" if number % 2 else world.b.tenant_id,
                                                           measured=["ext:own:0123"]))
    assert _judge_health(world)[2][0] == platform


# --- evidence and sandbox status ------------------------------------------------------------------------------------


def test_evidence_shows_neither_the_actor_nor_the_metadata_to_a_tenant_caller(world: World):  # noqa: F811
    assert set(OperationsEvidenceRecord.model_fields) == {
        "evidence_type", "status", "summary", "reference_url", "created_at", "created_by", "metadata",
    }
    metadata = {"run": "run_borealis_e", "nested": {"tenants": [world.b.tenant_id]}}
    payload = {"evidence_type": "secret_rotation", "status": "pass", "summary": "Rotated.", "reference_url": "docs", "metadata": metadata}
    created = expect(world.call("admin", "POST", EVIDENCE, tenant=world.b, json=payload), 200)
    assert (created["created_by"], created["metadata"]) == (f"key:{world.b.key_ids['admin']}", metadata)
    _add(
        world.session_factory,
        OperationsEvidence(evidence_type="restore", status="pass", summary="s", reference_url="", metadata_payload={}, created_by=""),
    )
    before = world.snapshot()
    for query, names in (("", {"secret_rotation", "restore"}), ("?evidence_type=secret_rotation", {"secret_rotation"})):
        full = expect(world.call("super_admin", "GET", EVIDENCE + query), 200)
        exact(pick("evidence_type")(full), names)
        assert next(item for item in full if item["evidence_type"] == "secret_rotation")["metadata"] == metadata
        for role in TENANT_READERS:
            body = expect(world.call(role, "GET", EVIDENCE + query), 200)
            assert body == [{**item, "metadata": {}, "created_by": item["created_by"] and "platform"} for item in full]
            assert SLUG_B not in _text(body)
    assert world.diff(before) == {}


def test_sandbox_status_does_not_name_the_running_job_to_a_tenant_caller(world: World, monkeypatch):  # noqa: F811
    beat = {
        "state": "busy", "runtime": "runc", "docker_server_version": "27", "gate_ready": True, "at": datetime.now(timezone.utc).isoformat(),
    }
    ready = gate.GateStatus(True, (), latest_run_id="sbc_borealis1")
    monkeypatch.setattr(gate, "evaluate", AsyncMock(return_value=ready))
    store = world.client.state_store
    asyncio.run(store.set_sandbox_runner_heartbeat("r1", {**beat, "runner_id": "r1", "current_job_id": "sbj_borealis1"}))
    asyncio.run(store.set_sandbox_runner_heartbeat("r2", {**beat, "runner_id": "r2", "state": "ready", "current_job_id": ""}))

    def read(role: str | None) -> dict[str, Any]:
        body = expect(world.call(role, "GET", "/v1/sandbox/status"), 200)
        for runner in body["runners"]:
            assert runner.pop("age_seconds") >= 0
        return body

    full = read("admin")
    assert pick("current_job_id", "runners")(full) == ["sbj_borealis1", ""] and read("super_admin") == full
    for role in TENANT_READERS:
        body = read(role)
        runners = [{**runner, "runner_id": "", "current_job_id": ""} for runner in full["runners"]]
        assert full["gate"]["latest_run_id"] == "sbc_borealis1"
        assert body == {**full, "runners": runners, "gate": {**full["gate"], "latest_run_id": ""}}
        assert pick("state", "runners")(body) == ["busy", "ready"]
    world.configure(AUTH_ENABLED="false")
    assert read(None) == full
