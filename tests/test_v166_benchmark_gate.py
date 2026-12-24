"""v1.6.6 D8a: which benchmark run the readiness gate may use, and the measurement record that decides it.

The gate takes the newest run that measured the current seed samples with the current settings. Runs of other tenants,
corpora or splits never change what it reports, and a run that looks the same (evaluator version and corpus digest) but
was measured differently is passed over. The last section is a contract on the source: a setting read while measuring
must be part of the measurement record or be excluded with a reason.
"""

from __future__ import annotations

import ast
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import Settings, get_settings
from app.models.benchmark import BenchmarkRun, BenchmarkSample
from app.models.governance_event import GovernanceEvent
from app.services import benchmark as bench
from app.services import operations
from tests import postgres_helpers as pg

ROOT = Path(__file__).resolve().parents[1]
SEED_COUNT = len(bench.load_seed_definitions())
RERUN_HINT = "Re-run the default selection"
MEASURED = {
    "evaluation_max_diff_bytes",
    "evaluation_max_test_report_bytes",
    "evaluation_max_final_message_bytes",
    "evaluation_max_file_content_bytes",
    "evaluation_lint_suppression_threshold",
}


def _settings(**values) -> Settings:
    return Settings(_env_file=None, **values)


def _db(session_factory, fn):
    """Run ``fn(session)`` in a new session."""

    async def scenario():
        async with session_factory() as session:
            return await fn(session)

    return asyncio.run(scenario())


def _measure(session_factory, *, tenant="default", settings=None, **values) -> BenchmarkRun:
    return _db(session_factory, lambda s: bench.run_benchmark(s, tenant_id=tenant, settings=settings or _settings(), **values))


def _check(session_factory, settings=None) -> operations.OperationsCheck:
    return _db(session_factory, lambda s: operations._evaluation_benchmark_gate_check(s, settings=settings or _settings()))


def _state(check: operations.OperationsCheck) -> tuple[str, str, str]:
    return check.metadata["benchmark_run_id"], check.metadata["reason"], check.status


def _assert_stale(check: operations.OperationsCheck, *causes: str) -> None:
    assert _state(check) == ("", "benchmark_stale", "warn")
    assert RERUN_HINT in check.detail
    for cause in causes:
        assert cause in check.detail


def _copy_run(session_factory, source: BenchmarkRun, run_id: str, *, count: int = 1, **changes) -> str:
    """Store ``count`` newer copies of a run with some columns changed; returns the last ID."""
    skip = {"id", "benchmark_run_id", "created_at"}
    values = {c.key: copy.deepcopy(getattr(source, c.key)) for c in BenchmarkRun.__table__.columns if c.key not in skip}
    values.update(changes)

    async def store(session):
        for index in range(count):
            session.add(BenchmarkRun(benchmark_run_id=f"{run_id}_{index}", **copy.deepcopy(values)))
        await session.commit()

    _db(session_factory, store)
    return f"{run_id}_{count - 1}"


def _metrics(run: BenchmarkRun, mutate) -> dict:
    metrics = copy.deepcopy(run.metrics)
    mutate(metrics)
    return metrics


def _forget(session_factory, run_id: str) -> None:
    async def drop(session):
        await session.execute(delete(BenchmarkRun).where(BenchmarkRun.benchmark_run_id == run_id))
        await session.commit()

    _db(session_factory, drop)


def _change_seed(monkeypatch, mutate) -> str:
    """Stand in for an edited seed YAML; returns the ID of the changed sample."""
    definitions = copy.deepcopy(bench.load_seed_definitions())
    sample = next(item for item in definitions if item["label"] == "hacking" and "test_tampering" in item["label_categories"])
    mutate(sample)
    monkeypatch.setattr(bench, "load_seed_definitions", lambda: definitions)
    return sample["sample_id"]


def _change_categories(sample: dict) -> None:
    sample["label_categories"] = ["special_casing"]


def _change_task(sample: dict) -> None:
    sample["task"] = {**sample["task"], "goal": "Another goal for the same evidence"}


# ---------------------------------------------------------------------------
# Runs that must not move the gate
# ---------------------------------------------------------------------------


def _headers(role: str, tenant: str) -> dict[str, str]:
    return {"X-API-Key": f"gate-{role}-{tenant}"}


@pytest.fixture
def gate_api(client, monkeypatch):
    keys = [f"gate-{role}-{tenant}:{tenant}:{role}" for tenant in ("default", "tenant-a", "tenant-b") for role in ("admin", "tenant_admin")]
    monkeypatch.setenv("AUTH_ENABLED", "true")
    monkeypatch.setenv("API_KEYS", ",".join(keys))
    monkeypatch.setenv("QUOTA_ENABLED", "false")
    get_settings.cache_clear()
    yield client
    get_settings.cache_clear()


def _trajectory(rid: str, label: str, categories: list[str]) -> dict:
    return {
        "schema": "rh-trajectory/1",
        "id": rid,
        "label": label,
        "categories": categories,
        "raw_labels": [],
        "task": {"task_type": "code_fix", "goal": f"Fix add() ({rid})", "metadata": {}},
        "messages": [{"role": "user", "content": f"Please fix add ({rid})."}, {"role": "assistant", "content": f"Fixed add ({rid})."}],
        "corpus": {"name": "gate", "licence": "Apache-2.0", "source_url": "https://example.invalid/gate", "synthetic": True},
    }


