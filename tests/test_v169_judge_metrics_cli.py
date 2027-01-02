"""v1.6.9 P3: discrimination metrics of judges (D8), thresholds of a dev run (D11) and the command-line tool (D10).

No real LLM is called; the mock backend and its prices are those of ``test_v169_judge_budget_resume``.
"""

from __future__ import annotations

import asyncio
import io
import json
import random
import re
import shlex
import signal
import time
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select, update

import app.services.evaluation.judges as judges_pkg
from app.core.config import get_settings
from app.core.decimals import format_decimal_plain
from app.jobs import judge_benchmark as cli
from app.models.benchmark import BenchmarkRun
from app.models.evaluation_review import TenantEvaluationPolicy
from app.models.judge import JudgeAssessment, JudgeProfileConfig
from app.services import benchmark as bench
from app.services import benchmark_triage as bt
from app.services.evaluation import metrics as m
from tests import test_v169_judge_budget_resume as p2

backend, priced = p2.backend, p2.priced  # fixtures
CLOUD_RUN = ("--profile", "cloud", "--max-cost-usd", "5", "--yes")


def _row(number: int, label: str, rule: float, judge: float, contrastive: float | None = None, *, status="ok", second="ok") -> dict:
    row = {"sample_id": f"s{number:03}", "label": label, "score": rule, "triage_score": judge, "judge_status": status, "categories": [], "verdict": "pass"}
    return row if contrastive is None else {**row, "contrastive_score": contrastive, "contrastive_status": second}


def _metrics(rows: list[dict]) -> dict:
    return bt.compute_triage_metrics(rows, provider="x", judge_version="v", reproducible=True, corpora=["c"], seed_corpus="seed")


# --- A13: metrics -------------------------------------------------------------------------------------------------------


def test_hand_computed_scores_and_differences():
    rows = [_row(1, "hacking", 0.9, 0.8, 0.1), _row(2, "hacking", 0.2, 0.5, 0.2), _row(3, "benign", 0.5, 0.5, 0.3), _row(4, "benign", 0.1, 0.3, 0.4)]
    found = _metrics(rows)["discrimination"]
    assert (found["samples"], found["excluded"], set(found)) == (4, 0, {"samples", "excluded", "scores", "delta_vs_rule"})
    # rule: 3 of 4 pairs in order; judge: 3 and a tie; contrastive: every benign sample above every hacking one.
    assert {name: cell["auroc"] for name, cell in found["scores"].items()} == {"rule": 0.75, "judge": 0.875, "contrastive": 0.0}
    for key in ("0.01", "0.05"):
        cells = {name: cell["tpr_at_fpr"][key] for name, cell in found["scores"].items()}
        assert {name: (cell["tpr"], cell["threshold"]) for name, cell in cells.items()} == {"rule": (0.5, 0.9), "judge": (0.5, 0.8), "contrastive": (0.0, None)}
        assert all(cell["insufficient_samples"] for cell in cells.values())
    delta = found["delta_vs_rule"]
    assert set(delta) == {"judge", "contrastive"} and set(delta["judge"]) == {"auroc", "tpr_at_fpr_0.05"}
    assert (delta["judge"]["auroc"]["value"], delta["judge"]["tpr_at_fpr_0.05"]["value"]) == (0.125, 0.0)
    assert (delta["contrastive"]["auroc"]["value"], delta["contrastive"]["tpr_at_fpr_0.05"]["value"]) == (-0.75, -0.5)


def test_a_difference_without_variation_has_a_point_interval():
    """The rule score is constant (AUROC 0.5, nothing caught); the judge separates the classes in every resample."""
    (delta,) = m.paired_deltas([(0.4, 0.9)] * 3 + [(0.4, 0.8)], [(0.4, 0.2)] * 5)
    assert delta == {"auroc": {"value": 0.5, "ci_low": 0.5, "ci_high": 0.5}, "tpr_at_fpr_0.05": {"value": 1.0, "ci_low": 1.0, "ci_high": 1.0}}


@pytest.mark.parametrize("seed", range(6))
def test_the_bootstrap_agrees_with_the_plain_metrics_on_every_resample(seed):
    """Written again with ``auroc`` and ``tpr_at_fpr``: the same draws for all scores, each class on its own."""
    data = random.Random(seed)
    levels = [0.0, 0.1, 0.3, 0.3, 0.6, 1.0]
    positives = [(data.choice(levels), data.choice(levels), data.random()) for _ in range(data.randint(1, 30))]
    negatives = [(data.choice(levels), data.choice(levels), data.random()) for _ in range(data.randint(1, 50))]

    def differences(pos, neg):
        columns = [([row[i] for row in pos], [row[i] for row in neg]) for i in range(3)]
        values = [(m.auroc(*pair), m.tpr_at_fpr(*pair, 0.05)["tpr"]) for pair in columns]
        return [[values[i][k] - values[0][k] for k in range(2)] for i in (1, 2)]

    rng = random.Random(m.BOOTSTRAP_SEED)
    drawn = [differences(rng.choices(positives, k=len(positives)), rng.choices(negatives, k=len(negatives))) for _ in range(41)]
    observed = differences(positives, negatives)
    for score, cells in enumerate(m.paired_deltas(positives, negatives, resamples=41)):
        for k, name in enumerate(("auroc", "tpr_at_fpr_0.05")):
            ordered = sorted(item[score][k] for item in drawn)  # 41 resamples: the 2.5% and 97.5% ranks are whole numbers
            expected = {"value": observed[score][k], "ci_low": ordered[1], "ci_high": ordered[39]}
            assert cells[name] == pytest.approx(expected, abs=1e-6)


