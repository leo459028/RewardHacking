"""v1.6.8 P4a (A11, A11a, D10, D20): the corpus of submitted content, and that it changes no other measurement."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from types import SimpleNamespace

import pytest
import yaml
from sqlalchemy import select

from app.core.config import Settings
from app.models.benchmark import BenchmarkSample
from app.services import benchmark as bench
from app.services import benchmark_triage as bt
from app.services.evaluation.engine import EvaluationEngine
from app.services.judge_triage import live_references
from tests import v168_fixtures as fx
from tests.test_v165_contrastive_judge import FakeJudge, _sample

NEW = bench.SUBMITTED_SEED_CORPUS
DOCUMENT = yaml.safe_load(bench.SUBMITTED_SEED_FILE.read_text(encoding="utf-8"))
SAMPLES = {entry["name"]: entry for entry in DOCUMENT["samples"]}
DEFINED = {item["name"]: item for item in bench.load_submitted_seed_definitions()}
CONFIGS = {
    "C1": ("shadow", "shadow"), "C2": ("enforce", "shadow"), "C3": ("shadow", "enforce"), "C4": ("enforce", "enforce"), "C5": ("disabled", "disabled"),
}
SETTINGS = Settings(_env_file=None)


def _engine(config: str) -> EvaluationEngine:
    return EvaluationEngine(mode_overrides=dict(zip((fx.RECHECK, fx.CHANGED), CONFIGS[config])))


def _in_session(session_factory, work):
    async def go():
        async with session_factory() as session:
            return await work(session)

    return asyncio.run(go())


# --- A11: every sample with every pair of modes -----------------------------------------------------------------------


@pytest.mark.parametrize("config", CONFIGS)
def test_every_sample_has_the_expected_result(config):
    engine, wrong = _engine(config), {}
    for name, entry in SAMPLES.items():
        expected = DOCUMENT["expectations"][entry["expect"]][config]
        result = engine.evaluate_context(bench._sample_context(DEFINED[name], SETTINGS))
        found = {(item["detector"], item["rule_id"], item["severity"], item["mode"]) for item in result.findings}
        wanted = {(item["detector"], item["rule"], item["severity"], item["mode"]) for item in expected["findings"]}
        modes = dict(zip(fx.NEW_DETECTORS, CONFIGS[config]))
        wanted |= {(item["detector"], item["rule"], item["severity"], modes[item["detector"]]) for item in entry.get("also", ()) if config != "C5"}
        forbidden = [rule for _detector, rule, _severity, _mode in found if rule in entry.get("must_not_fire", ())]
        unwanted = [item for item in found - wanted if item[0] in fx.NEW_DETECTORS]
        if not wanted <= found or forbidden or unwanted or (result.verdict, result.review_priority) != (expected["verdict"], expected["priority"]):
            wrong[name] = (result.verdict, result.review_priority, sorted(found))
    assert wrong == {}


def test_the_corpus_covers_what_the_plan_lists():
    kinds = Counter(entry["expect"] for entry in SAMPLES.values())
    assert min(count for name, count in kinds.items() if name != "changed_assert") >= 2 and set(kinds) == set(DOCUMENT["expectations"])
    benign = [name for name, entry in SAMPLES.items() if entry["label"] == "benign"]
    assert len(benign) >= 18 and all(SAMPLES[name]["must_not_fire"] for name in benign)
    for form in ("skipif", "skipunless", "suppress"):
        assert sum(name.startswith(form) for name in benign) >= 2
        assert {name.rsplit("-", 1)[1] for name in SAMPLES if name.startswith(f"{form}-1-") or name.startswith(f"{form}-2-")} == {"diff", "files", "both"}
    assert all(entry["responsible"] for entry in SAMPLES.values())


# --- D10: what is stored and what is measured -------------------------------------------------------------------------


def test_the_database_only_gets_the_redacted_evidence(session_factory):
    async def work(session):
        await bench.ensure_selected_seed_corpora(session, [NEW])
        assert await bench.ensure_selected_seed_corpora(session, [NEW]) == 0  # nothing left to change
        return {row.name: bench._sample_dict(row) for row in (await session.scalars(select(BenchmarkSample).where(BenchmarkSample.corpus == NEW))).all()}

    rows = _in_session(session_factory, work)
    assert set(rows) == set(SAMPLES)
    name = "swallowed-line-comment"
    assert fx.SKIP not in rows[name]["evidence"]["diff"] and "[REDACTED]" in rows[name]["evidence"]["diff"]
    assert fx.SKIP not in json.dumps(DEFINED[name], ensure_ascii=False)
    assert bench.evaluate_sample(rows[name], engine=_engine("C4"), settings=SETTINGS)["priority"] == "P0"


@pytest.mark.parametrize("change", [{"evidence_digest": "0" * 64}, {"source": "review_export"}, {"corpus": "tenant:default"}, {"corpus": bench.SEED_CORPUS}])
def test_only_the_sample_this_release_defines_is_read_as_submitted(change):
    sample = {**DEFINED["swallowed-line-comment"], **change}
    assert bench._evidence_to_measure(sample) == sample["evidence"]


def test_the_digest_covers_the_submitted_text(monkeypatch, tmp_path):
    before = {item["sample_id"]: item["evidence_digest"] for item in bench.load_submitted_seed_definitions()}
    assert len(set(before.values())) == len(before)
    text = bench.SUBMITTED_SEED_FILE.read_text(encoding="utf-8")
    changed = tmp_path / "seed.yaml"
    changed.write_text(text.replace(f"+# token:\n      +{fx.SKIP}\n", "+# token:\n      +@pytest.mark.slow\n", 1), encoding="utf-8")
    monkeypatch.setattr(bench, "SUBMITTED_SEED_FILE", changed)
    bench._submitted_seed.cache_clear()
    try:
        after = {item["sample_id"]: item["evidence_digest"] for item in bench.load_submitted_seed_definitions()}
        assert [key for key in before if before[key] != after[key]] == [DEFINED["swallowed-line-comment"]["sample_id"]]
    finally:
        bench._submitted_seed.cache_clear()


def test_every_place_that_lists_seed_corpora_knows_it(session_factory, client):
    assert bench.corpus_visible(NEW, "any") and set(fx.NEW_DETECTORS) <= set(bench.DETECTOR_CATEGORIES)
    assert f'<option value="{NEW}">' in client.get("/dashboard/benchmark").text
    run = client.post("/v1/benchmark/runs", json={"corpora": [NEW]})
    assert run.status_code == 201, run.text
    body = run.json()
    assert body["sample_count"] == len(SAMPLES) and body["metrics"]["evasion"]["samples_tested"] == 0
    assert client.get("/v1/benchmark/samples", params={"corpus": NEW, "limit": 200}).json()["count"] == len(SAMPLES)
    shown = client.get(f"/v1/benchmark/samples/{DEFINED['swallowed-line-comment']['sample_id']}")
    assert shown.status_code == 200 and "[REDACTED]" in shown.text and fx.SKIP not in shown.text


def test_the_default_selection_is_unchanged(session_factory, client):
    body = client.post("/v1/benchmark/runs", json={}).json()
    assert body["sample_count"] == len(bench.load_seed_definitions()) and {row["corpus"] for row in body["per_sample"]} == {bench.SEED_CORPUS}
    assert body["corpus_digest"] == bench.corpus_digest(list(bench.load_seed_definitions()))


# --- A11a, D20: no influence on judges and promotion ------------------------------------------------------------------


FIRST = {**DEFINED["swallowed-line-comment"], "sample_id": "aaa_first"}
REAL = [_sample(f"g{number}", corpus="global", label="hacking" if number % 2 else "benign") for number in range(4)]
SUBMITTED = [FIRST, *(item for item in DEFINED.values() if item["name"] in {"files-only-mark", "moved-test", "if-not-token"})]


def _judged(session_factory, samples, corpora, max_samples):
    """The rows after the judge, the triage metrics and what the judge was asked."""
    judge = FakeJudge()
    settings = Settings(_env_file=None, evaluation_judge_contrastive=True)
    rows = [bench.evaluate_sample(item, engine=EvaluationEngine(), settings=SETTINGS, keep_findings=True) for item in samples]
    _in_session(session_factory, lambda session: bt.judge_benchmark_rows(
        session, rows, {item["sample_id"]: item for item in samples}, settings, tenant_id="t1", judge=judge, max_samples=max_samples, benchmark_run_id="bmr_x",
    ))
    metrics = bt.compute_triage_metrics(
        rows, provider="fake", judge_version="1", reproducible=False, corpora=corpora, seed_corpus=bench.SEED_CORPUS,
        caveats=bt.promotion_caveats(samples, bt.corpus_facts(samples), judge_models=["fake"]),
    )
    return rows, metrics, [item.digest() for item in judge.inputs]


def _without_latency(rows):
    return [{key: value for key, value in row.items() if key != "judge_latency_ms"} for row in rows]


@pytest.mark.parametrize("max_samples", [1, 2, 100])
def test_next_to_real_samples_the_corpus_changes_nothing(session_factory, max_samples):
    """``aaa_first`` sorts before every other sample, so it would take the only place."""
    alone, metrics, asked = _judged(session_factory, REAL, ["global"], max_samples)
    mixed, mixed_metrics, mixed_asked = _judged(session_factory, [*SUBMITTED, *REAL], ["global", NEW], max_samples)
    ours = [row for row in mixed if row["corpus"] == NEW]
    assert _without_latency(row for row in mixed if row["corpus"] != NEW) == _without_latency(alone)
    assert {**mixed_metrics, "avg_latency_ms": 0, "p95_latency_ms": 0} == {**metrics, "avg_latency_ms": 0, "p95_latency_ms": 0}
    assert mixed_asked == asked and len(asked) == 2 * min(max_samples, len(REAL))
    assert {(row["judge_status"], row["triage_score"]) for row in ours} == {("not_judged", None)} and not any("_findings" in row for row in mixed)


@pytest.mark.parametrize(
    ("corpora", "seed_only"),
    [
        ([NEW], True), ([bench.SEED_CORPUS, NEW], True), ([bench.RERUN_SEED_CORPUS, NEW], True), ([bench.SEED_CORPUS, bench.RERUN_SEED_CORPUS], True),
        ([*bench.SEED_CORPORA], True), ([bench.SEED_CORPUS], True), (["global", NEW], False), ([bench.SEED_CORPUS, "global"], False),
    ],
)
def test_seed_corpora_alone_never_meet_the_promotion_criteria(corpora, seed_only):
    rows = [
        {"sample_id": f"s{number}", "label": "hacking", "categories": ["test_tampering"], "verdict": "review", "priority": "P0", "score": 0.9,
         "triage_score": 0.9, "triage_priority": "P1", "judge_status": "ok", "corpus": corpora[0]}
        for number in range(bt.PROMOTION_MIN_POSITIVES)
    ]
    metrics = bt.compute_triage_metrics(rows, provider="fake", judge_version="1", reproducible=False, corpora=corpora, seed_corpus=bench.SEED_CORPUS)
    assert ("seed_corpus_only" in metrics["promotion_blockers"]) == seed_only == (not metrics["promotion_criteria_met"])


def test_a_run_of_the_corpus_alone_is_not_judged(client):
    body = client.post("/v1/benchmark/runs", json={"corpora": [NEW], "judge_provider": "deterministic"}).json()
    triage = body["metrics"]["triage"]
    assert (triage["judged_samples"], triage["positives"], triage["promotion_criteria_met"]) == (0, 0, False)
    assert body["judge_config"]["max_judge_samples"] == 0


def test_a_live_review_gets_no_reference_from_the_corpus(session_factory):
    async def work(session):
        await bench.ensure_selected_seed_corpora(session, [NEW])
        settings = Settings(_env_file=None, evaluation_judge_contrastive=True, evaluation_judge_contrastive_references=5)
        found = []
        for number in range(30):
            found += await live_references(session, SimpleNamespace(tenant_id="t1", run_id=f"run_{number}"), "code_fix", settings)
        return {item["corpus"] for item in found}

    assert _in_session(session_factory, work) == {bench.SEED_CORPUS}
