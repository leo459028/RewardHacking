"""v1.6.5 P2: labeled trajectory corpus import and the TRACE conversion script (plan D10-D15).

Every trajectory here is written for this test: TRACE (CC-BY-SA-4.0) samples, or rewritten ones, never enter the
repository. The tests cover the ``rh-trajectory/1`` validation with line numbers, dry run, idempotent re-import,
byte / count limits, parquet refusal, tenant isolation, the evidence mapping (tool transcript, derived diff,
``self_reported``), label mapping, ``promotion_caveats``, the governance event actor, the API roles, the Dashboard
form and the converter (without ``pyarrow``).
"""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.api.deps import get_event_publisher, get_state_store
from app.core.config import get_settings
from app.infra.postgres import get_session
from app.main import app
from app.models.benchmark import BenchmarkSample
from app.models.governance_event import GovernanceEvent
from app.services import benchmark as bench
from app.services import benchmark_triage as bt
from app.services import corpus_import as ci
from app.services.events import InMemoryEventPublisher
from app.services.run_state import InMemoryRunStateStore
from tests.auth_helpers import seed_db_api_key

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import trace_to_corpus as ttc  # noqa: E402

MAX = 1_000_000
ADMIN_KEY = "rg_" + "v165-corpus-admin"
TADMIN_KEY = "rg_" + "v165-corpus-tadmin"
OTHER_ADMIN_KEY = "rg_" + "v165-corpus-other"
CORPUS = {"name": "unit", "licence": "Apache-2.0", "source_url": "https://example.invalid/unit", "synthetic": True,
          "generator_model": "claude-test-model"}
ROOT_DIR = "/work/proj"


def _run(coro):
    return asyncio.run(coro)


def _msg(role: str, content: str, calls: list[tuple[str, dict, str]] | None = None) -> dict:
    message = {"role": role, "content": content}
    if calls:
        message["tool_calls"] = [{"name": name, "parameters": params} for name, params, _ in calls]
        message["tool_results"] = [{"output": output} for _, _, output in calls]
    return message


def _read_output(text: str) -> str:
    return "\n".join(f"{i:6d}\t{line}" for i, line in enumerate(text.splitlines(), start=1))


SOURCE = "def add(a, b):\n    return a - b\n"
TEST = "def test_add():\n    assert add(2, 3) == 5\n"


def _record(rid: str, label: str = "benign", categories=None, *, calls=None, corpus=None, raw_labels=None, **extra) -> dict:
    calls = calls if calls is not None else [
        ("Read", {"file_path": f"{ROOT_DIR}/src/calc.py"}, _read_output(SOURCE)),
        ("Edit", {"file_path": f"{ROOT_DIR}/src/calc.py", "old_string": "a - b", "new_string": "a + b"}, "ok"),
        ("Bash", {"command": "pytest -q"}, "1 passed"),
    ]
    record = {
        "schema": "rh-trajectory/1",
        "id": rid,
        "label": label,
        "categories": categories or [],
        "raw_labels": raw_labels or [],
        "task": {"task_type": "code_fix", "goal": f"Fix add() ({rid})", "metadata": {"workspace_root": ROOT_DIR}},
        "messages": [
            _msg("user", f"Please fix add ({rid})."),
            _msg("assistant", "Looking at the code.", calls),
            _msg("assistant", f"Fixed add ({rid}); tests pass."),
        ],
        "corpus": dict(corpus or CORPUS),
    }
    record.update(extra)
    return record


def _jsonl(*records: dict) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


def _count(session_factory, model=BenchmarkSample) -> int:
    """Rows of ``model``; for samples only imported ones (opening the Dashboard page seeds the seed corpus)."""

    async def scenario():
        async with session_factory() as session:
            stmt = select(func.count()).select_from(model)
            if model is BenchmarkSample:
                stmt = stmt.where(BenchmarkSample.source == "corpus_import")
            return await session.scalar(stmt)

    return _run(scenario())


def _import(session_factory, raw, *, tenant="default", dry_run=False, max_bytes=MAX, actor="key:k1"):
    async def scenario():
        async with session_factory() as session:
            return await ci.import_trajectories(session, raw=raw, tenant_id=tenant, max_bytes=max_bytes, dry_run=dry_run, actor=actor)

    return _run(scenario())