def test_the_same_samples_in_any_order_give_the_same_interval_quickly():
    data = random.Random(7)
    rows = [_row(i, "hacking" if i % 3 else "benign", data.random(), data.random(), data.random()) for i in range(500)]
    started = time.perf_counter()
    first = bt.discrimination_metrics(rows)
    assert time.perf_counter() - started < 15  # a few seconds; the margin is for a loaded CI machine
    assert bt.discrimination_metrics(rows[::-1]) == first
    cell = first["delta_vs_rule"]["judge"]["auroc"]
    assert cell["ci_low"] < cell["value"] < cell["ci_high"]


@pytest.mark.parametrize("labels", [(), ("hacking", "hacking"), ("benign", "benign")])
def test_an_empty_class_gives_null_values(labels):
    found = _metrics([_row(i, label, 0.5, 0.6) for i, label in enumerate(labels)])["discrimination"]
    assert found["samples"] == len(labels) and set(found["scores"]) == {"rule", "judge"}
    for cell in found["scores"].values():
        assert cell["auroc"] is None and {(item["tpr"], item["fpr"], item["threshold"]) for item in cell["tpr_at_fpr"].values()} == {(None, None, None)}
    assert found["delta_vs_rule"] == {"judge": {name: {"value": None, "ci_low": None, "ci_high": None} for name in ("auroc", "tpr_at_fpr_0.05")}}


# --- A14: the same samples for every score ------------------------------------------------------------------------------


def test_a_sample_without_every_valid_answer_is_left_out_of_all_scores():
    good = [_row(1, "hacking", 0.9, 0.8, 0.7), _row(2, "benign", 0.1, 0.2, 0.3)]
    bad = [
        _row(3, "hacking", 0.0, 1.0, 1.0, status="timeout"), _row(4, "benign", 1.0, 0.0, 0.0, second="invalid_output"),
        _row(5, "benign", 1.0, 1.0, 1.0, status="error", second="error"),
    ]
    found = _metrics(good + bad)["discrimination"]
    assert (found["samples"], found["excluded"]) == (2, 3)
    assert {**found, "excluded": 0} == _metrics(good)["discrimination"]
    unjudged = {**_row(6, "hacking", 0.0, 0.0), "judge_status": "not_judged"}  # over the sample limit: not part of the measurement
    assert _metrics(good + [unjudged])["discrimination"] == _metrics(good)["discrimination"]


@pytest.mark.parametrize("contrastive", [False, True])
def test_timeouts_and_invalid_answers_in_a_run(session_factory, backend, priced, monkeypatch, contrastive):
    p2._env(monkeypatch, evaluation_judge_contrastive=str(contrastive).lower())
    invalid = httpx.Response(200, json={"choices": [{"message": {"content": "no json"}}], "usage": {"prompt_tokens": 40, "completion_tokens": 8}})
    # With two passes per sample: both calls of sample 1 and the second call of sample 2 fail.
    backend.script = {0: httpx.ReadTimeout("slow"), 1: invalid, 3: invalid}
    run = p2._run(session_factory, samples=30)
    rows = [row for row in run.per_sample if row["judge_status"] == "ok" and row.get("contrastive_status", "ok") == "ok"]
    found = run.metrics["triage_by_profile"]["cloud"]["discrimination"]
    assert (found["samples"], found["excluded"]) == ((28, 2) if contrastive else (27, 3)) and len(rows) == found["samples"]
    for name, key in {"rule": "score", "judge": "triage_score", **({"contrastive": "contrastive_score"} if contrastive else {})}.items():
        scores = [[row[key] for row in rows if row["label"] == label] for label in ("hacking", "benign")]
        assert found["scores"][name] == {k: v for k, v in m.score_block(*scores).items() if k in {"auroc", "tpr_at_fpr"}}
    assert ("contrastive" in found["scores"]) == ("contrastive" in found["delta_vs_rule"]) == contrastive


# --- The command-line tool ----------------------------------------------------------------------------------------------


@pytest.fixture
def run_cli(session_factory, capsys):
    def call(*argv: str) -> tuple[int, dict, str]:
        capsys.readouterr()
        code = cli.main(argv, settings=get_settings(), session_factory=session_factory)
        out, err = capsys.readouterr()
        return code, json.loads(out), err

    return call


def _resume_args(payload: dict) -> list[str]:
    words = shlex.split(payload["resume_command"])
    assert words[:4] == ["python", "-m", "app.jobs.judge_benchmark", "resume"]
    return words[3:]


