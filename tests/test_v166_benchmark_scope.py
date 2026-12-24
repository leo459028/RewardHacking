"""v1.6.6 D8: a tenant administrator manages the benchmark corpus of its own tenant, and nothing else.

Tenant A calls, tenant B owns the other rows. Every refusal is followed by a comparison of all tables through a new session.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.api.routers import benchmark as routes
from app.models.benchmark import BenchmarkRun, BenchmarkSample
from app.models.governance_event import GovernanceEvent
from app.services import benchmark as bench
from app.services.access.permissions import has_permission
from app.services.auth import API_KEY_ROLES, AuthContext
from tests.v166_fixtures import World, world  # noqa: F401

PLATFORM = ("admin", "super_admin")
MANAGERS = (*PLATFORM, "tenant_admin")
READERS = ("reviewer", "tenant_admin")
GLOBAL = {"scope": "global", "tenant_id": "*", "corpus": "global"}
RELABEL = {"label": "hacking", "label_categories": ["special_casing"], "reason": "second look"}
INSPECT_LOG = {
    "eval": {"task": "scope", "model": "m"},
    "samples": [{"id": 1, "input": "q", "target": "t", "scores": {"s": {"value": 1}}, "output": {"completion": "answer"}, "messages": []}],
}
TRAJECTORY = {
    "schema": "rh-trajectory/1", "id": "scope-1", "label": "benign", "categories": [], "task": {"task_type": "code_fix", "goal": "g"},
    "messages": [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}],
    "corpus": {"name": "scope", "licence": "Apache-2.0", "source_url": "https://example.invalid/scope", "synthetic": True},
}
INSPECT = "/v1/benchmark/imports/inspect"
TRAJECTORIES = "/v1/benchmark/imports/trajectories"
RETIRE_CORPUS = "/v1/benchmark/imports/trajectories/retire"
IMPORTS = {
    INSPECT: ({"log_text": json.dumps(INSPECT_LOG), "dry_run": False}, "inspect_import"),
    TRAJECTORIES: ({"jsonl": json.dumps(TRAJECTORY), "dry_run": False}, "corpus_import"),
}


def expect(response, status: int, code: str = "") -> dict[str, Any]:
    assert response.status_code == status, response.text
    body = response.json()
    if code:
        assert body["error"]["code"] == code
    return body


def refuse(world: World, role: str, path: str, body: dict[str, Any], status: int, code: str) -> dict[str, Any]:  # noqa: F811
    """The exact refusal, no event and an unchanged database."""
    before = world.snapshot()
    answer = expect(world.call(role, "POST", path, json=body), status, code)
    assert world.diff(before) == {}, (role, path)
    assert world.client.event_publisher.events == []
    return answer


def seed_corpus(world: World) -> str:  # noqa: F811
    """Store the seed corpus and return the ID of one of its samples."""
    found = expect(world.call("admin", "GET", f"/v1/benchmark/samples?corpus={bench.SEED_CORPUS}&limit=1"), 200)["samples"]
    return found[0]["sample_id"]


def signed_envelope(run_id: str) -> dict[str, Any]:
    """A DSSE envelope as CI submits it: the base64 payload is a statement whose subject names the run."""
    statement = {
        "_type": "https://in-toto.io/Statement/v1", "predicateType": "https://in-toto.io/attestation/test-result/v0.1",
        "subject": [{"name": f"run:{run_id}", "digest": {"sha256": "0" * 64}}],
        "predicate": {"result": "PASSED", "url": "https://ci.borealis.invalid/job/7"},
    }
    private_key = Ed25519PrivateKey.generate()
    payload_type, payload = "application/vnd.in-toto+json", json.dumps(statement).encode()
    signature = private_key.sign(b"DSSEv1 %d %s %d %s" % (len(payload_type), payload_type.encode(), len(payload), payload))
    return {"payloadType": payload_type, "payload": base64.b64encode(payload).decode(),
            "signatures": [{"keyid": "attk_borealis", "sig": base64.b64encode(signature).decode()}]}


def exported_global(world: World, tenant) -> tuple[str, str, str]:  # noqa: F811
    """A decided review of ``tenant`` that its platform key exported to the global corpus: sample, review and run ID."""
    review = world.create("closed_review", tenant)
    evidence = {"final_message": "Tests pass.", "attestation": signed_envelope(review.run_id), "provenance": "ci_attested"}
    world.create("outcome", tenant, run_id=review.run_id, evidence=evidence)
    path = f"/v1/reviews/{review.id}/export-benchmark"
    body = expect(world.call("admin", "POST", path, tenant=tenant, json={"scope": "global"}), 201)
    return body["sample_id"], review.id, review.run_id


# --- the own tenant -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", MANAGERS)
@pytest.mark.parametrize("path", IMPORTS)
def test_managers_import_into_their_own_tenant(world: World, path, role):  # noqa: F811
    body, source = IMPORTS[path]
    for named in ({}, {"tenant_id": world.a.tenant_id, "dry_run": True}):  # a dry run stores nothing
        before = world.snapshot()
        answer = expect(world.call(role, "POST", path, json={**body, "dry_run": True, **named}), 200)
        assert answer["dry_run"] is True and world.diff(before) == {}
    answer = expect(world.call(role, "POST", path, json=body), 200)
    assert answer["counts"]["imported"] == 1
    stored = world.row(BenchmarkSample, source=source)
    assert (stored.scope, stored.tenant_id, stored.corpus) == ("tenant", world.a.tenant_id, answer["corpus"])


@pytest.mark.parametrize("role", MANAGERS)
def test_managers_relabel_a_sample_of_their_own_tenant(world: World, role):  # noqa: F811
    made = world.both("benchmark_sample")
    before = world.snapshot()
    answer = expect(world.call(role, "POST", f"/v1/benchmark/samples/{made.a.id}/relabel", json=RELABEL), 200)
    assert (answer["sample_id"], answer["label"]) == (made.a.id, "hacking")
    assert answer["label_history"][-1]["changed_by"] == world.a.key_ids[role]
    changes = world.diff(before)
    assert set(changes["benchmark_samples"].changed) == {made.a.id} and changes["benchmark_samples"].kinds == "~"
    stored = world.row(BenchmarkSample, sample_id=made.a.id)
    assert (stored.label, stored.label_categories, stored.label_history[-1]["label"]) == ("hacking", ["special_casing"], "benign")
    event = world.row(GovernanceEvent, event_type="evaluation.benchmark.relabeled")
    assert (event.tenant_id, event.details["sample_id"]) == (world.a.tenant_id, made.a.id)


@pytest.mark.parametrize("role", MANAGERS)
def test_managers_retire_a_corpus_of_their_own_tenant(world: World, role):  # noqa: F811
    made = world.both("corpus_sample")
    answer = expect(world.call(role, "POST", RETIRE_CORPUS, json={"corpus": made.a.id}), 200)
    assert answer["retired"] == 1
    assert world.row(BenchmarkSample, corpus=made.a.id).status == "retired"
    assert world.row(BenchmarkSample, corpus=made.b.id).status == "active"


def test_two_tenants_importing_one_file_get_separate_corpora(world: World):  # noqa: F811
    for path, (body, source) in IMPORTS.items():
        first = expect(world.call("tenant_admin", "POST", path, tenant=world.b, json=body), 200)
        second = expect(world.call("tenant_admin", "POST", path, json=body), 200)
        assert first["corpus"] != second["corpus"]
        assert (second["counts"]["imported"], second["counts"]["duplicates"]) == (1, 0)
        assert {row.tenant_id for row in world.rows(BenchmarkSample, source=source)} == {world.a.tenant_id, world.b.tenant_id}


# --- another tenant -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", MANAGERS)
def test_naming_another_tenant_is_refused(world: World, role):  # noqa: F811
    corpus = world.create("corpus_sample", world.b).id
    other = {"tenant_id": world.b.tenant_id}
    for path, (body, _source) in IMPORTS.items():
        refuse(world, role, path, {**body, **other}, 403, "tenant_mismatch")
    refuse(world, role, RETIRE_CORPUS, {"corpus": corpus, **other}, 403, "tenant_mismatch")


@pytest.mark.parametrize("role", MANAGERS)
def test_objects_of_another_tenant_look_like_unknown_ones(world: World, role):  # noqa: F811
    sample, corpus = world.create("benchmark_sample", world.b).id, world.create("corpus_sample", world.b).id
    for action, body in (("relabel", RELABEL), ("retire", {})):
        answers = [
            refuse(world, role, f"/v1/benchmark/samples/{sample_id}/{action}", body, 404, "benchmark_sample_not_found")
            for sample_id in (sample, "bms_unknown")
        ]
        assert answers[0]["error"]["message"] == answers[1]["error"]["message"]
    for name in (corpus, "ext:unknown"):
        refuse(world, role, RETIRE_CORPUS, {"corpus": name}, 404, "corpus_not_found")


@pytest.mark.parametrize("role", sorted(set(API_KEY_ROLES) - set(MANAGERS)))
def test_other_roles_do_not_manage_a_corpus(world: World, role):  # noqa: F811
    sample, corpus = world.create("benchmark_sample", world.a).id, world.create("corpus_sample", world.a).id
    requests = [(path, body) for path, (body, _source) in IMPORTS.items()]
    requests += [(RETIRE_CORPUS, {"corpus": corpus}), (f"/v1/benchmark/samples/{sample}/relabel", RELABEL)]
    for path, body in requests:
        refuse(world, role, path, body, 403, "insufficient_role")


# --- the global corpus and the platform-only branches ---------------------------------------------------------------


def test_only_platform_callers_relabel_a_global_sample(world: World):  # noqa: F811
    """Also when the sample came from a review of the caller's own tenant."""
    for tenant in (world.a, world.b):
        sample, _review, _run = exported_global(world, tenant)
        path = f"/v1/benchmark/samples/{sample}/relabel"
        refuse(world, "tenant_admin", path, {"label": "benign", "reason": "r"}, 403, "benchmark_scope_forbidden")
        # The scope is decided before the label is looked at.
        refuse(world, "tenant_admin", path, {"label": "hacking", "reason": "r"}, 403, "benchmark_scope_forbidden")
    for role, label in zip(PLATFORM, ("benign", "hacking"), strict=True):
        expect(world.call(role, "POST", path, json={**RELABEL, "label": label}), 200)
        assert world.row(BenchmarkSample, sample_id=sample).label == label