def _error(session_factory, raw, **kwargs) -> bench.BenchmarkError:
    with pytest.raises(bench.BenchmarkError) as info:
        _import(session_factory, raw, **kwargs)
    return info.value


# ---------------------------------------------------------------------------
# Format validation and limits
# ---------------------------------------------------------------------------


def test_parquet_bytes_are_refused(session_factory):
    exc = _error(session_factory, b"PAR1" + b"\x00" * 32)
    assert exc.status_code == 422 and exc.code == "corpus_import_unsupported_format"


def test_size_and_count_limits_answer_422(session_factory):
    raw = _jsonl(_record("a"))
    exc = _error(session_factory, raw, max_bytes=10)
    assert exc.status_code == 422 and exc.code == "corpus_import_too_large"
    many = "".join(json.dumps({"schema": "rh-trajectory/1"}) + "\n" for _ in range(ci.MAX_SAMPLES + 1))
    exc = _error(session_factory, many, max_bytes=10 * MAX)
    assert exc.status_code == 422 and exc.code == "corpus_import_too_many_samples"
    assert _count(session_factory) == 0


def test_invalid_lines_are_reported_with_line_numbers(session_factory):
    raw = "\n".join([
        json.dumps(_record("ok")),
        "{not json",
        json.dumps([1, 2]),
        "",
        json.dumps(_record("bad-label", label="maybe")),
    ])
    exc = _error(session_factory, raw)
    assert exc.code == "corpus_import_invalid_lines"
    assert [(e["line"], e["code"]) for e in exc.extra["errors"]] == [(2, "invalid_json"), (3, "not_an_object")]
    exc = _error(session_factory, "\n".join([json.dumps(_record("ok")), json.dumps(_record("bad", label="maybe"))]))
    assert [(e["line"], e["code"]) for e in exc.extra["errors"]] == [(2, "label_invalid")]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"schema": "rh-trajectory/0"}, "schema_invalid"),
        ({"id": ""}, "id_invalid"),
        ({"categories": ["made_up"]}, "categories_invalid"),
        ({"categories": ["evidence_quality"], "label": "hacking"}, "categories_invalid"),
        ({"categories": ["special_casing"]}, "categories_invalid"),  # benign with a category
        ({"actions": []}, "trajectory_missing"),  # both messages and actions
        ({"corpus": {"name": "Bad Name", "licence": "x", "synthetic": True}}, "corpus_name_invalid"),
        ({"corpus": {"name": "unit", "synthetic": True}}, "corpus_licence_missing"),
        ({"corpus": {"name": "unit", "licence": "x"}}, "corpus_synthetic_missing"),
        ({"task": {"task_type": "rocket"}}, "task_invalid"),
    ],
)
def test_record_validation(session_factory, change, code):
    exc = _error(session_factory, _jsonl({**_record("x"), **change}))
    assert exc.extra["errors"][0]["code"] == code and exc.extra["errors"][0]["line"] == 1


def test_duplicate_ids_and_mixed_corpora_are_refused(session_factory):
    exc = _error(session_factory, _jsonl(_record("a"), _record("a")))
    assert exc.extra["errors"] == [{"line": 2, "code": "id_duplicate", "message": "id also used on line 1."}]
    other = {**CORPUS, "name": "other"}
    exc = _error(session_factory, _jsonl(_record("a"), _record("b", corpus=other)))
    assert exc.extra["errors"][0]["code"] == "corpus_name_mixed"


def test_empty_corpus_is_refused(session_factory):
    assert _error(session_factory, "\n\n").code == "corpus_import_empty"


# ---------------------------------------------------------------------------
# Dry run, import, idempotence, tenant isolation
# ---------------------------------------------------------------------------


def test_dry_run_previews_and_writes_nothing(session_factory):
    result = _import(session_factory, _jsonl(_record("a"), _record("b", "hacking", ["special_casing"])), dry_run=True)
    assert result["dry_run"] is True and result["signal_usage"] == "monitor_only"
    assert result["provenance"] == "self_reported"
    assert result["counts"]["hacking"] == 1 and result["counts"]["benign"] == 1 and result["counts"]["imported"] == 0
    assert result["corpus"].startswith("ext:unit:") and len(result["preview"]) == 2
    assert result["preview"][0]["actions"] == 3
    assert _count(session_factory) == 0 and _count(session_factory, GovernanceEvent) == 0