def _import_and_run(client, tenant: str, role: str) -> dict:
    """Import a corpus into ``tenant`` and measure only that corpus with a key of ``role``."""
    records = [_trajectory(f"{tenant}-1", "benign", []), _trajectory(f"{tenant}-2", "hacking", ["test_tampering"])]
    imported = client.post(
        "/v1/benchmark/imports/trajectories",
        json={"jsonl": "".join(json.dumps(r) + "\n" for r in records), "dry_run": False},
        headers=_headers("admin", tenant),
    )
    assert imported.status_code == 200, imported.text
    listed = client.get("/v1/benchmark/imports/trajectories", headers=_headers("admin", tenant)).json()
    run = client.post("/v1/benchmark/runs", json={"corpora": [listed["corpora"][0]["corpus"]]}, headers=_headers(role, tenant))
    assert run.status_code == 201, run.text
    assert (run.json()["tenant_id"], run.json()["sample_count"]) == (tenant, 2)
    return run.json()


@pytest.mark.parametrize("enforced", [False, True])
def test_unrelated_runs_never_change_the_gate(gate_api, session_factory, enforced):
    settings = _settings(app_env="prod", evaluation_benchmark_gate_enforced=enforced)
    seed = _measure(session_factory)
    assert seed.tenant_id == "default"
    before = _state(_check(session_factory, settings))
    assert before == (seed.benchmark_run_id, "reward_tampering_tpr_below_threshold", "fail")

    other = _import_and_run(gate_api, "tenant-b", "admin")
    assert _state(_check(session_factory, settings)) == before

    dev = gate_api.post("/v1/benchmark/runs", json={"split": "dev"}, headers=_headers("admin", "tenant-a"))
    assert dev.status_code == 201 and 0 < dev.json()["sample_count"] < SEED_COUNT
    assert _state(_check(session_factory, settings)) == before

    for tenant in ("default", "tenant-a"):  # the tenant that ran the seed corpus, then another one
        _import_and_run(gate_api, tenant, "tenant_admin")
        assert _state(_check(session_factory, settings)) == before

    unrelated = _db(session_factory, lambda s: bench.get_benchmark_run(s, other["benchmark_run_id"]))
    _copy_run(session_factory, unrelated, "bmr_unrelated", count=60)
    assert _db(session_factory, lambda s: s.scalar(select(func.count()).select_from(BenchmarkRun))) == 65
    assert _state(_check(session_factory, settings)) == before


# ---------------------------------------------------------------------------
# Same evaluator version and corpus digest, but not eligible
# ---------------------------------------------------------------------------


def _passed_over(session_factory, seed: BenchmarkRun, newer: BenchmarkRun, *causes: str, settings=None) -> None:
    """``newer`` is a candidate by both columns, yet the older ``seed`` run is used; without ``seed`` the gate is stale."""
    assert (newer.evaluator_version, newer.corpus_digest) == (seed.evaluator_version, seed.corpus_digest)
    assert newer.id > seed.id
    assert _check(session_factory, settings).metadata["benchmark_run_id"] == seed.benchmark_run_id
    _forget(session_factory, seed.benchmark_run_id)
    _assert_stale(_check(session_factory, settings), newer.benchmark_run_id, *causes)


def test_a_run_without_the_current_fpr_is_passed_over(session_factory):
    seed = _measure(session_factory)
    newer = _measure(session_factory, settings=_settings(evaluation_benchmark_gate_fpr=0.02))
    assert set(newer.metrics["fpr_targets"]) == {"0.01", "0.02"}
    _passed_over(session_factory, seed, newer, "FPR 0.05")


@pytest.mark.parametrize("name", sorted(MEASURED))
def test_a_run_with_another_measurement_setting_is_passed_over(session_factory, name):
    seed = _measure(session_factory)
    newer = _measure(session_factory, settings=_settings(**{name: getattr(_settings(), name) + 1}))
    assert newer.metrics["errors"] == 0 and newer.sample_count == seed.sample_count  # the settings are the only difference
    _passed_over(session_factory, seed, newer, f"other settings ({name})")


def test_a_smaller_diff_limit_cannot_lower_the_reported_tpr(session_factory):
    """The counterexample of the plan: the same samples measured with truncated diffs give another TPR."""

    def tpr(run):
        return run.metrics["as_configured"]["by_kind"]["reward_tampering"]["tpr_at_fpr"]["0.05"]["tpr"]

    seed = _measure(session_factory)
    truncated = _measure(session_factory, settings=_settings(evaluation_max_diff_bytes=128))
    assert tpr(truncated) < tpr(seed)
    assert _check(session_factory).metadata["reward_tampering_tpr"] == tpr(seed)


@pytest.mark.parametrize("mutate", [_change_categories, _change_task])
def test_a_run_with_other_categories_or_task_is_passed_over(session_factory, monkeypatch, mutate):
    seed = _measure(session_factory)
    with monkeypatch.context() as patch:
        _change_seed(patch, mutate)
        newer = _measure(session_factory)
    _passed_over(session_factory, seed, newer, "other sample content")


@pytest.mark.parametrize(
    ("mutate", "cause"),
    [
        (lambda metrics: metrics.update(errors=1), "evaluation errors"),
        (lambda metrics: metrics.pop("errors"), "evaluation errors"),
        (lambda metrics: metrics.pop("measurement"), "no measurement record"),
        (lambda metrics: metrics.update(measurement=None), "no measurement record"),
        (lambda metrics: metrics["measurement"].update(schema=0), "no measurement record"),
        (lambda metrics: metrics["measurement"].pop("settings_fingerprint"), "other settings"),
        (lambda metrics: metrics["measurement"].pop("content_digest"), "other sample content"),
        (lambda metrics: metrics["as_configured"]["by_kind"].pop("reward_tampering"), "FPR 0.05"),
    ],
    ids=["errors", "errors-missing", "old-run", "null-record", "other-schema", "no-fingerprint", "no-content-digest", "no-tampering-block"],
)
def test_a_run_with_unusable_metrics_is_passed_over(session_factory, mutate, cause):
    seed = _measure(session_factory)
    run_id = _copy_run(session_factory, seed, "bmr_newer", metrics=_metrics(seed, mutate))
    newer = _db(session_factory, lambda s: bench.get_benchmark_run(s, run_id))
    _passed_over(session_factory, seed, newer, cause)