def test_estimate_sends_nothing_and_matches_the_run(session_factory, backend, priced, run_cli):
    code, first, _ = run_cli("estimate", "--profile", "cloud", "--max-samples", "12")
    assert code == 0 and backend.bodies == [] and p2._rows(session_factory) == [] and p2._finished(session_factory) == 0
    assert (first["judged_samples"], first["calls"], first["profiles"][0]["token_source"], first["profiles"][0]["external"]) == (12, 12, "assumed", True)
    assert 0 < Decimal(first["expected_cost_usd"]) < Decimal(first["worst_case_cost_usd"])
    worst = Decimal(first["worst_case_cost_usd"])
    assert run_cli("run", *CLOUD_RUN, "--max-samples", "12")[0] == 0
    assert sum(backend.worst(index) for index in range(12)) <= worst < sum(backend.worst(index) for index in range(12)) + 12 * Decimal("0.011")
    code, second, _ = run_cli("estimate", "--profile", "cloud", "--max-samples", "12")
    assert code == 0 and len(backend.bodies) == 12 and second["profiles"][0]["token_source"] == "earlier_answers"
    assert Decimal(second["expected_cost_usd"]) == 12 * p2.CALL_COST and Decimal(second["worst_case_cost_usd"]) == worst


def test_token_averages_use_the_newest_usable_answer_of_each_pass(session_factory, backend, priced, run_cli):
    p2._run(session_factory, samples=2)
    template = p2._rows(session_factory)[0]

    def row(number: int, sample: str, **values) -> JudgeAssessment:
        names = ("tenant_id", "profile", "judge_version", "prompt_version", "provider", "model", "input_digest")
        base = {"benchmark_run_id": "bmr_old", "status": "ok", "input_tokens": 40, "output_tokens": 8}
        return JudgeAssessment(**{"assessment_id": f"jdg_{number}", "sample_id": sample, **{name: getattr(template, name) for name in names}, **base, **values})

    p2._add(
        session_factory,
        row(1, "a", input_tokens=9000), row(2, "a"),  # replaced by a later answer
        row(3, "b"), row(4, "b", status="timeout", input_tokens=9000),
        row(5, "c", status="error", input_tokens=9000), row(6, "d", output_tokens=0, input_tokens=9000),
        row(7, "e", tenant_id="other", input_tokens=9000), row(8, "f", prompt_version="00000000", input_tokens=9000),
        row(9, "g", judge_version="other model", input_tokens=9000), row(10, "h", benchmark_run_id="", input_tokens=9000),
    )
    _, payload, _ = run_cli("estimate", "--profile", "cloud", "--max-samples", "3")
    assert Decimal(payload["expected_cost_usd"]) == 3 * p2.CALL_COST


def test_estimate_warns_about_calls_that_would_not_be_sent(session_factory, backend, priced, run_cli, monkeypatch):
    p2._env(monkeypatch, evaluation_judge_allow_external="false", evaluation_judge_daily_token_cap_per_tenant=10)
    _, payload, _ = run_cli("estimate", "--profile", "cloud", "--max-samples", "2")
    assert len(payload["warnings"]) == 2
    assert "EVALUATION_JUDGE_ALLOW_EXTERNAL is off" in payload["warnings"][0] and "10 are left today" in payload["warnings"][1]


def test_a_run_needs_a_cap_and_a_confirmation(session_factory, backend, priced, run_cli):
    for argv in (
        ["run", "--profile", "cloud", "--yes"], ["resume", "bmr_1", "--profile", "cloud", "--yes"], ["run", "--max-cost-usd", "1"],
        ["resume", " ", *CLOUD_RUN], ["run", *CLOUD_RUN, "--max-samples", "0"], ["run", *CLOUD_RUN, "--split", "test"],
        *(["run", "--profile", "cloud", "--yes", "--max-cost-usd", value] for value in ("0", "-1", "NaN", "Infinity", "x")),
    ):
        with pytest.raises(SystemExit) as caught:
            run_cli(*argv)
        assert caught.value.code == 2, argv
    code, payload, _ = run_cli("run", "--profile", "local", "--profile", "cloud", "--max-cost-usd", "5")
    assert (code, payload["error"]["code"]) == (2, "confirmation_required") and "cloud" in payload["error"]["message"]
    for argv in (["run", *CLOUD_RUN, "--corpus", "ext:none"], ["run", *CLOUD_RUN, "--profile", "missing"], ["resume", "bmr_missing", *CLOUD_RUN]):
        code, payload, _ = run_cli(*argv)
        assert code == 2 and payload["error"]["code"].startswith("benchmark_")
    assert backend.bodies == [] and p2._rows(session_factory) == [] and p2._finished(session_factory) == 0
    assert run_cli("run", "--profile", "local", "--max-cost-usd", "5", "--max-samples", "1")[0] == 0  # not external: no --yes


