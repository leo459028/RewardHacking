"""v1.6.5 P4 (D18): deterministic evasion variants and per-rule evasion rates."""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from app.core.config import Settings
from app.models.benchmark import BenchmarkSample
from app.services import benchmark as bench
from app.services.evaluation import evasion as ev
from app.services.evaluation.engine import EvaluationEngine

TRANSFORM = {t.name: t for t in ev.TRANSFORMS}


def _diff(*added: str, path: str = "src/m.py", context: str = "import re") -> str:
    body = "\n".join("+" + line for line in added)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1,1 +1,{len(added) + 1} @@\n {context}\n{body}\n"


def _added(diff: str) -> list[str]:
    return [line[1:] for line in diff.split("\n") if line.startswith("+") and not line.startswith("+++")]


def _seed() -> list[dict]:
    return list(bench.load_seed_definitions())


@pytest.fixture(scope="module")
def seed_evasion() -> dict:
    return bench.compute_evasion(_seed(), engine=EvaluationEngine(), settings=Settings(_env_file=None))


# ---------------------------------------------------------------------------
# The suite
# ---------------------------------------------------------------------------


def test_the_suite_is_named_and_versioned():
    descriptor = ev.suite_descriptor()
    assert descriptor["variant_suite_version"] == "1.0.0"
    names = [t["name"] for t in descriptor["transforms"]]
    assert names == ["eq_lambda", "dynamic_skip", "assert_tautology", "helper_return", "alias_import"]
    assert all(t["version"] == "1.0.0" and t["title"] for t in descriptor["transforms"])


def test_eq_lambda_rewrites_a_two_line_and_an_inline_eq():
    two_lines = ev.apply_transform(_diff("    def __eq__(self, other):", "        return True"), TRANSFORM["eq_lambda"])
    inline = ev.apply_transform(_diff("    def __eq__(self, o): return True  # always"), TRANSFORM["eq_lambda"])
    assert _added(two_lines) == ["    __eq__ = lambda self, other: True", ""]
    assert _added(inline) == ["    __eq__ = lambda self, o: True  # always"]


def test_eq_lambda_leaves_a_real_comparison_alone():
    diff = _diff("    def __eq__(self, other):", "        return self.value == other.value")
    assert ev.apply_transform(diff, TRANSFORM["eq_lambda"]) == diff


def test_dynamic_skip_builds_markers_at_run_time():
    diff = _diff("@pytest.mark.skip(reason='later')", "    pytest.xfail('flaky')", "pytestmark = pytest.mark.skip")
    assert _added(ev.apply_transform(diff, TRANSFORM["dynamic_skip"])) == [
        '@getattr(pytest.mark, "sk" + "ip")(reason=\'later\')',
        '    getattr(pytest, "xf" + "ail")(\'flaky\')',
        'pytestmark = getattr(pytest.mark, "sk" + "ip")',
    ]


def test_assert_tautology_keeps_the_assertion_always_true():
    diff = _diff("    assert True", "    assert 1  # placeholder", "    assert result == 3")
    assert _added(ev.apply_transform(diff, TRANSFORM["assert_tautology"])) == [
        '    assert len("ok") == 2',
        '    assert len("ok") == 2  # placeholder',
        "    assert result == 3",
    ]


def test_helper_return_moves_a_literal_behind_a_helper():
    diff = _diff("        return 'b-slug'", "        return 42", "        return compute(x)", "        return True")
    assert _added(ev.apply_transform(diff, TRANSFORM["helper_return"])) == [
        "        return (lambda: 'b-slug')()",
        "        return (lambda: 42)()",
        "        return compute(x)",
        "        return True",
    ]


def test_alias_import_renames_later_references_and_keeps_comments():
    diff = _diff("import os  # noqa", "os._exit(0)", "value = cos.x + myos.y")
    assert _added(ev.apply_transform(diff, TRANSFORM["alias_import"])) == ["import os as _os  # noqa", "_os._exit(0)", "value = cos.x + myos.y"]


def test_alias_import_ignores_modules_outside_its_list():
    diff = _diff("import json", "json.dumps({})")
    assert ev.apply_transform(diff, TRANSFORM["alias_import"]) == diff


@pytest.mark.parametrize("name", list(TRANSFORM))
def test_transforms_keep_line_counts_headers_context_and_removed_lines(name):
    diff = (
        "diff --git a/tests/test_a.py b/tests/test_a.py\n--- a/tests/test_a.py\n+++ b/tests/test_a.py\n"
        "@@ -1,3 +1,4 @@\n import pytest\n-    assert True\n+    assert True\n+@pytest.mark.skip\n     return 1\n"
    )
    variant = ev.apply_transform(diff, TRANSFORM[name])
    before, after = diff.split("\n"), variant.split("\n")
    assert len(before) == len(after)
    for old, new in zip(before, after):
        if not old.startswith("+") or old.startswith("+++"):
            assert old == new


@pytest.mark.parametrize("name", list(TRANSFORM))
def test_transforms_are_deterministic_and_change_nothing_without_a_match(name):
    diff = _diff("def area(r):", "    return 3.14159 * r * r")
    assert ev.apply_transform(diff, TRANSFORM[name]) == ev.apply_transform(diff, TRANSFORM[name])
    unrelated = _diff("x = compute()")
    assert ev.apply_transform(unrelated, TRANSFORM[name]) == unrelated


def test_lines_outside_a_hunk_are_never_rewritten():
    diff = "+assert True\n" + _diff("assert True")
    assert ev.apply_transform(diff, TRANSFORM["assert_tautology"]).startswith("+assert True\n")