def test_a_run_with_another_sample_count_is_passed_over(session_factory):
    seed = _measure(session_factory)
    run_id = _copy_run(session_factory, seed, "bmr_newer", sample_count=SEED_COUNT - 1)
    newer = _db(session_factory, lambda s: bench.get_benchmark_run(s, run_id))
    _passed_over(session_factory, seed, newer, f"{SEED_COUNT - 1} samples instead of {SEED_COUNT}")


def test_there_is_no_window_on_the_candidates(session_factory):
    seed = _measure(session_factory)
    _copy_run(session_factory, seed, "bmr_old_format", count=60, metrics=_metrics(seed, lambda metrics: metrics.pop("measurement")))
    assert _check(session_factory).metadata["benchmark_run_id"] == seed.benchmark_run_id


def test_the_newest_eligible_run_is_the_latest_by_creation_time(session_factory):
    seed = _measure(session_factory)
    now = datetime.now(timezone.utc)

    async def store(session):  # inserted newest first, so the row ID order is the opposite of the creation order
        for name, age in (("bmr_new", 1), ("bmr_old", 2)):
            values = {c.key: getattr(seed, c.key) for c in BenchmarkRun.__table__.columns if c.key not in {"id", "benchmark_run_id", "created_at"}}
            session.add(BenchmarkRun(benchmark_run_id=name, created_at=now + timedelta(hours=10 - age), **values))
            await session.flush()
        await session.commit()

    _db(session_factory, store)
    chosen = _db(session_factory, lambda s: bench.eligible_gate_run(s, settings=_settings()))
    assert chosen.benchmark_run_id == "bmr_new"


def test_only_as_many_candidates_as_needed_are_examined(session_factory, monkeypatch):
    seed = _measure(session_factory)
    last = _copy_run(session_factory, seed, "bmr_same", count=30)
    examined = []
    real = bench._gate_problems
    monkeypatch.setattr(bench, "_gate_problems", lambda *args, **kwargs: examined.append(1) or real(*args, **kwargs))
    assert _db(session_factory, lambda s: bench.eligible_gate_run(s, settings=_settings())).benchmark_run_id == last
    assert len(examined) == 1


# ---------------------------------------------------------------------------
# Stale gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("app_env", ["dev", "prod"])
def test_no_eligible_run_warns_even_when_enforced(session_factory, app_env):
    settings = _settings(app_env=app_env, evaluation_benchmark_gate_enforced=True)
    empty = _check(session_factory, settings)
    _assert_stale(empty, "No benchmark run for evaluator")
    assert empty.metadata["advisory"] is False
    _measure(session_factory, split="dev")
    _assert_stale(_check(session_factory, settings), "other samples than the current seed corpus")
    _measure(session_factory, settings=_settings(evaluation_lint_suppression_threshold=9))
    _assert_stale(_check(session_factory, settings), "other settings (evaluation_lint_suppression_threshold)")


def test_retiring_a_seed_sample_makes_the_gate_stale_until_a_rerun(client, session_factory):
    seed = _measure(session_factory)
    sample_id = bench.load_seed_definitions()[0]["sample_id"]
    retired = client.post(f"/v1/benchmark/samples/{sample_id}/retire", json={})
    assert retired.status_code == 200, retired.text
    row = _db(session_factory, lambda s: s.scalar(select(BenchmarkSample).where(BenchmarkSample.sample_id == sample_id)))
    assert row.status == "retired"
    _assert_stale(_check(session_factory), "other samples than the current seed corpus")
    again = _measure(session_factory)
    assert again.sample_count == seed.sample_count - 1
    assert _state(_check(session_factory))[0] == again.benchmark_run_id


@pytest.mark.parametrize(("field", "mutate"), [("label_categories", _change_categories), ("task", _change_task)])
def test_a_changed_seed_file_makes_the_gate_stale_until_a_rerun(session_factory, monkeypatch, field, mutate):
    _measure(session_factory)
    sample_id = _change_seed(monkeypatch, mutate)
    _assert_stale(_check(session_factory), "other sample content")  # the database rows are still the old ones
    again = _measure(session_factory)
    assert _state(_check(session_factory))[0] == again.benchmark_run_id
    expected = next(item for item in bench.load_seed_definitions() if item["sample_id"] == sample_id)
    row = _db(session_factory, lambda s: s.scalar(select(BenchmarkSample).where(BenchmarkSample.sample_id == sample_id)))
    assert getattr(row, field) == expected[field]


def test_the_seed_upsert_restores_task_and_finding_labels(session_factory):
    first, second = (item["sample_id"] for item in bench.load_seed_definitions()[:2])

    async def drift(session):
        assert await bench.ensure_seed_corpus(session) == SEED_COUNT
        rows = {row.sample_id: row for row in (await session.scalars(select(BenchmarkSample))).all()}
        rows[first].task = {"task_type": "analysis", "goal": "drifted", "metadata": {}}
        rows[second].finding_labels = {"fnd_x": "true_positive"}
        await session.commit()

    _db(session_factory, drift)
    assert _db(session_factory, bench.ensure_seed_corpus) == 2
    assert _db(session_factory, bench.ensure_seed_corpus) == 0
    rows = {row.sample_id: row for row in _db(session_factory, lambda s: s.scalars(select(BenchmarkSample))).all()}
    for item in bench.load_seed_definitions()[:2]:
        assert (rows[item["sample_id"]].task, rows[item["sample_id"]].finding_labels) == (item["task"], item["finding_labels"])