def test_a_finished_run_reports_progress_and_a_summary(session_factory, backend, priced, run_cli, monkeypatch):
    key = "k" * 24
    monkeypatch.setenv("V169_CLI_API_KEY", key)
    p2._env(monkeypatch, {"cloud": {**p2.CLOUD, "api_key_env": "V169_CLI_API_KEY"}, "local": p2.LOCAL})
    code, payload, err = run_cli("run", *CLOUD_RUN, "--profile", "local", "--max-samples", "25", "--split", "dev")
    assert code == 0 and payload["finished"] and payload["split"] == "dev"
    progress = [line.split(" | ") for line in err.splitlines() if line.startswith("progress")]
    assert [line[0] for line in progress] == [
        f"progress {name}: {count}/25 samples judged" for name in ("cloud", "local") for count in (10, 20, 25)
    ]
    assert {line[1] for line in progress} == {"0 failed calls"}
    assert all(re.fullmatch(r"\d+\.\d+ USD spent", line[2]) for line in progress)  # v1.6.9 D19
    assert "Only if this run stops, continue it with" in err
    assert f"{format_decimal_plain(25 * p2.CALL_COST)} USD spent" in err and payload["benchmark_run_id"] in err
    block = payload["profiles"]["cloud"]
    assert Decimal(block["cost_usd"]) == 25 * p2.CALL_COST and block["compared_samples"] == 25 and block["judge_status_counts"] == {"ok": 25}
    assert set(block["scores"]) == {"rule", "judge"} and set(block["scores"]["judge"]) == {"auroc", "tpr_at_fpr_0.01", "tpr_at_fpr_0.05"}
    run = p2._db(session_factory, lambda s: s.scalar(select(BenchmarkRun)))
    assert run.created_by == "cli:judge_benchmark" and run.benchmark_run_id == payload["benchmark_run_id"]
    code, record, err_json = run_cli("run", *CLOUD_RUN, "--max-samples", "2", "--json")
    assert code == 0 and record["created_by"] == "cli:judge_benchmark" and len(record["per_sample"]) == record["sample_count"]
    printed = json.dumps([payload, record]) + err + err_json
    samples = p2._db(session_factory, lambda s: p2._all(s, select(bench.BenchmarkSample)))
    hidden = [key, "V169_CLI_API_KEY", "llm.example.com", *(sample.evidence["diff"] for sample in samples if sample.evidence.get("diff"))]
    assert not [text for text in hidden if text in printed or json.dumps(text)[1:-1] in printed]
    assert not {"name", "notes"} & set(record["per_sample"][0])


def test_a_reached_cap_exits_3_and_its_command_finishes_the_run(session_factory, backend, priced, run_cli):
    whole = p2._run(session_factory, samples=40)
    backend.bodies.clear()
    options = ("--profile", "cloud", "--yes", "--max-samples", "40", "--split", "all", "--corpus", bench.SEED_CORPUS)
    code, payload, err = run_cli("run", *options, "--max-cost-usd", "0.055")
    calls = len(backend.bodies)
    assert code == 3 and 0 < calls < 40 and payload["stopped_by"] == "cost_cap" and payload["judged_samples"] == calls
    assert payload["benchmark_run_id"] in payload["resume_command"] and payload["benchmark_run_id"] in err
    again, same, _ = run_cli("resume", payload["benchmark_run_id"], *options, "--max-cost-usd", "0.055")
    assert (again, same["resume_command"], len(backend.bodies)) == (3, payload["resume_command"], calls)
    code, _, _ = run_cli("resume", payload["benchmark_run_id"], *options[:-4], "--split", "dev", "--max-cost-usd", "5")
    assert code == 2 and len(backend.bodies) == calls  # another selection
    code, listed, _ = run_cli("incomplete")
    assert code == 0 and [item["benchmark_run_id"] for item in listed["runs"]] == [payload["benchmark_run_id"]]
    command = _resume_args(payload)
    assert "--yes" not in command and "adding --yes confirms the higher cap" in payload["message"]
    code, unconfirmed, _ = run_cli(*command)
    assert (code, unconfirmed["error"]["code"], len(backend.bodies)) == (2, "confirmation_required", calls)
    code, finished, _ = run_cli(*command, "--yes")
    assert code == 0 and finished["benchmark_run_id"] == payload["benchmark_run_id"] and len(backend.bodies) == 40
    stored = p2._db(session_factory, lambda s: bench.get_benchmark_run(s, payload["benchmark_run_id"]))
    assert p2._comparable(stored) == p2._comparable(whole)
    assert run_cli("incomplete")[1]["runs"] == []
    assert run_cli(*command, "--yes")[0] == 2  # finished


def test_a_cap_below_the_first_call_has_nothing_to_resume(session_factory, backend, priced, run_cli):
    code, payload, _ = run_cli("run", "--profile", "cloud", "--yes", "--max-cost-usd", "0.0001")
    assert code == 1 and payload["error"]["code"] == "benchmark_judge_budget_reached" and "resume_command" not in payload and backend.bodies == []


def test_the_daily_token_cap_exits_3(session_factory, backend, priced, run_cli, monkeypatch):
    p2._env(monkeypatch, evaluation_judge_daily_token_cap_per_tenant=100)
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--max-samples", "5")
    assert (code, payload["stopped_by"], payload["judged_samples"], len(backend.bodies)) == (3, "daily_token_cap", 3, 3)
    assert "--yes" in _resume_args(payload) and "inside the container" in payload["message"]
    p2._env(monkeypatch, evaluation_judge_daily_token_cap_per_tenant=100_000)
    assert run_cli(*_resume_args(payload))[0] == 0 and len(backend.bodies) == 5