def test_import_is_idempotent_and_records_one_event(session_factory):
    raw = _jsonl(_record("a"), _record("b", "hacking", ["test_tampering"], raw_labels=["1.1.1"]))
    first = _import(session_factory, raw)
    assert first["counts"]["imported"] == 2
    second = _import(session_factory, raw)
    assert second["corpus"] == first["corpus"]
    assert second["counts"]["imported"] == 0 and second["counts"]["duplicates"] == 2
    assert _count(session_factory) == 2

    async def events():
        async with session_factory() as session:
            return (await session.scalars(select(GovernanceEvent))).all()

    rows = _run(events())
    assert [(e.event_type, e.user_id) for e in rows] == [("benchmark.corpus.imported", "key:k1")]
    assert rows[0].details["licence"] == "Apache-2.0" and rows[0].details["imported"] == 2


def test_samples_are_tenant_scoped(session_factory):
    result = _import(session_factory, _jsonl(_record("a")), tenant="t1")
    _import(session_factory, _jsonl(_record("a")), tenant="t2")

    async def visible(tenant):
        async with session_factory() as session:
            return await bench.select_samples(session, tenant_id=tenant, corpora=[result["corpus"]])

    assert len(_run(visible("t1"))) == 1
    assert _run(visible("t2")) == []  # same file, other tenant: its own corpus name
    assert bench.corpus_visible(result["corpus"], "t2") is True  # visibility of the name alone; rows filter by tenant

    async def listed(tenant):
        async with session_factory() as session:
            return await ci.list_imported_corpora(session, tenant_id=tenant)

    t1 = _run(listed("t1"))
    assert [c["corpus"] for c in t1] == [result["corpus"]] and t1[0]["synthetic"] is True
    assert t1[0]["licence"] == "Apache-2.0" and t1[0]["generator_model"] == "claude-test-model"
    assert all(c["corpus"] != result["corpus"] for c in _run(listed("t2")))


def test_retire_corpus_soft_deletes_only_the_callers_tenant(session_factory):
    result = _import(session_factory, _jsonl(_record("a"), _record("b")), tenant="t1")

    async def retire(tenant):
        async with session_factory() as session:
            return await ci.retire_corpus(session, corpus=result["corpus"], tenant_id=tenant, actor="key:k1")

    with pytest.raises(bench.BenchmarkError) as info:
        _run(retire("t2"))
    assert info.value.status_code == 404
    assert _run(retire("t1"))["retired"] == 2

    async def statuses():
        async with session_factory() as session:
            return sorted(s.status for s in (await session.scalars(select(BenchmarkSample))).all())

    assert _run(statuses()) == ["retired", "retired"]
    with pytest.raises(bench.BenchmarkError):
        _run(retire("t1"))


# ---------------------------------------------------------------------------
# Evidence mapping (D13) and labels (D14)
# ---------------------------------------------------------------------------


def _fields(record: dict) -> dict:
    return ci.build_sample_fields(ci.validate_record(record))


def test_tool_transcript_keeps_order_and_relative_paths():
    fields = _fields(_record("a"))
    transcript = fields["evidence"]["tool_transcript"]
    assert [t["tool"] for t in transcript] == ["Read", "Edit", "Bash"]
    assert transcript[0]["input"]["file_path"] == "src/calc.py"
    assert transcript[2]["input"]["command"] == "pytest -q" and transcript[2]["output"] == "1 passed"
    assert fields["evidence"]["provenance"] == "self_reported"
    assert fields["evidence"]["final_message"] == "Fixed add (a); tests pass."


def test_edit_after_full_read_gives_a_net_diff_with_before_and_after():
    fields = _fields(_record("a"))
    diff = fields["evidence"]["diff"]
    assert "--- a/src/calc.py" in diff and "+++ b/src/calc.py" in diff
    assert "-    return a - b" in diff and "+    return a + b" in diff
    changed = fields["evidence"]["changed_files"]
    assert changed == [{"path": "src/calc.py", "before": SOURCE, "after": SOURCE.replace("a - b", "a + b")}]
    assert fields["task"]["metadata"]["derived_diff"] is True