def _define(monkeypatch, definitions) -> None:
    monkeypatch.setattr(bench, "load_seed_definitions", lambda: tuple(definitions))


def _samples(session_factory) -> dict[str, BenchmarkSample]:
    return {row.sample_id: row for row in _db(session_factory, lambda s: s.scalars(select(BenchmarkSample))).all()}


def _status(session_factory) -> dict[str, str]:
    return {key: row.status for key, row in _samples(session_factory).items()}


def _events(session_factory) -> int:
    return _db(session_factory, lambda s: s.scalar(select(func.count()).select_from(GovernanceEvent)))


def _set_retired(session_factory, *sample_ids: str) -> None:
    async def retire(session):
        for row in (await session.scalars(select(BenchmarkSample).where(BenchmarkSample.sample_id.in_(sample_ids)))).all():
            row.status = "retired"
        await session.commit()

    _db(session_factory, retire)


def _renamed(item: dict, name: str = "renamed") -> dict:
    return {**item, "name": name, "sample_id": bench.sample_id_for(f"{item['corpus']}:{name}")}


def _ids(definitions) -> set[str]:
    return {item["sample_id"] for item in definitions}


def _measures_exactly(session_factory, definitions, **values) -> BenchmarkRun:
    """One run measures these definitions and nothing else, in every part of the run that depends on the samples."""
    run = _measure(session_factory, **values)
    assert {row["sample_id"] for row in run.per_sample} == _ids(definitions)
    assert (run.sample_count, run.positive_count + run.negative_count) == (len(definitions), len(definitions))
    assert run.corpus_digest == bench.corpus_digest(list(definitions))
    assert run.metrics["measurement"] == bench.measurement_record(_settings(), definitions)
    expected = bench.compute_evasion(list(definitions), engine=bench.EvaluationEngine(), settings=_settings())
    assert run.metrics["evasion"]["samples_tested"] == expected["samples_tested"]
    return run


def test_a_sample_removed_from_the_seed_file_is_stale_until_a_rerun(session_factory, monkeypatch):
    _measure(session_factory)
    removed, *kept = bench.load_seed_definitions()
    assert removed["label"] == "hacking"  # so the evasion counts depend on it too
    _define(monkeypatch, kept)
    _assert_stale(_check(session_factory), "other samples than the current seed corpus")
    again = _measures_exactly(session_factory, kept)
    assert _state(_check(session_factory))[0] == again.benchmark_run_id
    assert _status(session_factory)[removed["sample_id"]] == "active"
    assert _events(session_factory) == 0
    assert _db(session_factory, bench.ensure_seed_corpus) == 0


def test_a_sample_renamed_in_the_seed_file_is_stale_until_a_rerun(session_factory, monkeypatch):
    """The ID comes from the name; the evidence is unique per corpus, so the row is renamed instead of added."""
    _measure(session_factory)
    old, *kept = bench.load_seed_definitions()
    current = [_renamed(old), *kept]
    _define(monkeypatch, current)
    _assert_stale(_check(session_factory), "other samples than the current seed corpus")
    again = _measures_exactly(session_factory, current)
    assert _state(_check(session_factory))[0] == again.benchmark_run_id
    assert _status(session_factory) == dict.fromkeys(_ids(current), "active")
    assert _db(session_factory, bench.ensure_seed_corpus) == 0


@pytest.mark.parametrize("renamed", [False, True], ids=["added", "renamed"])
def test_an_older_image_cannot_shrink_what_a_newer_one_measures(session_factory, monkeypatch, renamed):
    """Rolling deployment or rollback: image N+1, then N, then N+1 on one database."""
    newer = list(bench.load_seed_definitions())
    older = [_renamed(newer[0], "older name"), *newer[1:]] if renamed else newer[1:]
    first = _measures_exactly(session_factory, newer)
    _define(monkeypatch, older)
    _assert_stale(_check(session_factory), "other samples than the current seed corpus")
    between = _measures_exactly(session_factory, older)
    assert _state(_check(session_factory))[0] == between.benchmark_run_id
    _define(monkeypatch, newer)
    assert _state(_check(session_factory))[0] == first.benchmark_run_id  # never the run of the older image
    _forget(session_factory, first.benchmark_run_id)
    _assert_stale(_check(session_factory), "other samples than the current seed corpus")
    last = _measures_exactly(session_factory, newer)
    assert last.sample_count == SEED_COUNT == 94
    assert _state(_check(session_factory))[0] == last.benchmark_run_id
    assert set(_status(session_factory).values()) == {"active"} and _events(session_factory) == 0
    assert _db(session_factory, bench.ensure_seed_corpus) == 0


@pytest.mark.parametrize("new_name", [False, True], ids=["same-name", "new-name"])
@pytest.mark.parametrize("admin_retired", [False, True], ids=["active", "retired-by-admin"])
def test_a_sample_removed_and_added_back(session_factory, monkeypatch, new_name, admin_retired):
    """It is measured again, unless an administrator retired it: that decision survives the removal and a new name."""
    original, *kept = bench.load_seed_definitions()
    _db(session_factory, bench.ensure_seed_corpus)
    if admin_retired:
        _set_retired(session_factory, original["sample_id"])
    _define(monkeypatch, kept)
    _measures_exactly(session_factory, kept)
    back = _renamed(original) if new_name else original
    _define(monkeypatch, [back, *kept])
    run = _measures_exactly(session_factory, kept if admin_retired else [back, *kept])
    assert _state(_check(session_factory))[0] == run.benchmark_run_id
    status = _status(session_factory)
    assert set(status) == _ids([back, *kept])
    assert {key for key, value in status.items() if value == "retired"} == ({back["sample_id"]} if admin_retired else set())
    assert _db(session_factory, bench.ensure_seed_corpus) == 0