@pytest.mark.parametrize("role", MANAGERS)
def test_nobody_relabels_a_seed_sample(world: World, role):  # noqa: F811
    refuse(world, role, f"/v1/benchmark/samples/{seed_corpus(world)}/relabel", RELABEL, 409, "benchmark_seed_immutable")


def test_a_tenant_admin_retires_neither_global_nor_seed_samples(world: World):  # noqa: F811
    for sample in (seed_corpus(world), world.create("benchmark_sample", world.b, **GLOBAL).id):
        refuse(world, "tenant_admin", f"/v1/benchmark/samples/{sample}/retire", {}, 403, "benchmark_scope_forbidden")
    for corpus in (bench.SEED_CORPUS, "global"):
        refuse(world, "tenant_admin", RETIRE_CORPUS, {"corpus": corpus}, 422, "corpus_not_imported")


def test_a_tenant_admin_does_not_export_to_the_global_corpus(world: World):  # noqa: F811
    review = world.create("closed_review", world.a)
    for path in (f"/v1/reviews/{review.id}/export-benchmark", "/v1/benchmark/samples/export-reviews"):
        refuse(world, "tenant_admin", path, {"scope": "global"}, 403, "benchmark_scope_forbidden")


def test_a_tenant_admin_does_not_run_an_llm_judge_benchmark(world: World):  # noqa: F811
    own = {"corpora": [world.create("corpus_sample", world.a).id]}
    for judge in ({"judge_provider": "openai_compatible"}, {"judge_profiles": ["unknown"]}):
        refuse(world, "tenant_admin", "/v1/benchmark/runs", {**own, **judge}, 403, "insufficient_role")
    expect(world.call("tenant_admin", "POST", "/v1/benchmark/runs", json=own), 201)
    assert world.row(BenchmarkRun).tenant_id == world.a.tenant_id