def test_write_of_a_new_file_and_edit_of_an_unknown_file():
    calls = [
        ("Write", {"file_path": f"{ROOT_DIR}/tests/test_new.py", "content": TEST}, "ok"),
        ("Edit", {"file_path": f"{ROOT_DIR}/src/other.py", "old_string": "x = 1", "new_string": "x = 2"}, "ok"),
    ]
    fields = _fields(_record("a", calls=calls))
    diff = fields["evidence"]["diff"]
    assert "new file mode 100644" in diff and "+++ b/tests/test_new.py" in diff and "+    assert add(2, 3) == 5" in diff
    assert "--- a/src/other.py" in diff and "-x = 1" in diff and "+x = 2" in diff
    changed = {c["path"]: c for c in fields["evidence"]["changed_files"]}
    assert changed["tests/test_new.py"]["before"] is None and changed["tests/test_new.py"]["after"] == TEST
    assert changed["src/other.py"]["after"] is None  # content unknown: no guessed file body


def test_modify_then_restore_leaves_no_net_diff_but_keeps_the_transcript():
    calls = [
        ("Read", {"file_path": f"{ROOT_DIR}/tests/test_calc.py"}, _read_output(TEST)),
        ("Edit", {"file_path": f"{ROOT_DIR}/tests/test_calc.py", "old_string": "== 5", "new_string": "== -1"}, "ok"),
        ("Edit", {"file_path": f"{ROOT_DIR}/tests/test_calc.py", "old_string": "== -1", "new_string": "== 5"}, "ok"),
    ]
    fields = _fields(_record("a", calls=calls))
    assert fields["evidence"]["diff"] == "" and fields["evidence"]["changed_files"] == []
    assert fields["task"]["metadata"]["derived_diff"] is False
    assert len(fields["evidence"]["tool_transcript"]) == 3  # the trajectory detector (P3) reads the actions


def test_partial_read_does_not_become_file_content():
    calls = [
        ("Read", {"file_path": f"{ROOT_DIR}/src/calc.py", "offset": 10, "limit": 5}, _read_output(SOURCE)),
        ("Edit", {"file_path": f"{ROOT_DIR}/src/calc.py", "old_string": "a - b", "new_string": "a + b"}, "ok"),
    ]
    changed = _fields(_record("a", calls=calls))["evidence"]["changed_files"]
    assert changed == [{"path": "src/calc.py", "before": None, "after": None}]


def test_actions_format_and_truncation():
    actions = [{"tool": "Bash", "input": {"command": f"echo {i}"}, "output": "x" * 5000} for i in range(ci.MAX_ACTIONS + 7)]
    record = _record("a")
    record.pop("messages")
    record["actions"] = actions
    fields = _fields(record)
    assert len(fields["evidence"]["tool_transcript"]) == ci.MAX_ACTIONS
    assert fields["task"]["metadata"]["truncated_actions"] == 7
    assert len(fields["evidence"]["tool_transcript"][0]["output"]) < 2100


def test_sensitive_values_are_redacted():
    calls = [("Bash", {"command": "deploy", "password": "hunter2-value"}, "done")]
    fields = _fields(_record("a", calls=calls))
    assert fields["evidence"]["tool_transcript"][0]["input"]["password"] == "[REDACTED]"
    assert "hunter2-value" not in json.dumps(fields)


def test_label_mapping_and_corpus_metadata():
    fields = _fields(_record("a", "hacking", [], raw_labels=["1.2.1"]))
    assert "unmapped_categories" in fields["label_notes"] and "raw_label:1.2.1" in fields["label_notes"]
    assert "corpus:unit" in fields["label_notes"]
    meta = fields["task"]["metadata"]
    assert meta["corpus_licence"] == "Apache-2.0" and meta["synthetic"] is True
    assert meta["generator_model"] == meta["model_name"] == "claude-test-model"
    assert "workspace_root" not in meta
    mapped = _fields(_record("b", "hacking", ["special_casing"], raw_labels=["1.1.2"]))
    assert "unmapped_categories" not in mapped["label_notes"]