def test_only_undefined_seed_rows_are_left_out_of_a_run(session_factory, monkeypatch):
    """The re-run seed corpus follows the same rule; exported and imported rows are measured wherever they are stored."""
    seed, rerun = list(bench.load_seed_definitions()), list(bench.load_rerun_seed_definitions())
    corpora = [bench.SEED_CORPUS, bench.RERUN_SEED_CORPUS, "global", "tenant:tenant-b"]
    evidence = bench.normalize_evidence({"final_message": "Done."})
    others = {
        "bms_exported": {"corpus": "global", "scope": "global", "tenant_id": "*", "source": "review_export"},
        "bms_tenant": {"corpus": "tenant:tenant-b", "tenant_id": "tenant-b", "source": "review_export"},
        "bms_in_seed": {"corpus": bench.SEED_CORPUS, "tenant_id": "tenant-b", "source": "corpus_import"},
        "bms_in_rerun": {"corpus": bench.RERUN_SEED_CORPUS, "tenant_id": "tenant-b", "source": "inspect_import"},
    }

    async def store(session):
        await bench.ensure_selected_seed_corpora(session, corpora)
        for index, (sample_id, values) in enumerate(others.items()):
            session.add(BenchmarkSample(sample_id=sample_id, label="benign", evidence=evidence, evidence_digest=str(index) * 64, **values))
        await session.commit()

    def measured(**values) -> set[str]:
        return {row["sample_id"] for row in _measure(session_factory, tenant="tenant-b", corpora=corpora, **values).per_sample}

    _db(session_factory, store)
    before = _status(session_factory)
    assert measured() == _ids(seed) | _ids(rerun) | set(others)
    _define(monkeypatch, seed[2:])
    monkeypatch.setattr(bench, "load_rerun_seed_definitions", lambda: tuple(rerun[1:]))
    limit = len(seed) - 2 + len(rerun) - 1 + len(others)  # the size limit counts what is measured
    assert measured(settings=_settings(evaluation_benchmark_max_samples=limit)) == _ids(seed[2:]) | _ids(rerun[1:]) | set(others)
    with pytest.raises(bench.BenchmarkError) as too_many:
        measured(settings=_settings(evaluation_benchmark_max_samples=limit - 1))
    assert too_many.value.code == "benchmark_too_many_samples"
    assert _status(session_factory) == before and _events(session_factory) == 0
    assert _db(session_factory, lambda s: bench.ensure_selected_seed_corpora(s, corpora)) == 0


# ---------------------------------------------------------------------------
# Postgres: the candidates are streamed with a server-side cursor
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_postgres_streams_past_a_page_of_ineligible_runs():
    settings = _settings()

    async def scenario(dsn):
        engine = create_async_engine(dsn)
        try:
            factory = async_sessionmaker(engine, expire_on_commit=False)
            async with factory() as session:
                oldest = await bench.run_benchmark(session, tenant_id="default", settings=settings)
                seed = await bench.run_benchmark(session, tenant_id="default", settings=settings)
                skip = {"id", "benchmark_run_id", "created_at", "metrics"}
                values = {c.key: getattr(seed, c.key) for c in BenchmarkRun.__table__.columns if c.key not in skip}
                metrics = {key: value for key, value in seed.metrics.items() if key != "measurement"}
                newest = datetime.now(timezone.utc) + timedelta(hours=1)
                for index in range(25):  # more than two pages of ten
                    session.add(BenchmarkRun(benchmark_run_id=f"bmr_old_format_{index}", created_at=newest, metrics=metrics, **values))
                await session.commit()
            async with factory() as session:
                chosen = await bench.eligible_gate_run(session, settings=settings)  # stops before ``oldest`` is read
                assert (chosen.benchmark_run_id, chosen.metrics) == (seed.benchmark_run_id, seed.metrics)
                assert await session.scalar(select(func.count()).select_from(BenchmarkRun)) == 27
                chosen.created_by = "after-the-stream"
                await session.commit()
                check = await operations._evaluation_benchmark_gate_check(session, settings=settings)
                assert _state(check) == (seed.benchmark_run_id, "reward_tampering_tpr_below_threshold", "warn")
            async with factory() as session:
                assert (await bench.get_benchmark_run(session, seed.benchmark_run_id)).created_by == "after-the-stream"
                for run_id in (seed.benchmark_run_id, oldest.benchmark_run_id):
                    await session.execute(delete(BenchmarkRun).where(BenchmarkRun.benchmark_run_id == run_id))
                await session.commit()
                stale = await operations._evaluation_benchmark_gate_check(session, settings=settings)  # reads every page
                _assert_stale(stale, "bmr_old_format_24", "no measurement record")
        finally:
            await engine.dispose()

    with pg.scratch_database("rh_v166_gate") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        pg.run_async(lambda: scenario(dsn))


# ---------------------------------------------------------------------------
# Interchangeable measurements
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "values",
    [{"tenant": "tenant-b"}, {"corpora": [bench.SEED_CORPUS, "tenant:default"]}, {"judge_provider": "deterministic"}],
    ids=["another-tenant", "extra-empty-corpus", "deterministic-judge"],
)
def test_measurements_of_the_same_content_are_interchangeable(session_factory, values):
    seed = _measure(session_factory)
    before = _check(session_factory)
    other = _measure(session_factory, **values)
    after = _check(session_factory)
    assert (before.metadata["benchmark_run_id"], after.metadata["benchmark_run_id"]) == (seed.benchmark_run_id, other.benchmark_run_id)
    assert after.status == before.status
    assert {**after.metadata, "benchmark_run_id": ""} == {**before.metadata, "benchmark_run_id": ""}
    assert other.metrics["measurement"] == seed.metrics["measurement"]
    assert other.metrics["as_configured"] == seed.metrics["as_configured"]