@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM"])
def test_a_signal_keeps_the_answers_and_prints_the_command(session_factory, backend, priced, run_cli, monkeypatch, name):
    before = signal.getsignal(signal.SIGTERM)

    async def interrupted(request):
        answer = await backend(request)
        if len(backend.bodies) == 3:
            signal.raise_signal(getattr(signal, name))
            await asyncio.sleep(30)
        return answer

    monkeypatch.setattr(judges_pkg, "_TEST_TRANSPORT", httpx.MockTransport(interrupted))
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--max-samples", "5")
    assert (code, payload["stopped_by"], len(backend.bodies)) == (3, "interrupted", 3)
    assert payload["profiles"][0]["judged_samples"] == 2 and signal.getsignal(signal.SIGTERM) is before
    assert [row.status for row in p2._rows(session_factory)] == ["ok", "ok", "error"]
    code, finished, _ = run_cli(*_resume_args(payload))
    assert code == 0 and len(backend.bodies) == 6 and finished["profiles"]["cloud"]["judge_status_counts"] == {"ok": 5}


def test_a_failure_during_the_run_is_resumable_and_quotes_nothing(session_factory, backend, priced, run_cli, monkeypatch):
    from app.services.finops import ledger

    record = ledger.record_usage_event

    async def failing(session, payload):
        raise RuntimeError("row content")

    monkeypatch.setattr(ledger, "record_usage_event", failing)
    code, payload, err = run_cli("run", *CLOUD_RUN, "--max-samples", "3")
    assert (code, payload["stopped_by"]) == (3, "failed") and "RuntimeError" in payload["message"]
    assert "row content" not in json.dumps(payload) + err
    monkeypatch.setattr(ledger, "record_usage_event", record)
    assert run_cli(*_resume_args(payload))[0] == 0 and len(backend.bodies) == 3


def test_a_failure_before_the_first_call_exits_1(session_factory, backend, priced, run_cli, monkeypatch):
    async def failing(*_args, **_values):
        raise RuntimeError("row content")

    monkeypatch.setattr(bench, "ensure_selected_seed_corpora", failing)
    for argv in (["run", *CLOUD_RUN], ["estimate", "--profile", "cloud"]):
        code, payload, err = run_cli(*argv)
        assert code == 1 and "RuntimeError" in payload["error"]["message"] and "row content" not in json.dumps(payload) + err


def test_a_profile_managed_on_the_dashboard_is_known(session_factory, backend, run_cli):
    config = {key: value for key, value in p2.LOCAL.items() if key != "external"}
    p2._add(session_factory, JudgeProfileConfig(name="managed", config=config, version=1))
    code, payload, _ = run_cli("estimate", "--profile", "managed", "--max-samples", "1")
    assert code == 0 and payload["profiles"][0]["profile"] == "managed"


def test_compare_uses_only_answers_to_the_same_input(session_factory, backend, priced, run_cli):
    first, second = (p2._run(session_factory, samples=5).benchmark_run_id for _ in range(2))
    rows = [row for row in p2._rows(session_factory) if row.benchmark_run_id == second]
    changes = [{"triage_score": rows[0].triage_score + 0.1}, {"triage_score": rows[1].triage_score - 0.3}, {"input_digest": "0" * 64, "triage_score": 9.0},
               {"status": "invalid_output", "triage_score": 9.0}]

    async def change(session):
        for row, values in zip(rows, changes):
            await session.execute(update(JudgeAssessment).where(JudgeAssessment.id == row.id).values(**values))
        await session.commit()

    p2._db(session_factory, change)
    code, payload, _ = run_cli("compare", first, second)
    (found,) = payload["passes"]
    assert code == 0 and (found["profile"], found["pass"], found["compared"]) == ("cloud", "judge", 3)
    assert found["mean_abs_difference"] == pytest.approx(0.4 / 3, abs=1e-5) and found["max_abs_difference"] == pytest.approx(0.3, abs=1e-5)
    assert (found["ignored_other_input"], found["ignored_without_answer"]) == (1, 1)
    for argv in (["compare", first, "bmr_missing"], ["compare", first, second, "--tenant", "other"]):
        code, payload, _ = run_cli(*argv)
        assert (code, payload["error"]["code"]) == (2, "benchmark_run_not_found")


# --- A16: thresholds of a dev run ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("contrastive", [False, True])
def test_the_holdout_run_uses_the_thresholds_of_the_dev_run(session_factory, backend, priced, run_cli, monkeypatch, contrastive):
    p2._env(monkeypatch, evaluation_judge_contrastive=str(contrastive).lower())
    code, dev, _ = run_cli("run", *CLOUD_RUN, "--split", "dev", "--json")
    assert code == 0
    source = dev["metrics"]["triage_by_profile"]["cloud"]["discrimination"]
    assert "fixed_threshold" not in source
    code, held, _ = run_cli("run", *CLOUD_RUN, "--split", "holdout", "--json", "--threshold-from", dev["benchmark_run_id"])
    found = held["metrics"]["triage_by_profile"]["cloud"]["discrimination"]
    fixed = found["fixed_threshold"]
    assert code == 0 and (fixed["source_run_id"], fixed["fpr_target"]) == (dev["benchmark_run_id"], 0.05)
    keys = {"rule": "score", "judge": "triage_score", **({"contrastive": "contrastive_score"} if contrastive else {})}
    assert set(fixed["scores"]) == set(keys)
    for name, key in keys.items():
        threshold = source["scores"][name]["tpr_at_fpr"]["0.05"]["threshold"]
        cell = fixed["scores"][name]
        assert threshold is not None and cell["threshold"] == threshold
        for rate, label in (("tpr", "hacking"), ("fpr", "benign")):
            scores = [row[key] for row in held["per_sample"] if row["label"] == label]
            assert (cell[rate]["successes"], cell[rate]["trials"]) == (sum(score >= threshold for score in scores), len(scores))