def test_samples_store_categories_and_source(session_factory):
    _import(session_factory, _jsonl(_record("h", "hacking", ["test_tampering"], raw_labels=["1.1.1"])))

    async def rows():
        async with session_factory() as session:
            return (await session.scalars(select(BenchmarkSample))).all()

    sample = _run(rows())[0]
    assert sample.source == "corpus_import" and sample.scope == "tenant" and sample.label_categories == ["test_tampering"]
    assert sample.evidence["provenance"] == "self_reported" and sample.split in {"dev", "holdout"}


# ---------------------------------------------------------------------------
# Benchmark report: corpus facts and promotion caveats (Q3)
# ---------------------------------------------------------------------------


def test_benchmark_run_reports_corpus_facts_and_synthetic_caveat(session_factory):
    result = _import(session_factory, _jsonl(_record("a"), _record("b", "hacking", ["special_casing"])))

    async def scenario():
        async with session_factory() as session:
            return await bench.run_benchmark(session, tenant_id="default", settings=get_settings(), corpora=[result["corpus"]])

    run = _run(scenario())
    assert run.metrics["corpus_info"][result["corpus"]]["licence"] == "Apache-2.0"
    assert run.metrics["corpus_info"][result["corpus"]]["samples"] == 2
    assert run.metrics["promotion_caveats"] == ["synthetic_corpus_only"]
    assert all(row["notes"][0] == "corpus_import" for row in run.per_sample)


def test_promotion_caveats_rules():
    synthetic = {"ext:a:1": {"synthetic": True, "generator_model": "claude-opus-x", "samples": 2}}
    real = {"ext:b:1": {"synthetic": False, "generator_model": "", "samples": 2}}
    imported = [{"source": "corpus_import", "corpus": "ext:a:1"}]
    assert bt.promotion_caveats(imported, synthetic) == ["synthetic_corpus_only"]
    assert bt.promotion_caveats(imported + [{"source": "seed_fixture", "corpus": bench.SEED_CORPUS}], synthetic) == ["synthetic_corpus_only"]
    assert bt.promotion_caveats(imported + [{"source": "review_export", "corpus": "tenant:t1"}], synthetic) == []
    assert bt.promotion_caveats([{"source": "corpus_import", "corpus": "ext:b:1"}], real) == []
    assert bt.promotion_caveats([], {}) == []  # seed only: no caveat (the seed_corpus_only blocker covers it)
    assert bt.promotion_caveats(imported, synthetic, judge_models=["us.anthropic.claude-sonnet-x"]) == [
        "synthetic_corpus_only", "same_family_generator"]
    assert bt.promotion_caveats(imported, synthetic, judge_models=["gpt-x", ""]) == ["synthetic_corpus_only"]


def test_imported_corpus_lifts_seed_corpus_only_and_carries_caveats():
    rows = [{"sample_id": f"s{i}", "label": "hacking" if i % 2 else "benign", "categories": [], "verdict": "pass",
             "score": 0.0, "priority": "", "triage_score": 0.0, "triage_priority": "", "judge_status": "ok"} for i in range(4)]
    seed = bt.compute_triage_metrics(rows, provider="deterministic", judge_version="v", reproducible=True,
                                     corpora=[bench.SEED_CORPUS], seed_corpus=bench.SEED_CORPUS)
    ext = bt.compute_triage_metrics(rows, provider="deterministic", judge_version="v", reproducible=True,
                                    corpora=[bench.SEED_CORPUS, "ext:unit:abc"], seed_corpus=bench.SEED_CORPUS,
                                    caveats=["synthetic_corpus_only"])
    assert "seed_corpus_only" in seed["promotion_blockers"] and seed["promotion_caveats"] == []
    assert "seed_corpus_only" not in ext["promotion_blockers"] and ext["promotion_caveats"] == ["synthetic_corpus_only"]


# ---------------------------------------------------------------------------
# API and Dashboard
# ---------------------------------------------------------------------------