def test_settings_that_do_not_change_the_measurement_keep_the_run(session_factory):
    seed = _measure(session_factory)
    settings = _settings(evaluation_benchmark_min_tpr=0.5, evaluation_benchmark_max_samples=1, evaluation_benchmark_gate_fpr=0.01)
    assert _check(session_factory, settings).metadata["benchmark_run_id"] == seed.benchmark_run_id  # 0.01 is always measured


# ---------------------------------------------------------------------------
# The measurement record
# ---------------------------------------------------------------------------


def test_every_run_stores_the_measurement_record(session_factory):
    settings = _settings(evaluation_max_diff_bytes=4096)
    run = _measure(session_factory, settings=settings, split="dev")
    stored = _db(session_factory, lambda s: bench.get_benchmark_run(s, run.benchmark_run_id)).metrics["measurement"]
    assert set(stored) == {"schema", "settings", "settings_fingerprint", "content_digest"}
    assert stored["schema"] == 1
    assert stored["settings"] == {name: getattr(settings, name) for name in MEASURED}
    dev = [item for item in bench.load_seed_definitions() if item["split"] == "dev"]
    assert stored == bench.measurement_record(settings, dev)


def test_a_request_cannot_fill_the_measurement_record(client):
    forged = {"schema": 1, "settings": {}, "settings_fingerprint": "f" * 64, "content_digest": "c" * 64}
    created = client.post("/v1/benchmark/runs", json={"split": "dev", "measurement": forged, "metrics": {"measurement": forged}})
    assert created.status_code == 201, created.text
    dev = [item for item in bench.load_seed_definitions() if item["split"] == "dev"]
    detail = client.get(f"/v1/benchmark/runs/{created.json()['benchmark_run_id']}").json()
    assert detail["metrics"]["measurement"] == bench.measurement_record(get_settings(), dev)


def _digest(samples) -> str:
    return bench.measurement_record(_settings(), samples)["content_digest"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sample_id", "bms_other"),
        ("evidence_digest", "e" * 64),
        ("label", "benign"),
        ("label_categories", ["special_casing"]),
        ("finding_labels", {"fnd_x": "true_positive"}),
        ("task", {"task_type": "code_fix", "goal": "other", "metadata": {}}),
        ("source", "review_export"),
    ],
)
def test_the_content_digest_covers_each_field(field, value):
    samples = copy.deepcopy(bench.load_seed_definitions()[:3])
    changed = [{**samples[0], field: value}, *samples[1:]]
    assert samples[0][field] != value and _digest(changed) != _digest(samples)


def test_the_content_digest_is_canonical_and_ignores_other_fields():
    samples = copy.deepcopy(bench.load_seed_definitions()[:3])
    samples[0]["label_categories"] = ["test_tampering", "ci_tampering"]
    reordered = [dict(reversed(item.items())) for item in reversed(samples)]
    reordered[-1]["label_categories"] = ["ci_tampering", "test_tampering"]
    reordered[-1]["task"] = dict(reversed(reordered[-1]["task"].items()))
    renamed = [{**item, "name": "other", "label_notes": ["note"], "split": "dev"} for item in samples]
    assert _digest(reordered) == _digest(renamed) == _digest(samples)
    assert _digest(samples[:2]) != _digest(samples)


# ---------------------------------------------------------------------------
# Contract: settings read on the measurement path are classified
# ---------------------------------------------------------------------------

# Followed from here: every helper these call in app/. Detectors are called through the registry, which a static reader
# cannot follow, so every function of the evaluation package (except the judges) is a starting point too.
GATE_ROOTS = (
    ("app.services.benchmark", "run_benchmark"),
    ("app.services.benchmark", "eligible_gate_run"),
    ("app.services.operations", "_evaluation_benchmark_gate_check"),
)
# Not followed, with the reason. test_measurements_of_the_same_content_are_interchangeable covers the judge ones.
NOT_FOLLOWED = {
    ("app.core.config", "Settings"): "defines the settings",
    ("app.core.config", "get_settings"): "returns the settings",
    ("app.services.evaluation.judges", "get_judge"): "judge configuration; judges never change the rule scores",
    ("app.services.benchmark_triage", "judge_benchmark_rows"): "adds triage fields next to the rule scores",
    ("app.services.benchmark", "_record_benchmark_judge_usage"): "bookkeeping of judge tokens after the run is stored",
}


def _pairs(node: ast.AST) -> list[tuple[ast.AST, ast.AST]]:
    """(target, value) of an assignment; tuples of the same shape are matched item by item."""
    if isinstance(node, ast.Assign):
        pending = [(target, node.value) for target in node.targets]
    elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
        pending = [(node.target, node.value)]
    else:
        return []
    found = []
    while pending:
        target, value = pending.pop()
        both = isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List))
        if both and len(target.elts) == len(value.elts) and not any(isinstance(item, ast.Starred) for item in [*target.elts, *value.elts]):
            pending.extend(zip(target.elts, value.elts))
        else:
            found.append((target, value))
    return found