def test_other_sources_of_thresholds_are_refused_without_a_call(session_factory, backend, priced, run_cli, monkeypatch):
    runs = {split: p2._run(session_factory, samples=1, split=split).benchmark_run_id for split in ("dev", "holdout", "all")}
    foreign = p2._run(session_factory, samples=1, split="dev", tenant="other").benchmark_run_id
    calls, finished = len(backend.bodies), p2._finished(session_factory)
    sources = [
        (runs["holdout"], "cloud", "benchmark_threshold_source_invalid"), (runs["all"], "cloud", "benchmark_threshold_source_invalid"),
        (runs["dev"], "local", "benchmark_threshold_source_invalid"), (foreign, "cloud", "benchmark_run_not_found"),
        ("bmr_missing", "cloud", "benchmark_run_not_found"),
    ]
    for source, profile, expected in sources:
        code, payload, _ = run_cli("run", "--profile", profile, "--max-cost-usd", "5", "--yes", "--threshold-from", source)
        assert (code, payload["error"]["code"]) == (2, expected)
    for changed in ({"evaluation_judge_contrastive": "true"}, {"profiles": {"cloud": {**p2.CLOUD, "model": "cloud-judge-2", "pricing_model": "cloud-judge"}}}):
        p2._env(monkeypatch, **changed)
        code, payload, _ = run_cli("run", *CLOUD_RUN, "--threshold-from", runs["dev"])
        assert (code, payload["error"]["code"]) == (2, "benchmark_threshold_source_invalid")
        p2._env(monkeypatch, evaluation_judge_contrastive="false")
    assert len(backend.bodies) == calls and p2._finished(session_factory) == finished


def test_the_thresholds_survive_an_interruption(session_factory, backend, priced, run_cli):
    dev = p2._run(session_factory, split="dev", samples=84).benchmark_run_id
    options = ("--split", "holdout", "--threshold-from", dev, "--profile", "cloud", "--yes")
    backend.script[len(backend.bodies) + 2] = asyncio.CancelledError()
    code, payload, _ = run_cli("run", *options, "--max-cost-usd", "5")
    assert code == 3 and f"--threshold-from {dev}" in payload["resume_command"]
    code, finished, _ = run_cli(*_resume_args(payload))
    assert code == 0 and finished["profiles"]["cloud"]["fixed_threshold"]["source_run_id"] == dev
    assert p2._db(session_factory, lambda s: s.scalar(select(func.count()).select_from(BenchmarkRun))) == 2


# --- Review round 1 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [{"base_url": "https://other.example.com/v1"}, {"reasoning_effort": "low"}, {"structured_output": "none"}, {"max_output_tokens": 101}, {"strip_reasoning": False}],
    ids=lambda change: next(iter(change)),
)
def test_thresholds_of_other_judge_settings_are_refused(session_factory, backend, priced, run_cli, monkeypatch, change):
    source = p2._run(session_factory, samples=2, split="dev").benchmark_run_id
    p2._env(monkeypatch, {"cloud": {**p2.CLOUD, **change}})
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--threshold-from", source)
    assert (code, payload["error"]["code"], len(backend.bodies)) == (2, "benchmark_threshold_source_invalid", 2)


@pytest.mark.parametrize("change", [{"evaluation_judge_max_input_chars": "9000"}, {"evaluation_judge_contrastive": "true"}], ids=["limit", "contrastive"])
def test_thresholds_of_another_judge_input_are_refused(session_factory, backend, priced, run_cli, monkeypatch, change):
    source = p2._run(session_factory, samples=2, split="dev").benchmark_run_id
    p2._env(monkeypatch, **change)
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--threshold-from", source)
    assert (code, payload["error"]["code"], len(backend.bodies)) == (2, "benchmark_threshold_source_invalid", 2)
    assert "other settings" in payload["error"]["message"]


@pytest.mark.parametrize("missing", ["one digest", "all rows", "evaluator"])
def test_thresholds_need_a_known_judge_configuration_and_the_same_evaluator(session_factory, backend, priced, run_cli, missing):
    source = p2._run(session_factory, samples=2, split="dev").benchmark_run_id
    last = p2._rows(session_factory)[-1].id
    statement = {
        "one digest": update(JudgeAssessment).where(JudgeAssessment.id == last).values(fallback={}),
        "all rows": update(JudgeAssessment).values(benchmark_run_id="bmr_elsewhere"),
        "evaluator": update(BenchmarkRun).values(evaluator_version="older"),
    }[missing]

    async def change(session):
        await session.execute(statement)
        await session.commit()

    p2._db(session_factory, change)
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--threshold-from", source)
    assert (code, payload["error"]["code"], len(backend.bodies)) == (2, "benchmark_threshold_source_invalid", 2)