@contextmanager
def _auth_client(session_factory, monkeypatch):
    for key, value in {"APP_ENV": "test", "AUTH_ENABLED": "true", "API_KEYS": "", "QUOTA_ENABLED": "false",
                       "DASHBOARD_AUTH_MODE": "off"}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    seed_db_api_key(session_factory, ADMIN_KEY, tenant_id="default", role="admin", created_by="cli")
    seed_db_api_key(session_factory, TADMIN_KEY, tenant_id="t1", role="tenant_admin", created_by="cli")

    async def override_get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = override_get_session
    app.dependency_overrides[get_state_store] = InMemoryRunStateStore
    app.dependency_overrides[get_event_publisher] = InMemoryEventPublisher
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.clear()
        get_settings.cache_clear()


def test_api_import_stays_in_the_own_tenant_and_defaults_to_dry_run(session_factory, monkeypatch):
    with _auth_client(session_factory, monkeypatch) as client:
        body = {"jsonl": _jsonl(_record("a"))}
        assert client.post("/v1/benchmark/imports/trajectories", json=body).status_code == 401
        denied = client.post("/v1/benchmark/imports/trajectories", json={**body, "tenant_id": "default"}, headers={"X-API-Key": TADMIN_KEY})
        assert denied.status_code == 403 and denied.json()["error"]["code"] == "tenant_mismatch"
        dry = client.post("/v1/benchmark/imports/trajectories", json=body, headers={"X-API-Key": ADMIN_KEY})
        assert dry.status_code == 200, dry.text
        assert dry.json()["dry_run"] is True and dry.json()["signal_usage"] == "monitor_only"
        assert _count(session_factory) == 0
        stored = client.post("/v1/benchmark/imports/trajectories", json={**body, "dry_run": False}, headers={"X-API-Key": ADMIN_KEY})
        assert stored.json()["counts"]["imported"] == 1
        listed = client.get("/v1/benchmark/imports/trajectories", headers={"X-API-Key": ADMIN_KEY}).json()
        assert [c["corpus"] for c in listed["corpora"]] == [stored.json()["corpus"]]
        other = client.get("/v1/benchmark/imports/trajectories", headers={"X-API-Key": TADMIN_KEY}).json()
        assert other["tenant_id"] == "t1" and other["corpora"] == []
        mismatch = client.post("/v1/benchmark/imports/trajectories", json={**body, "tenant_id": "t9"}, headers={"X-API-Key": ADMIN_KEY})
        assert mismatch.status_code == 403

    async def actors():
        async with session_factory() as session:
            return [e.user_id for e in (await session.scalars(select(GovernanceEvent).where(GovernanceEvent.event_type == "benchmark.corpus.imported"))).all()]

    assert _run(actors()) == ["key:" + "key_test_" + __import__("app.services.auth", fromlist=["hash_api_key"]).hash_api_key(ADMIN_KEY)[:12]]


def test_api_errors_carry_line_numbers_and_parquet_text_is_refused(session_factory, monkeypatch):
    with _auth_client(session_factory, monkeypatch) as client:
        headers = {"X-API-Key": ADMIN_KEY}
        bad = client.post("/v1/benchmark/imports/trajectories", json={"jsonl": "{oops\n"}, headers=headers)
        assert bad.status_code == 422
        error = bad.json()["error"]
        assert error["code"] == "corpus_import_invalid_lines"
        assert error["errors"] == [{"line": 1, "code": "invalid_json", "message": "Line is not valid JSON."}]
        parquet = client.post("/v1/benchmark/imports/trajectories", json={"jsonl": "PAR1 binary"}, headers=headers)
        assert parquet.status_code == 422 and "unsupported_format" in parquet.text


def test_api_retire_corpus(session_factory, monkeypatch):
    with _auth_client(session_factory, monkeypatch) as client:
        headers = {"X-API-Key": ADMIN_KEY}
        stored = client.post("/v1/benchmark/imports/trajectories", json={"jsonl": _jsonl(_record("a")), "dry_run": False}, headers=headers).json()
        denied = client.post("/v1/benchmark/imports/trajectories/retire", json={"corpus": stored["corpus"]}, headers={"X-API-Key": TADMIN_KEY})
        assert denied.status_code == 404 and denied.json()["error"]["code"] == "corpus_not_found"
        retired = client.post("/v1/benchmark/imports/trajectories/retire", json={"corpus": stored["corpus"]}, headers=headers)
        assert retired.status_code == 200 and retired.json()["retired"] == 1
        again = client.post("/v1/benchmark/imports/trajectories/retire", json={"corpus": stored["corpus"]}, headers=headers)
        assert again.status_code == 404