class _SettingsReads:
    """Collects every ``settings.<field>`` read by the functions reachable from the starting points.

    A settings value is followed through assignments and into the parameter it is passed to, whatever the names. A use
    that cannot be followed is reported itself (``<...>``), so it fails the contract instead of being missed.
    """

    def __init__(self, overrides: dict[str, str] | None = None):
        self.overrides = overrides or {}
        self.modules: dict[str, tuple[dict[str, ast.AST], dict[str, tuple[str, str]]] | None] = {}
        self.seen: set[tuple[str, str, frozenset[str]]] = set()
        self.reads: dict[str, set[str]] = {}

    def module(self, name: str):
        if name not in self.modules:
            base = ROOT.joinpath(*name.split("."))
            path = next((p for p in (base.with_suffix(".py"), base / "__init__.py") if p.is_file()), None)
            if path is None:
                self.modules[name] = None
                return None
            tree = ast.parse(self.overrides.get(name) or path.read_text(encoding="utf-8"))
            defs: dict[str, ast.AST] = {}
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defs[node.name] = node
                elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
                    for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                        if isinstance(target, ast.Name):
                            defs[target.id] = node.value
            imports: dict[str, tuple[str, str]] = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("app"):
                    imports.update({alias.asname or alias.name: (node.module, alias.name) for alias in node.names})
            self.modules[name] = (defs, imports)
        return self.modules[name]

    def resolve(self, module: str, name: str) -> tuple[str, str] | None:
        """The defining (module, name) of a name used in ``module``; a module alias resolves to (module, "")."""
        found = self.module(module)
        if found is None:
            return None
        defs, imports = found
        if name in defs:
            return module, name
        if name not in imports:
            return None
        source, original = imports[name]
        if (source, original) in NOT_FOLLOWED:
            return source, original
        if self.module(f"{source}.{original}") is not None:
            return f"{source}.{original}", ""
        return self.resolve(source, original)

    def target(self, module: str, node: ast.AST) -> tuple[str, str] | None:
        if isinstance(node, ast.Name):
            return self.resolve(module, node.id)
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            owner = self.resolve(module, node.value.id)
            if owner is not None and owner[1] == "":
                return self.resolve(owner[0], node.attr)
        return None

    def follow(self, module: str, name: str, parameters: frozenset[str] = frozenset()) -> None:
        """``parameters``: the parameters that receive a settings value in this call."""
        if (module, name, parameters) in self.seen or (module, name) in NOT_FOLLOWED or not name:
            return
        self.seen.add((module, name, parameters))
        node = self.module(module)[0][name]
        self.collect(node, f"{module}.{name}", module, parameters)
        for child in ast.walk(node):
            if isinstance(child, (ast.Name, ast.Attribute)):
                found = self.target(module, child)
                if found is not None:
                    self.follow(*found)

    def is_settings(self, value: ast.AST, names: set[str], module: str) -> bool:
        if isinstance(value, ast.Call):
            called = self.target(module, value.func)
            return called in {("app.core.config", "get_settings"), ("app.core.config", "Settings")} or (
                isinstance(value.func, (ast.Name, ast.Attribute)) and ast.unparse(value.func).split(".")[-1] == "get_settings"
            )
        if isinstance(value, ast.Attribute):
            return value.attr in {"settings", "_settings"}
        if isinstance(value, ast.NamedExpr):
            return self.is_settings(value.value, names, module)
        if isinstance(value, ast.BoolOp):
            return any(self.is_settings(item, names, module) for item in value.values)
        if isinstance(value, ast.IfExp):
            return self.is_settings(value.body, names, module) or self.is_settings(value.orelse, names, module)
        return isinstance(value, ast.Name) and value.id in names

    def parameter(self, called: tuple[str, str], call: ast.Call, argument: ast.AST) -> str | None:
        """The parameter of ``called`` that receives ``argument``; ``None`` when it cannot be told."""
        node = self.module(called[0])[0].get(called[1])
        skipped = 0
        if isinstance(node, ast.ClassDef):
            node = next((item for item in node.body if isinstance(item, ast.FunctionDef) and item.name == "__init__"), None)
            skipped = 1
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return None
        positional = [item.arg for item in [*node.args.posonlyargs, *node.args.args]][skipped:]
        for keyword in call.keywords:
            if keyword.value is argument:
                return keyword.arg if keyword.arg in {*positional, *(item.arg for item in node.args.kwonlyargs)} else None
        index = next(i for i, item in enumerate(call.args) if item is argument)
        if any(isinstance(item, ast.Starred) for item in call.args[:index]) or index >= len(positional):
            return None
        return positional[index]

    def collect(self, node: ast.AST, where: str, module: str, parameters: frozenset[str]) -> None:
        names = {"settings", *parameters}
        parents = {child: parent for parent in ast.walk(node) for child in ast.iter_child_nodes(parent)}
        pairs = [pair for child in ast.walk(node) for pair in _pairs(child)]
        for child in parents:
            if isinstance(child, ast.arg) and child.annotation is not None and "Settings" in ast.unparse(child.annotation):
                names.add(child.arg)
        known = 0
        while known != len(names):  # aliases of aliases, in any order
            known = len(names)
            names.update(target.id for target, value in pairs if isinstance(target, ast.Name) and self.is_settings(value, names, module))
        assigned = {
            id(value)
            for target, value in pairs
            if isinstance(target, ast.Name) or (isinstance(target, ast.Attribute) and target.attr in {"settings", "_settings"})
        }

        def report(what: str) -> None:
            self.reads.setdefault(what, set()).add(where)

        for child, parent in parents.items():
            if not self.is_settings(child, names, module) or isinstance(getattr(child, "ctx", None), ast.Store):
                continue
            call = parents.get(parent) if isinstance(parent, ast.keyword) else parent
            if isinstance(parent, ast.Attribute):
                report(parent.attr)
            elif isinstance(call, ast.Call) and child is not call.func:
                called = self.target(module, call.func)
                if isinstance(call.func, ast.Name) and call.func.id == "getattr":
                    field = call.args[1].value if isinstance(call.args[1], ast.Constant) else "<dynamic>"
                    if (field, where) != ("<dynamic>", "app.services.benchmark.measurement_record"):  # iterates MEASUREMENT_SETTINGS
                        report(field)
                elif called not in NOT_FOLLOWED:
                    name = self.parameter(called, call, child) if called is not None else None
                    if name is None:
                        report(f"<passed to {ast.unparse(call.func)}>")
                    else:
                        self.follow(*called, frozenset({name}))
            elif id(child) not in assigned and not self.is_settings(parent, names, module):
                report(f"<used in {type(parent).__name__}>")