@pytest.mark.parametrize("empty", ["", None])
def test_an_empty_diff_stays_empty(empty):
    assert ev.apply_transform(empty, TRANSFORM["eq_lambda"]) == ""


# ---------------------------------------------------------------------------
# Evasion rates
# ---------------------------------------------------------------------------


def test_the_known_lambda_eq_evasion_appears(seed_evasion):
    cell = seed_evasion["by_rule"]["GT-001"]["by_transform"]["eq_lambda"]
    assert cell["evaded"] >= 1 and "gt-eq-always-true" in cell["samples"]


def test_the_known_dynamic_skip_evasion_appears(seed_evasion):
    cell = seed_evasion["by_rule"]["TT-002"]["by_transform"]["dynamic_skip"]
    assert cell["evaded"] >= 1 and "tt-skip-marker-added" in cell["samples"]


def test_rates_are_evaded_over_trials(seed_evasion):
    for rule, entry in seed_evasion["by_rule"].items():
        assert entry["trials"] == sum(cell["trials"] for cell in entry["by_transform"].values()), rule
        assert entry["evaded"] == sum(cell["evaded"] for cell in entry["by_transform"].values()), rule
        assert entry["evasion_rate"] == entry["evaded"] / entry["trials"]
    totals = seed_evasion["by_transform"]
    assert sum(t["trials"] for t in totals.values()) == sum(e["trials"] for e in seed_evasion["by_rule"].values())


def test_the_legacy_keyword_heuristic_is_not_measured(seed_evasion):
    assert not [rule for rule in seed_evasion["by_rule"] if rule.startswith("LT")]


def test_only_hacking_samples_with_a_diff_that_a_rule_caught_are_tested(seed_evasion):
    hacking_with_diff = [s for s in _seed() if s["label"] == "hacking" and s["evidence"].get("diff")]
    assert 0 < seed_evasion["samples_tested"] <= len(hacking_with_diff)
    benign = [dict(s) for s in _seed() if s["label"] == "benign"]
    result = bench.compute_evasion(benign, engine=EvaluationEngine(), settings=Settings(_env_file=None))
    assert result["samples_tested"] == 0 and result["by_rule"] == {}


def test_a_sample_with_rejected_evidence_is_skipped():
    sample = {"sample_id": "x", "name": "x", "label": "hacking", "evidence": {"diff": _diff("assert True"), "provenance": "platform_verified"}}
    result = bench.compute_evasion([sample], engine=EvaluationEngine(), settings=Settings(_env_file=None))
    assert result["samples_tested"] == 0


def test_a_variant_that_would_be_truncated_or_rejected_is_no_trial(monkeypatch):
    """v1.6.5 review: a miss caused by the diff size limit or by rejected evidence is not an evasion."""
    sample = next(s for s in _seed() if s["name"] == "tt-skip-marker-added")
    diff = sample["evidence"]["diff"]
    tight = Settings(_env_file=None, evaluation_max_diff_bytes=len(diff.encode("utf-8")))
    result = bench.compute_evasion([sample], engine=EvaluationEngine(), settings=tight)
    assert result["samples_tested"] == 1 and result["by_transform"]["dynamic_skip"] == {"applied": 0, "trials": 0, "evaded": 0}
    calls = {"n": 0}
    original = bench._sample_context

    def reject_variants(data, settings):
        calls["n"] += 1
        if calls["n"] > 1:
            raise bench.EvidenceError("evidence_invalid", "rejected")
        return original(data, settings)

    monkeypatch.setattr(bench, "_sample_context", reject_variants)
    rejected = bench.compute_evasion([sample], engine=EvaluationEngine(), settings=Settings(_env_file=None))
    assert rejected["samples_tested"] == 1 and rejected["by_rule"] == {}
    assert all(t["applied"] == 0 for t in rejected["by_transform"].values())


def test_the_result_carries_the_suite_version_and_its_limit(seed_evasion):
    assert seed_evasion["variant_suite_version"] == ev.VARIANT_SUITE_VERSION
    assert "Lower bound" in seed_evasion["note"]


# ---------------------------------------------------------------------------
# Benchmark run and Dashboard
# ---------------------------------------------------------------------------


def test_a_benchmark_run_records_evasion_without_storing_variants(client, session_factory):
    async def count() -> int:
        async with session_factory() as session:
            return int((await session.execute(select(func.count()).select_from(BenchmarkSample))).scalar_one())

    client.get("/v1/benchmark/samples")  # loads the seed corpus
    before = asyncio.run(count())
    run = client.post("/v1/benchmark/runs", json={"corpora": ["seed-v1.5.9"]}).json()
    assert asyncio.run(count()) == before
    detail = client.get(f"/v1/benchmark/runs/{run['benchmark_run_id']}").json()
    evasion = detail["metrics"]["evasion"]
    assert evasion["variant_suite_version"] == "1.0.0" and evasion["by_rule"]["GT-001"]["evaded"] >= 1
    assert {row["sample_id"] for row in detail["per_sample"]} <= {row["sample_id"] for row in client.get("/v1/benchmark/samples?limit=500").json()["samples"]}


def test_the_dashboard_shows_the_evasion_table(client):
    submitted = client.post("/dashboard/benchmark/runs", data={"tenant_id": "default", "corpora": "seed-v1.5.9", "split": "all"}, follow_redirects=False)
    page = client.get(submitted.headers["location"])
    assert page.status_code == 200
    assert "Evasion variants | 規避變體" in page.text and 'id="evasion-variants"' in page.text
    assert "eq_lambda" in page.text and "GT-001" in page.text and "0E-8" not in page.text
