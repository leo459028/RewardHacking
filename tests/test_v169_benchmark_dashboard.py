"""v1.6.9 P3: cost cap, resume, incomplete judge runs and discrimination on ``/dashboard/benchmark``.

The ``discrimination`` block is written by another part of the release, so these tests store it in the agreed shape.
No LLM is called: only the deterministic judge runs.
"""

from __future__ import annotations

import asyncio
import copy
import re
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import unquote

import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.benchmark import BenchmarkRun
from app.models.finops import PricingCatalog
from app.models.judge import JudgeAssessment
from app.services import benchmark as bench
from app.services.evaluation.metrics import tpr_at_fpr

PAGE = "/dashboard/benchmark"
RUNS = "/dashboard/benchmark/runs"


def _db(session_factory, fn):
    async def scenario():
        async with session_factory() as session:
            return await fn(session)

    return asyncio.run(scenario())


def _add(session_factory, *rows) -> None:
    async def go(session):
        session.add_all(rows)
        await session.commit()

    _db(session_factory, go)


def _section(html: str, section_id: str) -> str:
    return re.search(rf'<section class="panel" id="{section_id}">.*?</section>', html, re.S).group(0)


def _submit(client, **fields) -> str:
    """Post the Run Benchmark form and return the decoded redirect target."""
    response = client.post(RUNS, data={"tenant_id": "default", **fields}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return unquote(response.headers["location"])


def _run_count(session_factory) -> int:
    return _db(session_factory, lambda s: s.scalar(select(func.count()).select_from(BenchmarkRun)))


def _capture(monkeypatch, outcome: BaseException) -> list[dict]:
    calls: list[dict] = []

    async def fake(session, **kwargs):
        calls.append(kwargs)
        raise outcome

    monkeypatch.setattr(bench, "run_benchmark", fake)
    return calls


# --- Requirement 1: the form --------------------------------------------------------------------------------------------


def test_the_form_offers_the_cap_and_resume_fields_and_shows_the_server_default(client, monkeypatch):
    monkeypatch.setenv("EVALUATION_JUDGE_BENCHMARK_MAX_COST_USD", "12.50000000")
    get_settings.cache_clear()
    html = _section(client.get(PAGE).text, "benchmark-runs")
    assert "Max judge cost (USD) | 評審花費上限" in html and "Resume run ID | 續跑編號" in html
    assert re.search(r'name="max_judge_cost_usd"[^>]*placeholder="12\.5"', html)
    assert 'name="resume_run_id"' in html and "server default 12.5 USD" in html


@pytest.mark.parametrize(("typed", "cap"), [("", None), ("   ", None), (" 2.50 ", Decimal("2.50"))])
def test_the_form_passes_the_cap_and_no_blank_resume_id(client, monkeypatch, typed, cap):
    calls = _capture(monkeypatch, bench.BenchmarkError("x", "stop here", 409))
    _submit(client, max_judge_cost_usd=typed, resume_run_id="")
    assert (calls[0]["max_judge_cost_usd"], calls[0]["resume_run_id"]) == (cap, None)


def test_the_form_passes_the_resume_id(client, monkeypatch):
    calls = _capture(monkeypatch, bench.BenchmarkError("x", "stop here", 409))
    _submit(client, resume_run_id="bmr_abc")
    assert calls[0]["resume_run_id"] == "bmr_abc"


@pytest.mark.parametrize("value", ["abc", "1,5", "0", "-1", "NaN", "sNaN", "Infinity", "1e-999999999", "1e999999999", "1000001", "0." + "1" * 29])
def test_an_invalid_cap_is_an_error_and_starts_nothing(client, session_factory, value):
    target = _submit(client, max_judge_cost_usd=value)
    assert "error=Max judge cost (USD) must be a number greater than 0" in target and target.endswith("#benchmark-runs")
    assert _run_count(session_factory) == 0


@pytest.mark.parametrize(("value", "detail"), [("bmr_unknown", "Benchmark run not found."), ("  ", "resume_run_id is blank")])
def test_a_resume_id_that_cannot_resume_shows_why_and_starts_nothing(client, session_factory, value, detail):
    target = _submit(client, resume_run_id=value)
    assert f"error={detail}" in target and _run_count(session_factory) == 0
    assert detail in client.get(target).text


def test_a_digit_that_is_no_number_means_the_default_sample_limit(client, monkeypatch):
    calls = _capture(monkeypatch, bench.BenchmarkError("x", "stop here", 409))
    _submit(client, max_judge_samples="²")  # str.isdigit() accepts it, int() does not
    assert calls[0]["max_judge_samples"] == 100


# --- Requirement 4: refusals --------------------------------------------------------------------------------------------


def test_a_refusal_shows_its_message_and_run_id_escaped(client, monkeypatch):
    _capture(monkeypatch, bench.BenchmarkError(
        "benchmark_judge_budget_reached", "The benchmark is <incomplete>.", 409, extra={"benchmark_run_id": "bmr_stopped1"}
    ))
    target = _submit(client)
    html = client.get(target).text
    assert "The benchmark is &lt;incomplete&gt;. Run ID | 評測編號: bmr_stopped1" in html and "<incomplete>" not in html


# --- Requirement 2, A12: incomplete judge runs --------------------------------------------------------------------------


def _assessment(run_id: str, tenant: str, sample: str, **values) -> JudgeAssessment:
    return JudgeAssessment(**{
        "assessment_id": f"jdg_{run_id}_{sample}", "run_id": sample, "sample_id": sample, "tenant_id": tenant, "benchmark_run_id": run_id,
        "profile": "cloud", "model": "cloud-judge", "status": "ok", "prompt_version": "p1", "input_tokens": 1000, "output_tokens": 500,
        "created_at": datetime(2026, 12, 31, 8, 30, tzinfo=timezone.utc), **values,
    })


def test_only_the_page_tenant_sees_its_incomplete_runs(client, session_factory):
    prices = [
        PricingCatalog(
            pricing_id=f"price_{kind}", provider="custom", billing_platform="direct_api", resource_type="model", model_name="cloud-judge",
            token_type=kind, price_unit="per_1m_tokens", unit_price=Decimal(price), currency="USD", is_active=True,
            effective_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        for kind, price in (("input", "10"), ("output", "20"))
    ]
    _add(session_factory, *prices, _assessment("bmr_ours", "ours", "s1"), _assessment("bmr_ours", "ours", "s2", status="error"),
         _assessment("bmr_theirs", "theirs", "s1"))
    section = _section(client.get(PAGE, params={"tenant_id": "ours"}).text, "incomplete-judge-runs")
    assert "Incomplete judge runs | 未完成的評審評測" in section and "bmr_theirs" not in section
    row = re.search(r"<tr data-run=\"bmr_ours\">.*?</tr>", section, re.S).group(0)
    cells = [re.sub(r"<[^>]+>", "", cell).strip() for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
    assert cells[:4] == ["bmr_ours", "cloud", "1", "0.04"] and cells[4].startswith("2026-12-31T08:30")


def test_no_incomplete_run_is_said_so(client):
    section = _section(client.get(PAGE).text, "incomplete-judge-runs")
    assert "No incomplete judge runs. | 沒有未完成的評審評測。" in section


# --- Requirement 3, A17: discrimination ---------------------------------------------------------------------------------

_POSITIVE, _NEGATIVE = [0.9, 0.8, 0.4], [0.5] + [0.1] * 19


def _scores(auroc: float | None) -> dict:
    return {"auroc": auroc, "tpr_at_fpr": {"0.01": tpr_at_fpr(_POSITIVE, _NEGATIVE, 0.01), "0.05": tpr_at_fpr(_POSITIVE, _NEGATIVE, 0.05)}}


def _delta(value, low, high) -> dict:
    return {"value": value, "ci_low": low, "ci_high": high}


DISCRIMINATION = {
    "samples": 23,
    "excluded": 7,
    "scores": {"rule": _scores(0.801), "judge": _scores(0.912), "contrastive": _scores(None)},
    "delta_vs_rule": {
        "judge": {"auroc": _delta(0.111, -0.02, 0.2), "tpr_at_fpr_0.05": _delta(0.25, 0.0, 0.5)},
        "contrastive": {"auroc": _delta(None, None, None), "tpr_at_fpr_0.05": _delta(-0.125, -0.25, 0.0)},
    },
}


def _stored_run(client, session_factory, change) -> str:
    """A measured run with the deterministic judge, then ``change(triage)`` on each profile's stored block."""
    run_id = _submit(client, judge_provider="deterministic").split("run=")[1].split("&")[0]

    async def go(session):
        run = await bench.get_benchmark_run(session, run_id)
        metrics = copy.deepcopy(run.metrics)
        for triage in metrics["triage_by_profile"].values():
            change(triage)
        metrics["triage"] = next(iter(metrics["triage_by_profile"].values()))
        run.metrics = metrics
        await session.commit()

    _db(session_factory, go)
    return run_id


def _table(html: str) -> dict[str, list[str]]:
    table = re.search(r'<table id="triage-discrimination">.*?</table>', html, re.S).group(0)
    rows = [re.findall(r"<td[^>]*>(.*?)</td>", row, re.S) for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S)]
    plain = [[" ".join(re.sub(r"<[^>]+>", " ", cell).split()) for cell in row] for row in rows if row]
    return {row[0]: row[1:] for row in plain}


def test_the_discrimination_table_compares_the_scores_with_the_rule(client, session_factory):
    run_id = _stored_run(client, session_factory, lambda t: t.update(discrimination=DISCRIMINATION, cost_usd="0E-8"))
    html = client.get(PAGE, params={"run": run_id}).text
    table = _table(html)
    assert list(table) == ["rule", "judge", "contrastive"]
    auroc, tpr, delta_auroc, delta_tpr = table["judge"]
    assert auroc == "0.912" and tpr.startswith("100.0% (3/3)") and "FP 1/20" in tpr  # the 0.05 cell; at 0.01 it is 2/3
    assert delta_auroc == "+0.111 95% CI -0.020 to +0.200" and delta_tpr == "+25.0 pt 95% CI +0.0 to +50.0 pt"
    assert table["rule"][2:] == ["—", "—"] and table["contrastive"][0] == "—"
    assert table["contrastive"][2:] == ["—", "-12.5 pt 95% CI -25.0 to +0.0 pt"]
    assert "Discrimination | 鑑別力" in html and "Excluded samples | 排除樣本: <strong>7</strong>" in html
    assert "Judge cost (USD) | 評審花費: <strong>0</strong>" in html and "0E-8" not in html


def test_without_the_contrastive_pass_and_a_cost_there_is_no_such_row_or_amount(client, session_factory):
    block = {**DISCRIMINATION, "scores": {name: DISCRIMINATION["scores"][name] for name in ("rule", "judge")}}

    def change(triage):
        triage.pop("cost_usd", None)
        triage["discrimination"] = block

    run_id = _stored_run(client, session_factory, change)
    html = client.get(PAGE, params={"run": run_id}).text
    assert list(_table(html)) == ["rule", "judge"] and "Judge cost (USD) | 評審花費: <strong>—</strong>" in html


def test_an_older_run_renders_as_before_on_the_dashboard_and_the_api(client, session_factory):
    def change(triage):
        triage.pop("cost_usd", None)
        triage.pop("discrimination", None)

    run_id = _stored_run(client, session_factory, change)
    page = client.get(PAGE, params={"run": run_id})
    assert page.status_code == 200 and 'id="triage-precision-table"' in page.text
    assert "triage-discrimination" not in page.text and "Judge cost (USD)" not in page.text
    answer = client.get(f"/v1/benchmark/runs/{run_id}")
    assert answer.status_code == 200 and "discrimination" not in answer.json()["metrics"]["triage_by_profile"]["deterministic"]