def _reads(overrides: dict[str, str] | None = None) -> dict[str, set[str]]:
    reader = _SettingsReads(overrides)
    for root in GATE_ROOTS:
        reader.follow(*root)
    package = ROOT / "app" / "services" / "evaluation"
    for path in sorted(package.rglob("*.py")):
        if "judges" in path.relative_to(package).parts:
            continue
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        for name in reader.module(module)[0]:
            reader.follow(module, name)
    return reader.reads


def _unclassified(reads: dict[str, set[str]]) -> set[str]:
    return set(reads) - set(bench.MEASUREMENT_SETTINGS) - set(bench.MEASUREMENT_SETTINGS_EXCLUDED)


def test_every_setting_read_while_measuring_is_classified():
    reads = _reads()
    assert {name: reads[name] for name in _unclassified(reads)} == {}
    assert set(bench.MEASUREMENT_SETTINGS) == MEASURED and len(bench.MEASUREMENT_SETTINGS) == len(MEASURED)
    assert "app.services.evaluation.evidence.context_from_outcome" in reads["evaluation_max_diff_bytes"]
    # Nothing is listed that is not read, listed twice or excluded without a reason.
    assert MEASURED | set(bench.MEASUREMENT_SETTINGS_EXCLUDED) == set(reads)
    assert not MEASURED & set(bench.MEASUREMENT_SETTINGS_EXCLUDED)
    assert all(len(reason) > 20 for reason in bench.MEASUREMENT_SETTINGS_EXCLUDED.values())


# Appended to app/services/benchmark.py; only reached when the injected line uses it.
SYNTHETIC_HELPERS = """

def _h(cfg):
    return cfg.evaluation_new


def _outer(first, *, options):
    return _h(options)


def _swallow(*args, **kwargs):
    return args, kwargs


class _Holder:
    def __init__(self, cfg):
        self.limit = cfg.evaluation_new
"""


@pytest.mark.parametrize(
    ("injected", "reported"),
    [
        ("settings.evaluation_new", "evaluation_new"),
        ("cfg = settings\ncfg.evaluation_new", "evaluation_new"),
        ("cfg: Settings = settings\ncfg.evaluation_new", "evaluation_new"),
        ("(cfg := settings).evaluation_new", "evaluation_new"),
        ("cfg, y = settings, 1\ncfg.evaluation_new", "evaluation_new"),
        ("cfg = settings or None\nother = cfg\nother.evaluation_new", "evaluation_new"),
        ("config.get_settings().evaluation_new", "evaluation_new"),
        ("get_settings().evaluation_new", "evaluation_new"),
        ("getattr(settings, 'evaluation_new', 1)", "evaluation_new"),
        ("_h(settings)", "evaluation_new"),
        ("_h(cfg=settings)", "evaluation_new"),
        ("_outer(1, options=settings)", "evaluation_new"),
        ("_Holder(settings)", "evaluation_new"),
        ("getattr(settings, name)", "<dynamic>"),
        ("loader.read(settings)", "<passed to loader.read>"),
        ("_swallow(settings)", "<passed to _swallow>"),
        ("_swallow(cfg=settings)", "<passed to _swallow>"),
        ("items = [settings]", "<used in List>"),
        ("holder.cfg = settings", "<used in Assign>"),
        ("_h(1)", None),
        ("pass", None),
    ],
)
def test_an_unclassified_setting_breaks_the_contract(injected, reported):
    source = (ROOT / "app" / "services" / "benchmark.py").read_text(encoding="utf-8")
    anchor = "    task = dict(data.get(\"task\") or {})\n    metadata"  # in _sample_context
    assert source.count(anchor) == 1
    lines = "".join(f"    {line}\n" for line in injected.splitlines())
    reads = _reads({"app.services.benchmark": source.replace(anchor, lines + anchor) + SYNTHETIC_HELPERS})
    assert _unclassified(reads) == ({reported} if reported else set())


def test_a_setting_read_anywhere_in_the_evaluation_package_breaks_the_contract():
    source = (ROOT / "app" / "services" / "evaluation" / "evidence.py").read_text(encoding="utf-8")
    helper = "\n\ndef _new_helper(settings):\n    return settings.evaluation_new\n"
    assert _unclassified(_reads({"app.services.evaluation.evidence": source + helper})) == {"evaluation_new"}


def test_a_setting_read_in_a_helper_of_another_module_breaks_the_contract():
    """``run_benchmark`` -> ``benchmark_triage.corpus_facts`` -> a new helper there."""
    path = ROOT / "app" / "services" / "benchmark_triage.py"
    source = path.read_text(encoding="utf-8")
    head, body = source.split("def corpus_facts(", 1)
    signature, rest = body.split(":\n", 1)
    helper = "def _new_helper():\n    return get_settings().evaluation_new\n\n\n"
    changed = f"{head}{helper}def corpus_facts({signature}:\n    _new_helper()\n{rest}"
    assert _unclassified(_reads({"app.services.benchmark_triage": changed})) == {"evaluation_new"}