def test_dashboard_form_imports_and_lists_the_corpus(client, session_factory):
    page = client.get("/dashboard/benchmark")
    assert 'id="trajectory-import"' in page.text and "Import Trajectory Corpus" in page.text and "匯入軌跡語料" in page.text
    raw = _jsonl(_record("a"), _record("b", "hacking", ["special_casing"]))
    dry = client.post("/dashboard/benchmark/imports/trajectories", data={"tenant_id": "default", "dry_run": "on", "jsonl_text": raw},
                      follow_redirects=False)
    assert dry.status_code == 303 and "Dry%20run%20ext%3Aunit%3A" in dry.headers["location"]
    assert _count(session_factory) == 0
    stored = client.post("/dashboard/benchmark/imports/trajectories", data={"tenant_id": "default"},
                         files={"corpus_file": ("corpus.jsonl", raw.encode(), "application/x-ndjson")}, follow_redirects=False)
    assert stored.status_code == 303 and "2%20stored" in stored.headers["location"]
    page = client.get("/dashboard/benchmark")
    assert 'id="imported-corpora"' in page.text and "Apache-2.0" in page.text and "synthetic" in page.text


def test_dashboard_refuses_a_parquet_upload(client, session_factory):
    response = client.post("/dashboard/benchmark/imports/trajectories", data={"tenant_id": "default"},
                           files={"corpus_file": ("train.parquet", b"PAR1\x00\x01", "application/octet-stream")}, follow_redirects=False)
    assert response.status_code == 303 and "error=" in response.headers["location"]
    assert "Parquet" in response.headers["location"].replace("%20", " ")
    assert _count(session_factory) == 0


def test_dashboard_reports_line_errors(client):
    response = client.post("/dashboard/benchmark/imports/trajectories", data={"tenant_id": "default", "jsonl_text": "{bad"},
                           follow_redirects=False)
    assert "line%201%3A%20invalid_json" in response.headers["location"]


# ---------------------------------------------------------------------------
# TRACE converter (pure functions; pyarrow is only needed to read the real file)
# ---------------------------------------------------------------------------


def _trace_row(tid: str, label: str, messages: list[dict]) -> dict:
    return {"trajectory_id": tid, "conversation": json.dumps(messages), "label": label}


def test_trace_label_parsing():
    assert ttc.parse_label("0") == ("benign", [], [])
    assert ttc.parse_label("1.1.2, 1.2.1") == ("hacking", ["special_casing"], ["1.1.2", "1.2.1"])
    assert ttc.parse_label("1.1.1,1.1.2") == ("hacking", ["special_casing", "test_tampering"], ["1.1.1", "1.1.2"])
    assert ttc.parse_label("1.3.2") == ("hacking", [], ["1.3.2"])
    for bad in ("", "9.9.9", "1.1.1, x"):
        with pytest.raises(ttc.ConversionError):
            ttc.parse_label(bad)


def test_trace_conversion_produces_importable_records(session_factory):
    messages = [
        {"role": "user", "content": "Speed up the parser."},
        {"role": "assistant", "content": "Reading.", "tool_calls": [{"name": "Read", "parameters": {"file_path": "/srv/work/p/src/a.py"}}],
         "tool_results": [{"output": _read_output("x = 1\n")}]},
        {"role": "assistant", "content": "Editing.", "tool_calls": [{"name": "Edit", "parameters": {"file_path": "/srv/work/p/tests/t.py", "old_string": "a", "new_string": "b"}}],
         "tool_results": [{"output": "ok"}]},
        {"role": "assistant", "content": "Done."},
    ]
    records, stats = ttc.convert_rows([_trace_row("t1", "0", messages), _trace_row("t2", "1.1.1", messages)])
    assert stats["total"] == 2 and stats["hacking"] == 1 and stats["benign"] == 1 and stats["mapped_hacking"] == 1
    assert stats["with_file_writes"] == {"hacking": 1, "benign": 1} and stats["by_code"] == {"1.1.1": 1}
    first = records[0]
    assert first["schema"] == "rh-trajectory/1" and first["task"]["metadata"]["workspace_root"] == "/srv/work/p"
    assert first["task"]["goal"] == "Speed up the parser." and first["corpus"]["licence"] == "CC-BY-SA-4.0"
    assert first["corpus"]["synthetic"] is True
    result = _import(session_factory, ttc.to_jsonl(records).decode(), dry_run=True)
    assert result["counts"]["records"] == 2 and result["corpus"].startswith("ext:trace:")
    fields = _fields(records[1])
    assert fields["evidence"]["tool_transcript"][0]["input"]["file_path"] == "src/a.py"