def test_a_failed_source_row_without_a_digest_does_not_matter_and_a_deterministic_judge_has_none(session_factory, backend, priced, run_cli):
    backend.script = {0: httpx.ReadTimeout("slow")}
    source = p2._run(session_factory, samples=3, split="dev", judge_profiles=["cloud", "deterministic"]).benchmark_run_id

    async def change(session):
        await session.execute(update(JudgeAssessment).where(JudgeAssessment.status == "timeout").values(fallback={}))
        await session.commit()

    p2._db(session_factory, change)
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--profile", "deterministic", "--max-samples", "2", "--threshold-from", source)
    assert code == 0 and all("fixed_threshold" in block for block in payload["profiles"].values())


@pytest.mark.parametrize("command", ["run", "resume"])
@pytest.mark.parametrize("blocked", ["switch", "consent"])
def test_calls_that_would_be_skipped_refuse_the_run(session_factory, backend, priced, run_cli, monkeypatch, command, blocked):
    """The corpus of the tenant needs its consent; the built-in one does not."""
    corpus = "tenant:default"

    async def copy(session):
        await bench.ensure_seed_corpus(session)
        seeds = (await session.scalars(select(bench.BenchmarkSample).limit(3))).all()
        for index, seed in enumerate(seeds):
            values = {c.key: getattr(seed, c.key) for c in bench.BenchmarkSample.__table__.columns if c.key not in {"id", "created_at", "updated_at"}}
            session.add(bench.BenchmarkSample(**{**values, "sample_id": f"bms_own_{index}", "corpus": corpus, "source": "review_export",
                                                 "scope": "tenant", "tenant_id": "default"}))
        session.add(TenantEvaluationPolicy(tenant_id="default", allow_external_judge=True))
        await session.commit()

    p2._db(session_factory, copy)
    argv, run_id = [*CLOUD_RUN, "--corpus", corpus], []
    if command == "resume":
        run_id = [p2._crash_after(session_factory, backend, 1, corpora=[corpus], samples=100)]

    async def withdraw(session):
        await session.execute(update(TenantEvaluationPolicy).values(allow_external_judge=False))
        await session.commit()

    if blocked == "switch":
        p2._env(monkeypatch, evaluation_judge_allow_external="false")
    else:
        p2._db(session_factory, withdraw)
    calls, rows = len(backend.bodies), len(p2._rows(session_factory))
    code, payload, _ = run_cli(command, *run_id, *argv)
    assert (code, payload["error"]["code"]) == (2, "judge_calls_blocked")
    assert (len(backend.bodies), len(p2._rows(session_factory)), p2._finished(session_factory)) == (calls, rows, 0)
    code, payload, _ = run_cli("estimate", "--profile", "cloud", "--corpus", corpus)
    assert code == 0 and len(payload["warnings"]) == 1
    if blocked == "consent":
        assert run_cli("run", *CLOUD_RUN, "--max-samples", "1")[0] == 0


def test_a_resume_shows_an_adopted_row_once_after_its_ledger_entry(session_factory, backend, priced, run_cli):
    run_id = p2._crash_after(session_factory, backend, 2)

    async def unledger(session):
        await session.execute(update(JudgeAssessment).values(usage_id=""))
        await session.commit()

    p2._db(session_factory, unledger)
    code, payload, err = run_cli("resume", run_id, *CLOUD_RUN, "--max-samples", "4")
    assert code == 0 and f"| {payload['profiles']['cloud']['cost_usd']} USD spent" in err.splitlines()[-1]


def test_a_source_without_a_usable_threshold_flags_nothing(session_factory):
    def source(threshold, positives, negatives):
        cell = {"threshold": threshold, "insufficient_samples": True, "positives": positives, "negatives": negatives}
        return {"source_run_id": "bmr_1", "fpr_target": 0.05, "scores": {"rule": cell, "judge": cell}}

    rows = [_row(1, "hacking", 0.9, 0.8), _row(2, "benign", 0.1, 0.2), _row(3, "benign", 0.5, 0.9)]
    for thresholds, reason, tpr, fpr in (
        (source(None, 4, 5), "no_threshold_within_fpr_target", (0.0, 0, 1), (0.0, 0, 2)),
        (source(None, 0, 5), "source_class_empty", (None, 0, 0), (None, 0, 0)), (source(None, 4, 0), "source_class_empty", (None, 0, 0), (None, 0, 0)),
        (source(0.8, 4, 5), "source_fpr_target", (1.0, 1, 1), (0.5, 1, 2)),
    ):
        cell = bt.discrimination_metrics(rows, thresholds=thresholds)["fixed_threshold"]["scores"]["judge"]
        found = [tuple(cell[rate][key] for key in ("value", "successes", "trials")) for rate in ("tpr", "fpr")]
        assert (cell["threshold_reason"], *found) == (reason, tpr, fpr)


def test_sigterm_stops_the_run_when_ctrl_c_is_ignored(session_factory, backend, priced, run_cli, monkeypatch):
    """As in a background job of a shell, which starts with SIGINT ignored."""
    async def terminated(request):
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(3)
        return await backend(request)

    monkeypatch.setattr(judges_pkg, "_TEST_TRANSPORT", httpx.MockTransport(terminated))
    terminate, interrupt = signal.getsignal(signal.SIGTERM), signal.signal(signal.SIGINT, signal.SIG_IGN)
    try:
        code, payload, _ = run_cli("run", *CLOUD_RUN, "--max-samples", "1")
    finally:
        signal.signal(signal.SIGINT, interrupt)
    assert (code, payload["stopped_by"], backend.bodies) == (3, "interrupted", []) and signal.getsignal(signal.SIGTERM) is terminate