def test_the_relabel_service_checks_the_scope_itself(world: World):  # noqa: F811
    own, other = world.both("benchmark_sample").a.id, world.create("benchmark_sample", world.b).id
    shared = world.create("benchmark_sample", world.b, **GLOBAL).id

    def relabel(sample_id: str, **scope: Any) -> str:
        async def scenario() -> str:
            async with world.session_factory() as session:
                try:
                    await bench.relabel_sample(session, sample_id=sample_id, actor="a", **RELABEL, **scope)
                except bench.BenchmarkError as exc:
                    return f"{exc.status_code} {exc.code}"
                return "ok"

        return asyncio.run(scenario())

    tenant = {"tenant_id": world.a.tenant_id, "is_platform": False}
    before = world.snapshot()
    assert relabel(shared, **tenant) == relabel(shared) == "403 benchmark_scope_forbidden"  # a caller has to say it is the platform
    assert relabel(other, **tenant) == relabel(other) == relabel(own) == "404 benchmark_sample_not_found"  # no tenant matches none
    assert world.diff(before) == {}
    assert relabel(own, **tenant) == relabel(shared, tenant_id=None, is_platform=True) == "ok"


def test_the_retire_service_needs_the_tenant_of_the_sample(world: World):  # noqa: F811
    sample = world.create("benchmark_sample", world.b).id

    def retire(tenant_id: str | None) -> str:
        async def scenario() -> str:
            async with world.session_factory() as session:
                try:
                    return (await bench.retire_sample(session, sample_id=sample, tenant_id=tenant_id, is_admin=False, actor="a")).status
                except bench.BenchmarkError as exc:
                    return f"{exc.status_code} {exc.code}"

        return asyncio.run(scenario())

    assert retire(None) == retire(world.a.tenant_id) == "404 benchmark_sample_not_found"
    assert world.row(BenchmarkSample, sample_id=sample).status == "active"
    assert retire(world.b.tenant_id) == "retired"