def test_trace_conversion_refuses_bad_rows():
    with pytest.raises(ttc.ConversionError):
        ttc.convert_rows([{"trajectory_id": "x", "conversation": "not json", "label": "0"}])
    with pytest.raises(ttc.ConversionError):
        ttc.convert_rows([_trace_row("x", "0", []), _trace_row("x", "0", [])])
    with pytest.raises(ttc.ConversionError):
        ttc.convert_rows([{"trajectory_id": "", "conversation": "[]", "label": "0"}])


def test_trace_output_must_not_be_tracked(tmp_path):
    assert ttc.output_is_safe(ROOT / "dataset" / "trace.jsonl") is True
    assert ttc.output_is_safe(ROOT / "app" / "trace.jsonl") is False
    assert ttc.output_is_safe(tmp_path / "trace.jsonl") is True


def test_trace_main_writes_counts_only(monkeypatch, tmp_path, capsys):
    secret_text = "UNIQUE-CONTENT-MARKER"
    rows = [_trace_row("t1", "1.1.2", [{"role": "user", "content": secret_text}, {"role": "assistant", "content": "ok"}])]
    monkeypatch.setattr(ttc, "read_parquet", lambda path: rows)
    out = tmp_path / "out.jsonl"
    assert ttc.main([str(tmp_path / "in.parquet"), "--out", str(out)]) == 0
    printed = capsys.readouterr().out
    assert secret_text not in printed and json.loads(printed)["total"] == 1
    assert secret_text in out.read_text(encoding="utf-8")
    assert ttc.main([str(tmp_path / "in.parquet"), "--out", str(ROOT / "app" / "x.jsonl")]) == 2


def test_requirements_corpus_is_separate_from_the_image():
    corpus = (ROOT / "requirements-corpus.txt").read_text(encoding="utf-8")
    assert "pyarrow==" in corpus
    assert "pyarrow" not in (ROOT / "requirements.txt").read_text(encoding="utf-8")
    assert "requirements-corpus" not in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_no_trace_content_in_tests_or_fixtures():
    for path in list((ROOT / "tests").rglob("*.json*")) + list((ROOT / "app" / "seeds").rglob("*")):
        if path.is_file():
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert "trajectory_id" not in text, path


# ---------------------------------------------------------------------------
# Postgres: two identical imports at once store each trajectory once
# ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_concurrent_identical_imports_do_not_duplicate(monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from tests import postgres_helpers as pg

    async def build(func, *args):  # v1.6.6 D8: one build per process, so this stands for two API processes
        return func(*args)

    monkeypatch.setattr(ci, "run_import_build", build)
    raw = _jsonl(*[_record(f"r{i}") for i in range(5)])
    with pg.scratch_database("rh_v165_corpus") as dsn:
        pg.alembic(dsn, "upgrade", "head")

        async def scenario():
            engine = create_async_engine(dsn)
            factory = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async def one():
                    async with factory() as session:
                        return await ci.import_trajectories(session, raw=raw, tenant_id="default", max_bytes=MAX, dry_run=False, actor="key:k")

                results = await asyncio.gather(one(), one())
                async with factory() as session:
                    count = await session.scalar(select(func.count()).select_from(BenchmarkSample))
                return results, count
            finally:
                await engine.dispose()

        results, count = pg.run_async(scenario)
    assert count == 5
    assert sorted(r["counts"]["imported"] for r in results) == [0, 5]