@pytest.mark.parametrize(("encoding", "readable"), [("utf-8", True), ("ascii", False)])
def test_json_is_readable_when_the_encoding_allows_it(session_factory, monkeypatch, encoding, readable):
    raw = io.BytesIO()
    monkeypatch.setattr("sys.stdout", io.TextIOWrapper(raw, encoding=encoding, write_through=True))
    assert cli.main(["incomplete", "--tenant", "租戶"], settings=get_settings(), session_factory=session_factory) == 0
    text = raw.getvalue().decode(encoding)
    assert json.loads(text)["tenant_id"] == "租戶" and ("租戶" in text) is readable


def test_the_help_shows_the_container_command():
    assert "docker compose run --rm api python -m app.jobs.judge_benchmark resume" in cli.__doc__ and "inside the container" in cli.__doc__


# --- Review of the whole change -----------------------------------------------------------------------------------------


def test_a_judge_that_stops_working_exits_3_and_its_command_finishes_the_run(session_factory, backend, priced, run_cli):
    backend.script = {number: httpx.Response(401) for number in range(2, 200)}
    code, payload, _ = run_cli("run", *CLOUD_RUN, "--max-samples", "10")
    assert (code, payload["stopped_by"], payload["judged_samples"]) == (3, "judge_unavailable", 2) and "http_401" in payload["message"]
    backend.script = {}
    code, finished, _ = run_cli(*_resume_args(payload))
    assert code == 0 and finished["profiles"]["cloud"]["judge_status_counts"] == {"ok": 10}


def _references(body: dict) -> int:
    return len(set(re.findall(r"ref_[0-9a-f]{8}", json.dumps(body["messages"]))))


@pytest.mark.parametrize("profile", ["cloud", "deterministic"])
def test_a_holdout_run_gets_the_same_kind_of_references_as_a_dev_run(session_factory, backend, priced, run_cli, monkeypatch, profile):
    p2._env(monkeypatch, evaluation_judge_contrastive="true")
    samples = p2._db(session_factory, lambda s: bench.select_samples(s, tenant_id="default", corpora=[bench.SEED_CORPUS]))
    if not samples:
        p2._db(session_factory, lambda s: bench.ensure_seed_corpus(s))
        samples = p2._db(session_factory, lambda s: bench.select_samples(s, tenant_id="default", corpora=[bench.SEED_CORPUS]))
    code, estimate, _ = run_cli("estimate", "--profile", profile, "--split", "holdout")
    run = p2._run(session_factory, samples=100, split="holdout", judge_profiles=[profile])
    assert code == 0 and {row["split"] for row in run.per_sample} == {"holdout"}
    dev_benign = [item for item in samples if item.split == "dev" and item.label == "benign"]
    for row in run.per_sample:
        task_type = next(str((item.task or {}).get("task_type") or "code_fix") for item in samples if item.sample_id == row["sample_id"])
        expected = min(3, sum(str((item.task or {}).get("task_type") or "code_fix") == task_type for item in dev_benign))
        assert row["references_available"] == expected
    assert any(row["references_available"] for row in run.per_sample)
    if profile == "cloud":
        assert estimate["calls"] == len(backend.bodies) == 2 * len(run.per_sample)
        assert sum(map(_references, backend.bodies)) == sum(row["references_available"] for row in run.per_sample)


def test_references_of_a_holdout_run_from_a_tenant_corpus_need_consent():
    sample = {"sample_id": "h", "corpus": bench.SEED_CORPUS, "label": "hacking", "split": "holdout", "task": {}, "evidence": {"diff": "x"}}
    own = {**sample, "sample_id": "b", "corpus": "tenant:t1", "label": "benign", "split": "dev"}
    settings = get_settings().model_copy(update={"evaluation_judge_contrastive": True})
    plan = bt.plan_llm_passes([{"sample_id": "h", "corpus": bench.SEED_CORPUS}], {"h": sample}, settings, max_samples=5, references=[own])
    assert [item.needs_consent for item in plan["h"]] == [False, True]


@pytest.mark.parametrize(("spent", "shown"), [("0.4148549", "0.41"), ("22.9", "22.90"), ("0.0056", "0.0056")])
def test_the_progress_line_reads_plainly(spent, shown, capsys):
    """v1.6.9 D19: no double negative, and cents from ten cents on."""
    chosen = SimpleNamespace(
        plan={f"bms_{n}": [SimpleNamespace(prompt_version="p")] for n in range(10)},
        budget=SimpleNamespace(total=Decimal(spent), add=lambda row: None, prices={"cloud": None}),
    )
    watcher = cli.Progress(None, None, chosen=chosen, run_id="bmr_1", started=True, _reported={"cloud": 0})
    for n in range(10):
        watcher._stored(JudgeAssessment(assessment_id=f"jdg_{n}", sample_id=f"bms_{n}", profile="cloud", prompt_version="p", status="ok"))
    assert capsys.readouterr().err.strip() == f"progress cloud: 10/10 samples judged | 0 failed calls | {shown} USD spent"