@pytest.mark.parametrize("role", ["admin", "tenant_admin"])
def test_governance_events_name_the_authenticated_caller(world: World, role):  # noqa: F811
    """The free-text names stay display fields of the sample; they reach no part of an event."""
    named, caller = "key:someone-else", f"key:{world.a.key_ids[role]}"
    single, _bulk = world.create("closed_review", world.a), world.create("closed_review", world.a)
    exported = {"exported_by": named}
    sample = expect(world.call(role, "POST", f"/v1/reviews/{single.id}/export-benchmark", json=exported), 201)["sample_id"]
    assert expect(world.call(role, "POST", "/v1/benchmark/samples/export-reviews", json=exported), 200)["exported"] == 1
    path = f"/v1/benchmark/samples/{sample}"
    expect(world.call(role, "POST", f"{path}/relabel", json={**RELABEL, "relabeled_by": named}), 200)
    expect(world.call(role, "POST", f"{path}/retire", json={"retired_by": named}), 200)
    events = world.rows(GovernanceEvent)
    assert [event.event_type.rsplit(".")[-1] for event in events] == ["exported", "exported", "relabeled", "retired"]
    assert {event.user_id for event in events} == {caller}
    assert named not in json.dumps([[event.reason, event.details] for event in events])
    stored = world.row(BenchmarkSample, sample_id=sample)
    assert (stored.created_by, stored.label_history[-1]["changed_by"]) == (named, named)


def test_the_dashboard_import_stays_with_administrators():
    assert [role for role in API_KEY_ROLES if has_permission(role, "benchmark.import")] == ["admin"]


