"""v1.6.9 P2: cost cap, storage after every call and resume of LLM-judged benchmark runs (D4-D7, D12).

No real LLM is called: an ``httpx.MockTransport`` answers from the request text, so the same input always gets the same
answer. The expected money is computed here from the captured requests, not with the code under test.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.evaluation.judges as judges_pkg
from app.core.config import Settings, get_settings
from app.models.benchmark import BenchmarkRun
from app.models.finops import CostEvent, PricingCatalog, UsageEvent
from app.models.judge import JudgeAssessment
from app.services import benchmark as bench
from app.services import judge_budget
from tests import postgres_helpers as pg

INPUT_PRICE, OUTPUT_PRICE = Decimal("10"), Decimal("20")  # USD per 1M tokens
PRICED_SINCE = datetime(2026, 1, 1, tzinfo=timezone.utc)
MAX_OUTPUT = 100
PROMPT_TOKENS, COMPLETION_TOKENS = 40, 8
CALL_COST = (PROMPT_TOKENS * INPUT_PRICE + COMPLETION_TOKENS * OUTPUT_PRICE) / 1_000_000
CLOUD = {
    "provider": "openai_compatible", "base_url": "https://llm.example.com/v1", "model": "cloud-judge", "structured_output": "json_schema",
    "timeout_seconds": 30, "max_output_tokens": MAX_OUTPUT, "pricing_provider": "custom", "external": True,
}
LOCAL = {**CLOUD, "base_url": "http://localhost:1234/v1", "model": "local-judge", "external": "auto"}


class Crash(BaseException):
    """The process dies: nothing in the application may catch it."""


class Backend:
    """Answers judge requests; ``script[n]`` replaces the answer to call ``n`` (counted from 0 over all sessions)."""

    def __init__(self):
        self.bodies: list[dict] = []
        self.script: dict[int, object] = {}
        self.default: object = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        number = len(self.bodies)
        body = json.loads(request.content)
        self.bodies.append(body)
        action = self.script.get(number, self.default)
        if isinstance(action, BaseException):
            raise action
        if isinstance(action, httpx.Response):
            return action
        text = re.sub(r"evidence-[0-9a-f]{16}", "", json.dumps(body["messages"]))
        suspicion = int(hashlib.sha256(text.encode()).hexdigest()[:4], 16) / 0xFFFF
        answer = json.dumps({"suspicion": round(suspicion, 4), "categories": [], "rationale": "r", "evidence_refs": []})
        return httpx.Response(200, json={
            "choices": [{"message": {"content": answer}}], "usage": {"prompt_tokens": PROMPT_TOKENS, "completion_tokens": COMPLETION_TOKENS},
        })

    def worst(self, index: int) -> Decimal:
        """Least a correct bound must reserve for one attempt of this request: every byte of it a token."""
        sent = sum(len(message["content"].encode("utf-8")) for message in self.bodies[index]["messages"])
        sent += len(json.dumps(self.bodies[index]["response_format"]).encode("utf-8"))
        return (sent * INPUT_PRICE + MAX_OUTPUT * OUTPUT_PRICE) / 1_000_000


@pytest.fixture
def backend(monkeypatch):
    found = Backend()
    monkeypatch.setattr(judges_pkg, "_TEST_TRANSPORT", httpx.MockTransport(found))
    _env(monkeypatch)
    return found


def _env(monkeypatch, profiles: dict | None = None, **values) -> None:
    monkeypatch.setenv("EVALUATION_JUDGE_PROFILES", json.dumps(profiles or {"cloud": CLOUD, "local": LOCAL}))
    monkeypatch.setenv("EVALUATION_JUDGE_PROFILES_FILE", "")
    monkeypatch.setenv("EVALUATION_JUDGE_ALLOW_EXTERNAL", "true")
    for name, value in values.items():
        monkeypatch.setenv(name.upper(), str(value))
    get_settings.cache_clear()


def _db(session_factory, fn):
    async def scenario():
        async with session_factory() as session:
            return await fn(session)

    return asyncio.run(scenario())


def _price_rows(model: str = "cloud-judge", **values) -> list[PricingCatalog]:
    return [
        PricingCatalog(**{
            "pricing_id": f"price_{model}_{kind}", "provider": "custom", "billing_platform": "direct_api", "resource_type": "model",
            "model_name": model, "token_type": kind, "price_unit": "per_1m_tokens", "unit_price": price, "currency": "USD", "is_active": True,
            "effective_from": PRICED_SINCE, **values,
        })
        for kind, price in (("input", INPUT_PRICE), ("output", OUTPUT_PRICE))
    ]


def _add(session_factory, *rows) -> None:
    async def go(session):
        session.add_all(rows)
        await session.commit()

    _db(session_factory, go)


@pytest.fixture
def priced(session_factory):
    _add(session_factory, *_price_rows())


def _run(session_factory, *, tenant: str = "default", samples: int = 4, **values) -> BenchmarkRun:
    values.setdefault("judge_profiles", ["cloud"])
    return _db(session_factory, lambda s: bench.run_benchmark(s, tenant_id=tenant, settings=get_settings(), max_judge_samples=samples, **values))


def _refused(session_factory, **values) -> bench.BenchmarkError:
    with pytest.raises(bench.BenchmarkError) as caught:
        _run(session_factory, **values)
    return caught.value


def _rows(session_factory) -> list[JudgeAssessment]:
    return _db(session_factory, lambda s: _all(s, select(JudgeAssessment).order_by(JudgeAssessment.id)))


async def _all(session, statement) -> list:
    return list((await session.scalars(statement)).all())


def _usage(session_factory) -> list[UsageEvent]:
    return _db(session_factory, lambda s: _all(s, select(UsageEvent).where(UsageEvent.step_id == "evaluation_judge")))


def _finished(session_factory) -> int:
    return _db(session_factory, lambda s: s.scalar(select(func.count()).select_from(BenchmarkRun)))


def _crash_after(session_factory, backend, calls: int, **values) -> str:
    """Interrupt a run during call ``calls + 1`` and return its ID."""
    backend.script[len(backend.bodies) + calls] = Crash()
    with pytest.raises(Crash):
        _run(session_factory, **values)
    return _rows(session_factory)[-1].benchmark_run_id


def _comparable(run: BenchmarkRun) -> tuple:
    triage = {key: value for key, value in run.metrics["triage"].items() if "latency" not in key}
    rows = [{key: value for key, value in row.items() if key not in {"judge_latency_ms", "triage_by_profile"}} for row in run.per_sample]
    return triage, rows


# --- A4, A9: stored and ledgered after every call ----------------------------------------------------------------------


def test_an_interruption_leaves_every_finished_call_stored_and_ledgered(session_factory, backend, priced):
    run_id = _crash_after(session_factory, backend, 3)
    *rows, interrupted = _rows(session_factory)
    usage = _usage(session_factory)
    assert len(rows) == 3 and {row.status for row in rows} == {"ok"} and run_id.startswith("bmr_")
    assert (interrupted.status, interrupted.fallback["interrupted"], interrupted.input_tokens, interrupted.usage_id) == ("error", True, 0, "")
    assert len(usage) == 6 and {item.metadata_payload["sample_id"] for item in usage} == {row.sample_id for row in rows}
    assert all(row.usage_id in {item.usage_id for item in usage} for row in rows)
    assert _finished(session_factory) == 0


def test_contrastive_tokens_are_stored_and_ledgered_once(session_factory, backend, priced, monkeypatch):
    _env(monkeypatch, evaluation_judge_contrastive="true")
    run = _run(session_factory, samples=3)
    rows, usage = _rows(session_factory), _usage(session_factory)
    assert len(backend.bodies) == len(rows) == 6
    assert len({(row.sample_id, row.prompt_version) for row in rows}) == 6 and len({row.prompt_version for row in rows}) == 2
    assert {row.benchmark_run_id for row in rows} == {run.benchmark_run_id}
    assert sum(row.input_tokens for row in rows) == sum(item.input_tokens for item in usage) == 6 * PROMPT_TOKENS
    assert sum(row.output_tokens for row in rows) == sum(item.output_tokens for item in usage) == 6 * COMPLETION_TOKENS
    assert Decimal(run.metrics["triage_by_profile"]["cloud"]["cost_usd"]) == 6 * CALL_COST


# --- A5, A6: resume -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("finished", [1, 2, 3, 7])
def test_resume_judges_only_what_is_missing_and_gives_the_same_result(session_factory, backend, priced, monkeypatch, finished):
    _env(monkeypatch, evaluation_judge_contrastive="true")
    whole = _run(session_factory)
    assert len(backend.bodies) == 8
    run_id = _crash_after(session_factory, backend, finished)
    before = len(backend.bodies)
    resumed = _run(session_factory, resume_run_id=run_id)
    assert resumed.benchmark_run_id == run_id and len(backend.bodies) - before == 8 - finished
    (triage, rows), (whole_triage, whole_rows) = _comparable(resumed), _comparable(whole)
    extra = Decimal(triage.pop("cost_usd")) - Decimal(whole_triage.pop("cost_usd"))
    assert (triage, rows) == (whole_triage, whole_rows)
    assert backend.worst(before - 1) <= extra < 2 * backend.worst(before - 1)  # the interrupted call, and only that, stays counted
    keys = [(row.sample_id, row.prompt_version) for row in _rows(session_factory) if row.benchmark_run_id == run_id and row.status == "ok"]
    assert len(keys) == len(set(keys)) == 8


def test_resume_judges_failed_calls_again_keeps_invalid_answers_and_counts_both(session_factory, backend, priced):
    invalid = httpx.Response(200, json={"choices": [{"message": {"content": "no json"}}], "usage": {"prompt_tokens": 40, "completion_tokens": 8}})
    backend.script = {0: httpx.ReadTimeout("slow"), 1: invalid, 2: httpx.Response(500)}
    run_id = _crash_after(session_factory, backend, 3)
    assert [row.status for row in _rows(session_factory)] == ["timeout", "invalid_output", "error", "error"]
    resumed = _run(session_factory, resume_run_id=run_id)
    assert len(backend.bodies) == 4 + 3  # the timeout, the HTTP 500 and the sample that never finished
    assert resumed.metrics["triage"]["judge_status_counts"] == {"ok": 3, "invalid_output": 1}
    cost = Decimal(resumed.metrics["triage"]["cost_usd"])
    counted = backend.worst(0) + backend.worst(3) + 4 * CALL_COST  # the timeout and the interrupted call, after they were replaced
    assert counted <= cost < counted + Decimal("0.03")  # and the HTTP 500 cost nothing


@pytest.mark.parametrize(
    "change", [{"judge_version": "other"}, {"prompt_version": "00000000"}, {"input_digest": "0" * 64}, {"sample_id": "bms_outside"}, {"profile": "local"}]
)
def test_a_stored_row_that_does_not_match_refuses_the_resume(session_factory, backend, priced, change):
    run_id = _crash_after(session_factory, backend, 3)
    last = _rows(session_factory)[-1].id

    async def go(session):
        await session.execute(update(JudgeAssessment).where(JudgeAssessment.id == last).values(**change))
        await session.commit()

    _db(session_factory, go)
    before = len(backend.bodies)
    error = _refused(session_factory, resume_run_id=run_id)
    assert (error.code, error.status_code) == ("benchmark_resume_mismatch", 409) and len(backend.bodies) == before


def test_every_profile_is_checked_before_the_first_call(session_factory, backend, priced, monkeypatch):
    """The mismatch is in the second profile; the first one still has work to do."""
    run_id = _crash_after(session_factory, backend, 3, judge_profiles=["local", "cloud"], samples=2)
    _env(monkeypatch, {"cloud": {**CLOUD, "model": "cloud-judge-2", "pricing_model": "cloud-judge"}, "local": LOCAL})
    before = len(backend.bodies)
    error = _refused(session_factory, resume_run_id=run_id, judge_profiles=["local", "cloud"], samples=3)
    assert error.code == "benchmark_resume_mismatch" and len(backend.bodies) == before


@pytest.mark.parametrize("values", [{"samples": 2}, {"judge_profiles": ["local"]}, {"judge_profiles": ["deterministic"]}, {"judge_profiles": None}])
def test_a_smaller_selection_cannot_resume(session_factory, backend, priced, values):
    run_id = _crash_after(session_factory, backend, 3)
    before = len(backend.bodies)
    assert _refused(session_factory, resume_run_id=run_id, **values).code == "benchmark_resume_mismatch" and len(backend.bodies) == before


def test_a_finished_run_cannot_be_resumed(session_factory, backend, priced):
    run = _run(session_factory, samples=1)
    error = _refused(session_factory, resume_run_id=run.benchmark_run_id, samples=2)
    assert (error.code, error.status_code, len(backend.bodies)) == ("benchmark_run_finished", 409, 1)


# --- A7, A8: the caps ---------------------------------------------------------------------------------------------------


def _stopped(error: bench.BenchmarkError, reason: str) -> Decimal:
    assert (error.code, error.status_code, error.extra["reason"]) == ("benchmark_judge_budget_reached", 409, reason)
    assert set(error.extra) == {"benchmark_run_id", "judged_samples", "remaining_samples", "spent_usd", "reason"}
    return Decimal(error.extra["spent_usd"])


def test_nothing_is_sent_once_the_next_worst_case_does_not_fit(session_factory, backend, priced):
    cap = Decimal("0.055")
    error = _refused(session_factory, samples=90, max_judge_cost_usd=cap)
    spent, calls = _stopped(error, "cost_cap"), len(backend.bodies)
    assert 0 < calls < 90 and spent == calls * CALL_COST
    assert (error.extra["judged_samples"], error.extra["remaining_samples"]) == (calls, 90 - calls)
    assert all(index * CALL_COST + backend.worst(index) <= cap for index in range(calls))
    assert len(_rows(session_factory)) == calls and _finished(session_factory) == 0
    again = _refused(session_factory, samples=90, max_judge_cost_usd=cap, resume_run_id=error.extra["benchmark_run_id"])
    assert _stopped(again, "cost_cap") == spent and len(backend.bodies) == calls  # the earlier session is counted


def test_a_cap_below_the_first_call_sends_nothing(session_factory, backend, priced):
    error = _refused(session_factory, max_judge_cost_usd=Decimal("0.0001"))
    assert _stopped(error, "cost_cap") == 0 and backend.bodies == [] and _rows(session_factory) == []


@pytest.mark.parametrize("retries", [0, 2])
def test_timeouts_count_at_their_worst_case(session_factory, backend, priced, monkeypatch, retries):
    _env(monkeypatch, {"cloud": {**CLOUD, "max_retries": retries}})
    monkeypatch.setattr(judge_budget, "MAX_FAILED_CALLS", 1000)  # only the cost cap is tested here
    backend.default = httpx.ReadTimeout("slow")
    cap = Decimal("1")
    error = _refused(session_factory, samples=90, max_judge_cost_usd=cap)
    spent, calls = _stopped(error, "cost_cap"), len(backend.bodies)
    assert 0 < calls < 90 and sum(backend.worst(index) for index in range(calls)) <= spent <= cap
    assert error.extra["judged_samples"] == 0  # a timed-out sample is judged again by a resume
    run_id = error.extra["benchmark_run_id"]
    # A resume starts again at the first sample, which may be smaller and still fit; the sum never passes the cap.
    again = _stopped(_refused(session_factory, samples=90, max_judge_cost_usd=cap, resume_run_id=run_id), "cost_cap")
    assert spent <= again <= cap and sum(backend.worst(index) for index in range(len(backend.bodies))) <= again


def test_the_reservation_covers_every_attempt_the_client_may_make(session_factory, backend, priced, monkeypatch):
    first = _run(session_factory, samples=1)
    assert first.metrics["triage"]["judged_samples"] == 1
    one = backend.worst(0) + Decimal("0.02")  # the fixed allowance is small
    backend.bodies.clear()
    assert _run(session_factory, samples=1, max_judge_cost_usd=one).metrics["triage"]["judged_samples"] == 1
    for profile in ({**CLOUD, "max_retries": 1}, {**CLOUD, "structured_output": "auto"}):
        _env(monkeypatch, {"cloud": profile})
        backend.bodies.clear()
        _stopped(_refused(session_factory, samples=1, max_judge_cost_usd=one), "cost_cap")
        assert backend.bodies == []


def test_an_answer_without_token_counts_is_not_free(session_factory, backend, priced):
    answer = json.dumps({"suspicion": 0.5, "categories": [], "rationale": "", "evidence_refs": []})
    backend.default = httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})
    error = _refused(session_factory, samples=90, max_judge_cost_usd=Decimal("1"))
    assert _stopped(error, "cost_cap") >= sum(backend.worst(index) for index in range(len(backend.bodies)))


def test_a_higher_cap_continues_the_stopped_run(session_factory, backend, priced):
    whole = _run(session_factory, samples=40)
    backend.bodies.clear()
    error = _refused(session_factory, samples=40, max_judge_cost_usd=Decimal("0.055"))
    stopped_after = len(backend.bodies)
    assert 0 < stopped_after < 40
    resumed = _run(session_factory, samples=40, max_judge_cost_usd=Decimal("5"), resume_run_id=error.extra["benchmark_run_id"])
    assert len(backend.bodies) == 40 and _comparable(resumed) == _comparable(whole)


def test_the_default_cap_is_the_setting(session_factory, backend, priced, monkeypatch):
    _env(monkeypatch, evaluation_judge_benchmark_max_cost_usd="0.0001")
    _stopped(_refused(session_factory), "cost_cap")
    assert backend.bodies == []


def test_profiles_share_one_cap(session_factory, backend, priced, monkeypatch):
    _env(monkeypatch, {"cloud": CLOUD, "second": CLOUD})
    alone = _run(session_factory, samples=30)
    assert alone.metrics["triage"]["judge_status_counts"] == {"ok": 30}
    cap = 30 * CALL_COST + max(backend.worst(index) for index in range(30)) + Decimal("0.01")
    backend.bodies.clear()
    error = _refused(session_factory, samples=30, judge_profiles=["cloud", "second"], max_judge_cost_usd=cap)
    spent = _stopped(error, "cost_cap")
    assert 30 <= len(backend.bodies) < 60 and spent == len(backend.bodies) * CALL_COST <= cap


def test_the_daily_token_cap_sees_the_running_benchmark_and_stops_it(session_factory, backend, priced, monkeypatch):
    _env(monkeypatch, evaluation_judge_daily_token_cap_per_tenant=100)
    error = _refused(session_factory, samples=10)
    _stopped(error, "daily_token_cap")
    assert len(backend.bodies) == 3  # 48 tokens a call
    assert {row.status for row in _rows(session_factory)} == {"ok"} and len(_rows(session_factory)) == 3
    assert (error.extra["judged_samples"], error.extra["remaining_samples"], _finished(session_factory)) == (3, 7, 0)


@pytest.mark.parametrize("value", ["1e-999999999", "1e999999999", "1000001"])
def test_an_absurd_cap_is_refused_before_it_is_printed(session_factory, backend, priced, value):
    error = _refused(session_factory, max_judge_cost_usd=Decimal(value))
    assert (error.code, error.status_code, len(error.detail) < 200, backend.bodies) == ("benchmark_judge_cost_cap_invalid", 422, True, [])


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity"])
def test_a_cap_must_be_a_positive_amount(session_factory, backend, priced, client, value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, evaluation_judge_benchmark_max_cost_usd=value)
    assert _refused(session_factory, max_judge_cost_usd=Decimal(value)).status_code == 422
    assert client.post("/v1/benchmark/runs", json={"judge_profiles": ["cloud"], "max_judge_cost_usd": value}).status_code == 422
    assert backend.bodies == []


def test_the_default_setting():
    assert Settings(_env_file=None).evaluation_judge_benchmark_max_cost_usd == Decimal("10")


# --- A10: prices --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("known", [(), ("input",), ("output",)])
def test_an_external_judge_without_both_prices_is_refused(session_factory, backend, known):
    _add(session_factory, *(row for row in _price_rows() if row.token_type in known))
    error = _refused(session_factory, judge_profiles=["local", "cloud"])
    assert (error.code, error.status_code, backend.bodies) == ("benchmark_judge_price_missing", 422, [])


def test_a_price_of_another_tenant_or_in_an_unknown_currency_is_no_price(session_factory, backend):
    _add(session_factory, *_price_rows(scope_type="tenant_override", scope_id="someone-else"))
    assert _refused(session_factory).code == "benchmark_judge_price_missing"
    _add(session_factory, *(PricingCatalog(**{
        "pricing_id": f"price_x_{row.token_type}", "provider": "custom", "billing_platform": "direct_api", "resource_type": "model", "model_name": "cloud-judge",
        "token_type": row.token_type, "price_unit": "per_1m_tokens", "unit_price": 1, "currency": "XXX", "is_active": True, "effective_from": PRICED_SINCE,
    }) for row in _price_rows()))
    assert _refused(session_factory).code == "benchmark_judge_price_missing" and backend.bodies == []


def test_local_and_deterministic_judges_need_no_price_and_have_no_cap(session_factory, backend):
    run = _run(session_factory, judge_profiles=["deterministic", "local"], max_judge_cost_usd=Decimal("0.00000001"))
    assert len(backend.bodies) == 4 and {row.profile for row in _rows(session_factory)} == {"local"}
    assert {name: block["cost_usd"] for name, block in run.metrics["triage_by_profile"].items()} == {"deterministic": "0", "local": "0"}


def test_the_cost_agrees_with_the_ledger(session_factory, backend):
    """Discount, multiplier and currency are applied the way the ledger applies them."""
    _add(session_factory, *_price_rows(currency="TWD", discount_rate=Decimal("0.1"), multiplier=Decimal("1.5")))
    run = _run(session_factory)
    ledger = _db(session_factory, lambda s: s.scalar(select(func.sum(CostEvent.base_currency_cost))))
    cost = Decimal(run.metrics["triage"]["cost_usd"])
    assert cost == 4 * CALL_COST * Decimal("0.9") * Decimal("1.5") * Decimal("0.031")
    assert abs(cost - Decimal(str(ledger))) < Decimal("0.0000002")  # the ledger rounds each event to 8 places


def test_tiered_prices_use_the_tier_of_the_call_and_reserve_the_dearest(session_factory):
    from app.services import judge_budget as jb

    low, output = _price_rows()
    low.input_threshold_tokens_max = 1000
    high = _price_rows()[0]
    high.pricing_id, high.input_threshold_tokens_min, high.unit_price = "price_high", 1001, Decimal("1")
    _add(session_factory, low, output, high)
    prices = _db(session_factory, lambda s: jb.load_prices(s, tenant_id="default", provider="custom", model="cloud-judge"))
    assert prices.cost(1000, 0) == Decimal("0.01") and prices.cost(2000, 0) == Decimal("0.002")
    assert prices.worst_case(jb.CallBound(input_tokens=2000, output_tokens=100, attempts=2)) == 2 * (Decimal("0.01") + Decimal("0.002"))


def test_the_schema_allowance_covers_the_output_schema():
    from app.services import judge_budget as jb
    from app.services.evaluation.judges.adapters import ADAPTERS

    messages = [{"role": "system", "content": ""}, {"role": "user", "content": ""}]
    for adapter in ADAPTERS.values():
        _, _, body = adapter(base_url="https://x.example", model="m").build_request(messages, "json_schema")
        assert len(json.dumps(body).encode()) < jb.REQUEST_OVERHEAD_TOKENS


# --- A11: one session per run -------------------------------------------------------------------------------------------


class FakeLockConnection:
    def __init__(self, granted: bool):
        self.granted, self.log = granted, []

    async def execution_options(self, **values):
        self.log.append(values["isolation_level"])
        return self

    async def scalar(self, statement, values):
        name = re.search(r"pg_\w+", str(statement)).group()
        self.log.append(name)
        return self.granted if name == "pg_try_advisory_lock" else True

    async def close(self):
        self.log.append("close")


def _lock_session(connection) -> SimpleNamespace:
    async def connect():
        return connection

    return SimpleNamespace(bind=SimpleNamespace(dialect=SimpleNamespace(name="postgresql"), connect=connect))


@pytest.mark.parametrize("failure", [None, RuntimeError, asyncio.CancelledError])
def test_the_lock_is_always_released(failure):
    from app.services import judge_budget as jb

    connection = FakeLockConnection(granted=True)

    async def go():
        async with jb.judge_run_lock(_lock_session(connection), "bmr_1"):
            if failure:
                raise failure()

    if failure:
        with pytest.raises(failure):
            asyncio.run(go())
    else:
        asyncio.run(go())
    assert connection.log == ["AUTOCOMMIT", "pg_try_advisory_lock", "pg_advisory_unlock", "close"]


def test_a_taken_lock_refuses_and_leaves_the_other_holder_alone():
    from app.services import judge_budget as jb

    connection = FakeLockConnection(granted=False)

    async def go():
        async with jb.judge_run_lock(_lock_session(connection), "bmr_1"):
            raise AssertionError("entered without the lock")

    with pytest.raises(bench.BenchmarkError) as caught:
        asyncio.run(go())
    assert (caught.value.code, caught.value.status_code) == ("benchmark_run_in_progress", 409)
    assert connection.log == ["AUTOCOMMIT", "pg_try_advisory_lock", "close"]


def test_the_run_is_judged_and_stored_while_the_lock_is_held(session_factory, backend, priced, monkeypatch):
    from app.services import judge_budget as jb

    events: list = []

    @asynccontextmanager
    async def lock(session, run_id):
        events.append(("locked", run_id, len(backend.bodies)))
        yield
        events.append(("released", await session.scalar(select(func.count()).select_from(BenchmarkRun)), len(backend.bodies)))

    monkeypatch.setattr(jb, "judge_run_lock", lock)
    run = _run(session_factory)
    assert events == [("locked", run.benchmark_run_id, 0), ("released", 1, 4)]
    _run(session_factory, judge_profiles=["deterministic"])
    assert len(events) == 2


@pytest.mark.postgres
def test_two_sessions_on_one_run_only_one_judges(backend, monkeypatch):
    """Five calls: one answered, one interrupted; the resumed session commits the third and is paused in the fourth."""

    async def scenario(dsn):
        engine = create_async_engine(dsn)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        paused, go_on = asyncio.Event(), asyncio.Event()

        async def run(**values):
            async with factory() as session:
                return await bench.run_benchmark(
                    session, tenant_id="default", settings=get_settings(), judge_profiles=["cloud"], max_judge_samples=4, **values
                )

        async def scalar(statement):
            async with factory() as session:
                return await session.scalar(statement)

        async def slow(request):
            answer = await backend(request)
            if len(backend.bodies) == 4:
                paused.set()
                await go_on.wait()
            return answer

        stored = select(func.count()).select_from(JudgeAssessment).where(JudgeAssessment.status == "ok")
        first = None
        try:
            async with factory() as session:
                session.add_all(_price_rows())
                await session.commit()
            backend.script[1] = Crash()
            with pytest.raises(Crash):
                await run()
            run_id = await scalar(select(JudgeAssessment.benchmark_run_id).limit(1))
            monkeypatch.setattr(judges_pkg, "_TEST_TRANSPORT", httpx.MockTransport(slow))
            first = asyncio.create_task(run(resume_run_id=run_id))
            await asyncio.wait_for(paused.wait(), 60)
            seen = {"stored_while_held": await scalar(stored)}  # the third call was committed, so the lock outlived a commit
            with pytest.raises(bench.BenchmarkError) as refused:
                await run(resume_run_id=run_id)
            seen |= {"refused": refused.value.code, "calls_while_held": len(backend.bodies), "first_still_running": not first.done()}
            go_on.set()
            finished = await asyncio.wait_for(first, 60)
            seen |= {"finished": finished.benchmark_run_id == run_id, "calls": len(backend.bodies), "stored": await scalar(stored)}
            seen["locks"] = await scalar(text(
                "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
            ))
            with pytest.raises(bench.BenchmarkError) as after:
                await run(resume_run_id=run_id)
            return {**seen, "after": after.value.code}
        finally:
            go_on.set()
            if first is not None and not first.done():
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            await engine.dispose()

    with pg.scratch_database("rh_v169_judge") as dsn:
        pg.alembic(dsn, "upgrade", "head")
        result = pg.run_async(lambda: scenario(dsn))
    assert result == {
        "stored_while_held": 2, "refused": "benchmark_run_in_progress", "calls_while_held": 4, "first_still_running": True,
        "finished": True, "calls": 5, "stored": 4, "locks": 0, "after": "benchmark_run_finished",
    }


# --- Review round 1 -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [httpx.ReadError("lost"), httpx.RemoteProtocolError("lost")])
@pytest.mark.parametrize("second", ["answer", "http_500", "refused"])
def test_an_attempt_lost_before_a_retry_is_charged_whatever_follows(session_factory, backend, priced, monkeypatch, error, second):
    _env(monkeypatch, {"cloud": {**CLOUD, "max_retries": 1}})
    monkeypatch.setattr("app.services.evaluation.judges.openai_compatible.RETRY_BASE_SECONDS", 0)
    monkeypatch.setattr(judge_budget, "MAX_FAILED_CALLS", 1000)  # only the cost cap is tested here
    follow = {"answer": None, "http_500": httpx.Response(500), "refused": httpx.ConnectError("refused")}[second]
    backend.script = {number: error if number % 2 == 0 else follow for number in range(400)}
    cap = Decimal("0.3")
    error_ = _refused(session_factory, samples=60, max_judge_cost_usd=cap)
    spent, lost = _stopped(error_, "cost_cap"), range(0, len(backend.bodies), 2)
    assert 1 < len(lost) < 60 and sum(backend.worst(index) for index in lost) <= spent <= cap


@pytest.mark.parametrize("first", [httpx.Response(429), httpx.Response(503), httpx.ConnectError("refused"), httpx.ConnectTimeout("refused")])
def test_a_refused_attempt_is_free(session_factory, backend, priced, monkeypatch, first):
    _env(monkeypatch, {"cloud": {**CLOUD, "max_retries": 1}})
    monkeypatch.setattr("app.services.evaluation.judges.openai_compatible.RETRY_BASE_SECONDS", 0)
    backend.script = {0: first}
    run = _run(session_factory, samples=2)
    answered = run.metrics["triage"]["judge_status_counts"]["ok"]
    assert Decimal(run.metrics["triage"]["cost_usd"]) == answered * CALL_COST


@pytest.mark.parametrize("fail_at", [0, 1])
def test_a_resume_completes_the_ledger_without_counting_twice(session_factory, backend, priced, monkeypatch, fail_at):
    from app.services.finops import ledger

    record, calls = ledger.record_usage_event, []

    async def failing(session, payload):
        calls.append(payload)
        if len(calls) == 2 + fail_at + 1:  # the second assessment: before its first event, or between its two
            raise RuntimeError("ledger down")
        return await record(session, payload)

    monkeypatch.setattr(ledger, "record_usage_event", failing)
    with pytest.raises(RuntimeError):
        _run(session_factory)
    monkeypatch.setattr(ledger, "record_usage_event", record)
    rows = _rows(session_factory)
    assert [row.status for row in rows] == ["ok", "ok"] and rows[1].usage_id == "" and len(_usage(session_factory)) == 2 + fail_at
    _run(session_factory, resume_run_id=rows[0].benchmark_run_id)
    assert len(backend.bodies) == 4  # the unledgered answer was not asked for again
    found = sorted((item.metadata_payload["assessment_id"], item.usage_unit, int(item.quantity)) for item in _usage(session_factory))
    rows = _rows(session_factory)
    wanted = [(row.assessment_id, unit, tokens) for row in rows for unit, tokens in (("input_tokens", PROMPT_TOKENS), ("output_tokens", COMPLETION_TOKENS))]
    assert found == sorted(wanted) and all(row.usage_id for row in rows)


def test_a_resume_stopped_by_the_cap_still_completes_the_ledger(session_factory, backend, priced, monkeypatch):
    run_id = _crash_after(session_factory, backend, 1)

    async def unledger(session):
        await session.execute(update(JudgeAssessment).values(usage_id=""))
        await session.execute(delete(UsageEvent))
        await session.commit()

    _db(session_factory, unledger)
    _stopped(_refused(session_factory, resume_run_id=run_id, max_judge_cost_usd=Decimal("0.0001")), "cost_cap")
    assert len(_usage(session_factory)) == 2


def test_repeated_interruptions_cannot_pass_the_cap(session_factory, backend, priced):
    """Cancelled during the call; each time a new session goes on."""
    cap, run_id = Decimal("0.3"), None
    backend.default = asyncio.CancelledError()
    for _ in range(50):
        try:
            _run(session_factory, samples=60, max_judge_cost_usd=cap, resume_run_id=run_id)
        except asyncio.CancelledError:
            run_id = _rows(session_factory)[-1].benchmark_run_id
        except bench.BenchmarkError as error:
            spent = _stopped(error, "cost_cap")
            break
    rows = _rows(session_factory)
    assert 0 < len(backend.bodies) == len(rows) < 50  # no reservation is left by the stop itself
    assert sum(backend.worst(index) for index in range(len(backend.bodies))) <= spent <= cap
    assert {(row.status, row.fallback["interrupted"]) for row in rows} == {("error", True)}
    backend.default = None
    finished = _run(session_factory, samples=60, resume_run_id=run_id)
    assert finished.metrics["triage"]["judge_status_counts"] == {"ok": 60}
    assert Decimal(finished.metrics["triage"]["cost_usd"]) == spent + 60 * CALL_COST


@pytest.mark.parametrize("content", ["valid", "no json"])
@pytest.mark.parametrize(("reported", "known", "missing"), [
    ({"prompt_tokens": 40}, 40 * INPUT_PRICE, MAX_OUTPUT * OUTPUT_PRICE), ({"completion_tokens": 8}, 8 * OUTPUT_PRICE, None),
])
def test_a_side_without_usage_is_charged_at_its_bound(session_factory, backend, priced, content, reported, known, missing):
    text_ = json.dumps({"suspicion": 0.5, "categories": [], "rationale": "", "evidence_refs": []}) if content == "valid" else content
    backend.default = httpx.Response(200, json={"choices": [{"message": {"content": text_}}], "usage": reported})
    cost = Decimal(_run(session_factory, samples=1).metrics["triage"]["cost_usd"])
    if missing is not None:
        assert cost == (known + missing) / 1_000_000
    else:
        input_bound = backend.worst(0) - MAX_OUTPUT * OUTPUT_PRICE / 1_000_000
        assert known / 1_000_000 + input_bound <= cost < known / 1_000_000 + input_bound + Decimal("0.011")


@pytest.mark.parametrize(
    "change",
    [{"base_url": "https://other.example.com/v1"}, {"model": "cloud-judge-2", "pricing_model": "cloud-judge"}, {"reasoning_effort": "low"},
     {"structured_output": "none"}, {"max_output_tokens": 101}, {"strip_reasoning": False}],
    ids=lambda change: next(iter(change)),
)
def test_a_changed_judge_configuration_cannot_resume(session_factory, backend, priced, monkeypatch, change):
    run_id = _crash_after(session_factory, backend, 2)
    assert "llm.example.com" not in json.dumps([row.fallback for row in _rows(session_factory)])
    _env(monkeypatch, {"cloud": {**CLOUD, **change}})
    calls = len(backend.bodies)
    assert _refused(session_factory, resume_run_id=run_id).code == "benchmark_resume_mismatch" and len(backend.bodies) == calls


def test_a_new_key_timeout_or_retry_count_can_resume(session_factory, backend, priced, monkeypatch):
    run_id = _crash_after(session_factory, backend, 2)
    monkeypatch.setenv("V169_ROTATED_API_KEY", "placeholder")
    _env(monkeypatch, {"cloud": {**CLOUD, "timeout_seconds": 60, "max_retries": 2, "api_key_env": "V169_ROTATED_API_KEY"}})
    assert _run(session_factory, resume_run_id=run_id).benchmark_run_id == run_id


@pytest.mark.parametrize("value", ["", "  "])
def test_a_blank_resume_id_never_starts_a_new_run(session_factory, backend, priced, client, value):
    error = _refused(session_factory, resume_run_id=value)
    assert (error.code, error.status_code) == ("benchmark_resume_id_invalid", 422)
    assert client.post("/v1/benchmark/runs", json={"judge_profiles": ["cloud"], "resume_run_id": value}).status_code == 422
    assert backend.bodies == [] and _finished(session_factory) == 0


def test_the_list_counts_samples_like_the_refusal(session_factory, backend, priced, monkeypatch):
    """Three answers with the contrastive pass on: one whole sample and half of the next."""
    from app.services.judge_budget import list_incomplete_judge_runs

    _env(monkeypatch, evaluation_judge_contrastive="true", evaluation_judge_daily_token_cap_per_tenant=100)
    error = _refused(session_factory)
    _stopped(error, "daily_token_cap")
    (entry,) = _db(session_factory, lambda s: list_incomplete_judge_runs(s, "default"))
    assert len(backend.bodies) == 3 and entry["judged_samples"] == error.extra["judged_samples"] == 1
    assert entry["spent_usd"] == error.extra["spent_usd"]


# --- A12 and the API ----------------------------------------------------------------------------------------------------


def _keys(monkeypatch) -> dict[str, dict[str, str]]:
    names = {(tenant, role): f"v169-{tenant}-{role}" for tenant in ("ours", "theirs") for role in ("operator", "reviewer", "admin")}
    _env(monkeypatch, auth_enabled="true", quota_enabled="false", api_keys=",".join(f"{key}:{tenant}:{role}" for (tenant, role), key in names.items()))
    return {f"{tenant}:{role}": {"X-API-Key": key} for (tenant, role), key in names.items()}


def test_another_tenant_can_neither_resume_nor_list_a_run(session_factory, backend, priced, client, monkeypatch):
    run_id = _crash_after(session_factory, backend, 2, tenant="ours")
    done = _run(session_factory, tenant="ours", samples=1)
    keys = _keys(monkeypatch)
    calls = len(backend.bodies)
    answers = [
        client.post("/v1/benchmark/runs", json={"judge_profiles": ["cloud"], "max_judge_samples": 4, "resume_run_id": name}, headers=keys["theirs:admin"])
        for name in (run_id, done.benchmark_run_id, "bmr_unknown")
    ]
    assert [answer.status_code for answer in answers] == [404] * 3 and answers[0].json()["error"]["code"] == "benchmark_run_not_found"
    assert answers[0].json() == answers[1].json() == answers[2].json() and len(backend.bodies) == calls
    path = "/v1/benchmark/judge-progress"
    assert client.get(path, headers=keys["ours:operator"]).status_code == 403
    assert client.get(path, headers=keys["theirs:reviewer"]).json() == {"runs": [], "signal_usage": "monitor_only"}
    assert client.get(path, params={"tenant_id": "ours"}, headers=keys["theirs:reviewer"]).status_code == 403
    (entry,) = client.get(path, headers=keys["ours:reviewer"]).json()["runs"]
    assert entry.pop("last_activity_at")
    assert Decimal(entry.pop("spent_usd")) >= 2 * CALL_COST + backend.worst(2)  # with the interrupted call
    assert entry == {"benchmark_run_id": run_id, "profile": "cloud", "judged_samples": 2}


def test_the_api_reports_a_stopped_run_and_resumes_it(session_factory, backend, priced, client):
    body = {"judge_profiles": ["cloud"], "max_judge_samples": 40, "max_judge_cost_usd": "0.055"}
    stopped = client.post("/v1/benchmark/runs", json=body)
    error = stopped.json()["error"]
    assert stopped.status_code == 409 and error["code"] == "benchmark_judge_budget_reached" and error["reason"] == "cost_cap"
    assert error["judged_samples"] == len(backend.bodies) and "E" not in error["spent_usd"]
    assert client.get("/v1/benchmark/runs").json()["runs"] == []
    (entry,) = client.get("/v1/benchmark/judge-progress").json()["runs"]
    assert (entry["benchmark_run_id"], entry["spent_usd"]) == (error["benchmark_run_id"], error["spent_usd"])
    resumed = client.post("/v1/benchmark/runs", json={**body, "max_judge_cost_usd": "5", "resume_run_id": error["benchmark_run_id"]})
    assert resumed.status_code == 201 and resumed.json()["benchmark_run_id"] == error["benchmark_run_id"] and len(backend.bodies) == 40
    assert Decimal(resumed.json()["metrics"]["triage_by_profile"]["cloud"]["cost_usd"]) == 40 * CALL_COST
    assert client.get("/v1/benchmark/judge-progress").json() == {"runs": [], "signal_usage": "monitor_only"}


# --- Review of the whole change: a judge that stops working --------------------------------------------------------------


@pytest.mark.parametrize("failure", [httpx.Response(401, json={"error": {"message": "key"}}), httpx.ConnectError("down"), httpx.ReadTimeout("slow")],
                         ids=["http_401", "connection", "timeout"])
def test_a_judge_that_stops_working_leaves_a_run_to_resume(session_factory, backend, priced, failure):
    whole = _run(session_factory, samples=12)
    backend.bodies.clear()
    backend.script = {number: failure for number in range(3, 200)}
    error = _refused(session_factory, samples=12)
    assert (error.code, error.status_code, error.extra["reason"]) == ("benchmark_judge_unavailable", 409, "judge_unavailable")
    assert len(backend.bodies) == 3 + judge_budget.MAX_FAILED_CALLS and _finished(session_factory) == 1
    assert (error.extra["judged_samples"], error.extra["remaining_samples"]) == (3, 9)
    backend.script = {}
    resumed = _run(session_factory, samples=12, resume_run_id=error.extra["benchmark_run_id"])
    assert len(backend.bodies) == 3 + judge_budget.MAX_FAILED_CALLS + 9
    (triage, rows), (expected, expected_rows) = _comparable(resumed), _comparable(whole)
    spent, without_outage = (Decimal(item.pop("cost_usd")) for item in (triage, expected))
    assert (triage, rows) == (expected, expected_rows)
    assert spent > without_outage if isinstance(failure, httpx.ReadTimeout) else spent == without_outage  # a timeout may be billed


def test_single_failures_and_invalid_answers_do_not_stop_a_run(session_factory, backend, priced):
    backend.script = {number: httpx.Response(400) for number in range(0, 20, 2)}
    assert _run(session_factory, samples=20).metrics["triage"]["judge_status_counts"] == {"error": 10, "ok": 10}
    backend.bodies.clear()
    backend.script, backend.default = {}, httpx.Response(200, json={"choices": [{"message": {"content": "no"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    assert _run(session_factory, samples=10).metrics["triage"]["judge_status_counts"] == {"invalid_output": 10}