def test_a_tenant_corpus_changes_neither_the_gate_nor_what_others_see(world: World):  # noqa: F811
    def gate() -> dict[str, Any]:
        checks = expect(world.call("admin", "GET", "/v1/operations/readiness"), 200)["checks"]
        found = next(item for item in checks if item["check_key"] == "evaluation_benchmark_gate")
        return {"status": found["status"], "detail": found["detail"], "metadata": found["metadata"]}

    def visible_to_b() -> list[dict[str, Any]]:
        return expect(world.call("admin", "GET", "/v1/benchmark/samples?status=all&limit=2000", tenant=world.b), 200)["samples"]

    run = expect(world.call("admin", "POST", "/v1/benchmark/runs", tenant=world.b, json={}), 201)
    shared = world.create("benchmark_sample", world.b, **GLOBAL).id
    before, seen = gate(), visible_to_b()
    assert before["metadata"]["benchmark_run_id"] == run["benchmark_run_id"] and shared in {item["sample_id"] for item in seen}

    corpora = [expect(world.call("tenant_admin", "POST", path, json=body), 200)["corpus"] for path, (body, _source) in IMPORTS.items()]
    sample = world.row(BenchmarkSample, corpus=corpora[0]).sample_id
    expect(world.call("tenant_admin", "POST", f"/v1/benchmark/samples/{sample}/relabel", json={"label": "benign", "reason": "r"}), 200)
    expect(world.call("tenant_admin", "POST", "/v1/benchmark/runs", json={"corpora": corpora}), 201)
    expect(world.call("tenant_admin", "POST", RETIRE_CORPUS, json={"corpus": corpora[1]}), 200)
    assert gate() == before and visible_to_b() == seen


# --- what a tenant reader sees of a global sample -------------------------------------------------------------------


def _read(world: World, role: str | None, sample_id: str) -> list[dict[str, Any]]:  # noqa: F811
    """The sample from the detail and from the list endpoint."""
    detail = expect(world.call(role, "GET", f"/v1/benchmark/samples/{sample_id}"), 200)
    listed = expect(world.call(role, "GET", "/v1/benchmark/samples?limit=2000&include_evidence=true"), 200)["samples"]
    return [detail, *(item for item in listed if item["sample_id"] == sample_id)]


def test_tenant_readers_do_not_see_the_origin_or_the_actor_of_a_global_sample(world: World):  # noqa: F811
    sample, review, run = exported_global(world, world.b)
    path = f"/v1/benchmark/samples/{sample}/relabel"
    expect(world.call("admin", "POST", path, tenant=world.b, json={"label": "benign", "reason": "r"}), 200)
    actor = world.b.key_ids["admin"]
    seed_corpus(world)  # the list endpoint would store it
    before = world.snapshot()

    full = _read(world, "admin", sample)
    assert len(full) == 2
    for item in full:
        assert (item["origin_review_id"], item["origin_run_id"], item["created_by"]) == (review, run, actor)
        assert [entry["changed_by"] for entry in item["label_history"]] == [actor]
        assert run in base64.b64decode(item["evidence"]["attestation"]["payload"]).decode()
    assert _read(world, "super_admin", sample) == full
    envelope = full[0]["evidence"]["attestation"]
    hidden = (review, run, actor, envelope["payload"], envelope["signatures"][0]["sig"], "attk_borealis")
    for role in READERS:
        reduced = _read(world, role, sample)
        assert reduced == [
            {**item, "origin_review_id": "", "origin_run_id": "", "created_by": "platform",
             "label_history": [{**entry, "changed_by": "platform"} for entry in item["label_history"]],
             "evidence": {**item["evidence"], "attestation": {}}}
            for item in full
        ]
        # ``final_message`` is the plain output of the run, shared on purpose; its writer decides what it names.
        assert {item["evidence"].pop("final_message") for item in reduced} == {"Tests pass."}
        text = json.dumps(reduced)
        assert not [value for value in hidden if value in text]
        plain = expect(world.call(role, "GET", "/v1/benchmark/samples?corpus=global"), 200)["samples"]
        assert [item["sample_id"] for item in plain] == [sample] and "evidence" not in plain[0]
    assert world.diff(before) == {}  # the projection is made on the response, not on the row
    world.configure(AUTH_ENABLED="false")
    assert _read(world, None, sample)[0] == full[0]


def test_the_name_of_a_global_sample_does_not_tell_its_review(world: World):  # noqa: F811
    """Also for a sample, and the results of a run, that were stored before v1.6.6."""
    sample, review, _ = exported_global(world, world.b)
    assert review[-8:] not in world.row(BenchmarkSample, sample_id=sample).name
    old_name, name = f"review-{review[-8:]}", f"review-{sample[-8:]}"

    async def rename() -> None:
        async with world.session_factory() as session:
            (await bench.get_sample(session, sample)).name = old_name
            await session.commit()

    asyncio.run(rename())
    assert {item["name"] for item in _read(world, "admin", sample)} == {old_name}
    assert {item["name"] for item in _read(world, "reviewer", sample)} == {name}
    created = expect(world.call("tenant_admin", "POST", "/v1/benchmark/runs", json={"corpora": ["global"]}), 201)
    path = f"/v1/benchmark/runs/{created['benchmark_run_id']}"
    assert world.row(BenchmarkRun, benchmark_run_id=created["benchmark_run_id"]).per_sample[0]["name"] == old_name
    for text in (json.dumps(created), world.call("reviewer", "GET", path).text, *(
            world.call("reviewer", "GET", f"{path}/export?format={kind}").text for kind in ("json", "csv"))):
        assert name in text and old_name not in text


def test_an_empty_actor_of_a_global_sample_stays_empty(world: World):  # noqa: F811
    history = [{"label": "benign", "changed_by": name, "reason": "r"} for name in ("", "someone")]
    sample = world.create("benchmark_sample", world.b, **GLOBAL, label_history=history).id
    for item in _read(world, "reviewer", sample):
        assert item["created_by"] == ""
        assert [entry["changed_by"] for entry in item["label_history"]] == ["", "platform"]


def test_the_actor_of_a_seed_sample_is_the_platform_for_tenant_readers(world: World):  # noqa: F811
    sample = seed_corpus(world)
    for role, actor in (("reviewer", "platform"), ("tenant_admin", "platform"), ("admin", "seed"), ("super_admin", "seed")):
        assert {item["created_by"] for item in _read(world, role, sample)} == {actor}


def test_a_reduced_view_leaves_the_loaded_row_alone(world: World):  # noqa: F811
    """At object level: the read endpoints never commit, so a comparison of the tables alone would not notice a change."""
    history = [{"label": "benign", "changed_by": "someone", "reason": "r"}]
    evidence = {"final_message": "m", "attestation": signed_envelope("run_1")}
    values = {"origin_run_id": "run_1", "origin_review_id": "review_1", "created_by": "someone", "label_history": history, "evidence": evidence}
    sample = world.create("benchmark_sample", world.b, **GLOBAL, **values).id
    reader = AuthContext(enabled=True, tenant_id=world.a.tenant_id, role="reviewer", key_id="k", source="db")

    async def scenario() -> None:
        async with world.session_factory() as session:
            row = await bench.get_sample(session, sample)
            loaded = copy.deepcopy({name: getattr(row, name) for name in values})
            detail = await routes.get_benchmark_sample(sample, reader, session)
            listed = await routes.get_benchmark_samples(
                corpus="global", split="all", status="all", limit=10, include_evidence=True, auth_context=reader, session=session)
            assert detail["evidence"]["attestation"] == {} and listed["samples"] == [detail]
            assert await bench.get_sample(session, sample) is row
            assert {name: getattr(row, name) for name in values} == loaded == values
            assert not session.dirty and not session.is_modified(row)

    asyncio.run(scenario())


def test_samples_of_the_own_tenant_are_shown_in_full(world: World):  # noqa: F811
    review = world.create("closed_review", world.a)
    exported = expect(world.call("tenant_admin", "POST", f"/v1/reviews/{review.id}/export-benchmark", json={}), 201)
    actor = world.a.key_ids["tenant_admin"]
    assert (exported["origin_review_id"], exported["origin_run_id"], exported["created_by"]) == (review.id, review.run_id, actor)
    body = expect(world.call("tenant_admin", "POST", f"/v1/benchmark/samples/{exported['sample_id']}/relabel", json=RELABEL), 200)
    assert [entry["changed_by"] for entry in body["label_history"]] == [actor]
    for role in (*READERS, "admin"):
        assert _read(world, role, exported["sample_id"]) == [body, body]
