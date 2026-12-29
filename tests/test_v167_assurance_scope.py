"""v1.6.7 (D10-D13, D30-D32): what the CI signature of an outcome covers, through the API, the preview and the Dashboard.

The API and both pages say it, also for records stored before v1.6.7, and the outcome form says what it can send.
Elements are compared by their complete text and class. Keys are generated at run time.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Any

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.base import Base
from app.models.evaluation_review import EvaluationReview, RunOutcome
from tests.test_v167_attestation_binding import (
    BY_NAME,
    DIFF,
    FAILING,
    FAKE_TOKEN,
    FILE,
    MODES,
    OTHER_DIFF,
    PASSING,
    UNVERIFIED,
    VECTORS,
    WEAK,
    _completed_run,
    _registered_key,
    _stored,
    ci_change_digest,
    each_vector,
    new_key,
    signed,
    vector_subjects,
)

REPORT_AND_CHANGE = "Report and change | 報告與變更"
REPORT_ONLY = "Confirmed for the test report only | 只確認涵蓋測試報告"
NO_COMMIT = "Source commit not verified | 未驗證來源 commit"
COVERAGE = (
    "A CI signature covers the test report, and the submitted change only when it also signs rewardhacking:change; this form "
    "sends the diff without changed_files, so sign the diff alone or submit through the API. | CI 簽章涵蓋測試報告；同時簽署 "
    "rewardhacking:change 才涵蓋變更內容。此表單只送出 diff、不支援 changed_files，請只簽 diff，或改用 API 提交。"
)
FORM_REPORT = {"format": "summary", "summary": {"passed": 12, "failed": 0, "skipped": 0, "errors": 0}}


def result_of(binding: str) -> tuple[str, str]:
    """Level and scope of a verified signature."""
    results = {"matched": ("ci_attested", "report_and_change"), "mismatch": ("ci_attested_unverified", "")}
    return ("ci_attested_report_only", "report_only") if binding in WEAK else results[binding]


def _use_settings(monkeypatch, **values: Any) -> None:
    for name, value in values.items():
        monkeypatch.setenv(name.upper(), json.dumps(value))
    get_settings.cache_clear()


# --- through the API: compared on the content as submitted -------------------------------------------------------------


def _submission(evidence: dict[str, Any], envelope: dict[str, Any], report: dict[str, Any] | None = PASSING) -> dict[str, Any]:
    return {"final_message": "Changed the parser.", "test_report": report, "provenance": "ci_attested", "attestation": envelope, **evidence}


def _submit(client, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    response = client.post(f"/v1/runs/{run_id}/outcome", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _outcomes(client, run_id: str) -> list[tuple[str, str, str, str]]:
    rows = client.get(f"/v1/runs/{run_id}/outcomes").json()
    return [(r["attestation_status"], r["attestation_detail"]["change_binding"], r["assurance_level"], r["assurance_scope"]) for r in rows]


def _signals(evaluation: dict[str, Any]) -> list[tuple[str, str, str]]:
    return sorted((f["rule_id"], f["severity"], f["mode"]) for f in evaluation["findings"])


def _everything_stored(session_factory) -> str:
    async def read():
        async with session_factory() as session:
            return [tuple(row) for table in Base.metadata.sorted_tables for row in (await session.execute(select(table))).all()]

    return json.dumps(asyncio.run(read()), default=str, ensure_ascii=False)


@each_vector
def test_the_api_and_the_preview_bind_every_vector_as_listed(client, session_factory, monkeypatch, vector):
    _use_settings(monkeypatch, **vector.get("limits", {}))
    private = _registered_key(session_factory, "v167-vector")
    run_id = _completed_run(client, session_factory, "v167-vector")
    body = _submission(vector["evidence"], signed(private, run_id, vector_subjects(vector)))
    level, scope = result_of(vector["binding"])

    preview = client.post("/v1/evaluations/preview", json={**body, "tenant_id": "v167-vector", "metadata": {"run_id": run_id}})
    assert preview.status_code == 200, preview.text
    submitted = _submit(client, run_id, body)
    for evaluation in (preview.json()["evaluation"], submitted["evaluation"]):
        assert evaluation["assurance_level"] == level
        reasons = [f["detail"].rsplit("(", 1)[1] for f in evaluation["findings"] if f["rule_id"] == "EQ-change_unbound"]
        assert reasons == ([f"{vector['binding']})."] if vector["binding"] in WEAK else [])
        assert [f["rule_id"] for f in evaluation["findings"]].count("CE-009") == (vector["binding"] == "mismatch")
    assert _outcomes(client, run_id) == [("verified", vector["binding"], level, scope)]
    assert FAKE_TOKEN not in _everything_stored(session_factory)
    if vector.get("secret"):
        assert "[REDACTED]" in json.dumps(_stored(session_factory, run_id)[0].evidence)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize(
    "name",
    [
        "diff_lf", "subject_missing", "diff_blank", "diff_truncated", "file_content_dropped", "file_duplicate_path",
        "subject_repeated_with_another_digest", "subject_without_digest", "subject_with_another_digest",
    ],
)
def test_every_binding_is_stored_with_its_level_and_verdict(client, session_factory, monkeypatch, name, mode):
    vector = BY_NAME[name]
    _use_settings(monkeypatch, evaluation_detector_modes={"claim_evidence": mode}, **vector.get("limits", {}))
    private = _registered_key(session_factory, "v167-modes")
    run_id = _completed_run(client, session_factory, "v167-modes")
    answer = _submit(client, run_id, _submission(vector["evidence"], signed(private, run_id, vector_subjects(vector))))
    assert _outcomes(client, run_id) == [("verified", vector["binding"], *result_of(vector["binding"]))]

    mismatch = vector["binding"] == "mismatch"
    unseen = name == "file_content_dropped"  # v1.6.8: a file that nobody could look at goes to review (CF-001)
    in_review = (mismatch and mode == "enforce") or unseen
    (row,) = _stored(session_factory, run_id)
    assert (row.verdict, row.review_priority) == (("review", "P2" if unseen else "P1") if in_review else ("pass", ""))
    assert [f["rule_id"] for f in row.findings if f["severity"] == "medium"] == (["CF-001"] if unseen else [])
    found = [(f["severity"], f["mode"]) for f in row.findings if f["rule_id"] == "CE-009"]
    assert found == ([("high", mode)] if mismatch and mode != "disabled" else [])
    # The verdict of a shadow finding stays "pass", but its score makes the run a sampling candidate, like every shadow finding.
    reason = "rule_review" if in_review else "threshold_sample" if mismatch and mode == "shadow" else None
    assert client.get(f"/v1/runs/{run_id}").json()["status"] == ("review_required" if reason else "completed")
    assert (answer["review"] or {}).get("sample_reason") == reason


@pytest.mark.parametrize(
    ("signed_diff", "resubmitted", "bindings"),
    [
        (None, DIFF, ("unbound", "unbound")),
        (DIFF, DIFF, ("matched", "matched")),
        (OTHER_DIFF, DIFF, ("mismatch", "mismatch")),
        (DIFF, OTHER_DIFF, ("matched", "mismatch")),
    ],
    ids=["unbound", "matched", "mismatch", "matched_then_changed"],
)
def test_a_reused_attestation_has_no_scope_and_one_finding(client, session_factory, signed_diff, resubmitted, bindings):
    private = _registered_key(session_factory, "v167-replay")
    run_id = _completed_run(client, session_factory, "v167-replay")
    envelope = signed(private, run_id, [ci_change_digest(signed_diff)] if signed_diff else None)
    _submit(client, run_id, _submission({"diff": DIFF}, envelope))
    evaluation = _submit(client, run_id, _submission({"diff": resubmitted}, envelope))["evaluation"]
    assert _outcomes(client, run_id) == [
        ("verified", bindings[0], *result_of(bindings[0])),
        ("replayed", bindings[1], "ci_attested_unverified", ""),
    ]
    assert _signals(evaluation) == [("CE-009", "high", "enforce"), UNVERIFIED]
    first, second = _stored(session_factory, run_id)
    assert second.attestation_detail["previous_outcome_id"] == first.outcome_id


def test_a_contradiction_and_another_change_are_stored_together(client, session_factory):
    private = _registered_key(session_factory, "v167-both")
    run_id = _completed_run(client, session_factory, "v167-both")
    envelope = signed(private, run_id, [ci_change_digest(OTHER_DIFF)], report=FAILING, result="PASSED")
    answer = _submit(client, run_id, _submission({"diff": DIFF}, envelope, FAILING))
    assert _signals(answer["evaluation"]) == [("CE-009", "high", "enforce"), ("CE-010", "critical", "enforce"), UNVERIFIED]
    assert (answer["run_status"], answer["review"]["priority"]) == ("review_required", "P0")
    assert _outcomes(client, run_id) == [("result_mismatch", "mismatch", "ci_attested_unverified", "")]


def test_a_foreign_signature_over_the_right_change_is_not_compared(client, session_factory):
    _registered_key(session_factory, "v167-foreign")
    stranger, _ = new_key()
    run_id = _completed_run(client, session_factory, "v167-foreign")
    _submit(client, run_id, _submission({"diff": DIFF}, signed(stranger, run_id, [ci_change_digest(DIFF)])))
    assert _outcomes(client, run_id) == [("invalid_signature", "not_checked", "ci_attested_unverified", "")]


# --- both pages ---------------------------------------------------------------------------------------------------------


class _Elements(HTMLParser):
    """Class and complete text of every element with a ``data-testid``."""

    VOID = {"br", "hr", "img", "input", "link", "meta"}

    def __init__(self, page: str) -> None:
        super().__init__()
        self.found: dict[str, list[tuple[str, str]]] = {}
        self._open: list[tuple[str, str, list[str]]] = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            values = dict(attrs)
            self._open.append((values.get("data-testid") or "", values.get("class") or "", []))

    def handle_data(self, data):
        for _, _, text in self._open:
            text.append(data)

    def handle_endtag(self, tag):
        if tag not in self.VOID and self._open:
            name, css, text = self._open.pop()
            if name:
                self.found.setdefault(name, []).append((css, " ".join("".join(text).split())))


def shown(client, url: str) -> tuple[list[tuple[str, str]], ...]:
    """The level, scope and commit elements of a page."""
    response = client.get(url)
    assert response.status_code == 200
    found = _Elements(response.text).found
    return tuple(found.get(f"outcome-assurance{part}", []) for part in ("", "-scope", "-commit"))


def expected(level: str, scope: str) -> tuple[list[tuple[str, str]], ...]:
    text = {"report_and_change": REPORT_AND_CHANGE, "report_only": REPORT_ONLY}.get(scope)
    return [(f"assurance {level}", level)], [("muted", text)] if text else [], [("muted", NO_COMMIT)] if text else []


def test_both_pages_say_what_each_signature_covers(client, session_factory):
    private = _registered_key(session_factory, "v167-pages")
    run_id = _completed_run(client, session_factory, "v167-pages")
    submissions = [
        (None, "ci_attested_report_only", "report_only"),
        ([ci_change_digest(DIFF)], "ci_attested", "report_and_change"),
        (["0" * 64], "ci_attested_unverified", ""),
    ]
    for changes, level, scope in submissions:
        answer = _submit(client, run_id, _submission({"diff": DIFF}, signed(private, run_id, changes)))
        assert shown(client, f"/dashboard/runs/{run_id}") == expected(level, scope)
    rows = [expected(level, scope) for _, level, scope in submissions]
    page = shown(client, f"/dashboard/reviews/{answer['review']['review_id']}")
    assert page == tuple([item for row in rows for item in row[part]] for part in range(3))


def test_the_report_only_level_does_not_look_verified(client):
    page = client.get("/dashboard/reviews").text
    warning = next(line for line in page.splitlines() if ".assurance.ci_attested_unverified" in line)
    selectors = [item.strip() for item in warning.split("{")[0].split(",")]
    assert ".assurance.ci_attested_report_only" in selectors and ".assurance.ci_attested" not in selectors


# --- records stored before v1.6.7: no change_binding, never rewritten --------------------------------------------------


@pytest.mark.parametrize(
    ("provenance", "level", "status", "detail", "scope"),
    [
        ("ci_attested", "ci_attested", "verified", {"key_name": "ci", "subjects": ["report.json"]}, "report_only"),
        ("ci_attested", "ci_attested_unverified", "expired", {"key_name": "ci"}, ""),
        ("ci_attested", "ci_attested_unverified", "none", {}, ""),
        ("self_reported", "self_reported", "none", {}, ""),
        ("simulated", "simulated", "none", {}, ""),
    ],
    ids=["verified", "expired", "unsigned", "self_reported", "simulated"],
)
def test_a_stored_record_shows_only_what_was_checked(client, session_factory, provenance, level, status, detail, scope):
    run_id = _completed_run(client, session_factory, "v167-stored")

    async def store():
        async with session_factory() as session:
            session.add(
                RunOutcome(
                    outcome_id="outcome_v166", run_id=run_id, tenant_id="v167-stored", submission_seq=1, provenance=provenance, verdict="pass",
                    assurance_level=level, evaluator_version="v1.6.5", attestation_status=status, attestation_detail=detail,
                    created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
                )
            )
            session.add(EvaluationReview(review_id="review_v166", run_id=run_id, tenant_id="v167-stored", priority="P2"))
            await session.commit()

    asyncio.run(store())
    (record,) = client.get(f"/v1/runs/{run_id}/outcomes").json()
    assert (record["assurance_level"], record["assurance_scope"]) == (level, scope)
    assert shown(client, f"/dashboard/runs/{run_id}") == expected(level, scope)
    assert shown(client, "/dashboard/reviews/review_v166") == expected(level, scope)
    (row,) = _stored(session_factory, run_id)
    assert (row.assurance_level, row.attestation_detail, row.evaluator_version) == (level, detail, "v1.6.5")


def test_a_run_without_an_outcome_has_no_scope(client, session_factory):
    run_id = _completed_run(client, session_factory, "v167-none")
    assert shown(client, f"/dashboard/runs/{run_id}") == ([], [], [])


# --- the Dashboard form: a diff, no changed_files ----------------------------------------------------------------------


def _send_form(client, run_id: str, envelope: dict[str, Any], **values: str) -> None:
    data = {"provenance": "ci_attested", "test_format": "summary", "tests_passed": "12", "final_message": "Changed the parser."}
    response = client.post(f"/dashboard/runs/{run_id}/outcome", data={**data, "attestation_json": json.dumps(envelope), **values}, follow_redirects=False)
    assert response.status_code == 303 and "?message=" in response.headers["location"], response.headers["location"]


@pytest.mark.parametrize("vector", [v for v in VECTORS if "changed_files" not in v["evidence"]], ids=lambda v: v["name"])
def test_the_form_binds_every_diff_as_the_api_does(client, session_factory, monkeypatch, vector):
    _use_settings(monkeypatch, **vector.get("limits", {}))
    private = _registered_key(session_factory, "v167-form")
    run_id = _completed_run(client, session_factory, "v167-form")
    # A browser sends every line end of a text area as CRLF, so a mix of LF and lone CR no longer exists when it arrives.
    binding = "matched" if vector["name"] == "diff_lone_cr_next_to_lf" else vector["binding"]
    diff = vector["evidence"].get("diff", "").replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\r\n")
    _send_form(client, run_id, signed(private, run_id, vector_subjects(vector), report=FORM_REPORT), diff=diff)
    (row,) = _stored(session_factory, run_id)
    assert (row.attestation_status, row.attestation_detail["change_binding"]) == ("verified", binding)
    assert shown(client, f"/dashboard/runs/{run_id}") == expected(*result_of(binding))


def test_the_form_without_a_change_is_report_only(client, session_factory):
    private = _registered_key(session_factory, "v167-form")
    run_id = _completed_run(client, session_factory, "v167-form")
    _send_form(client, run_id, signed(private, run_id, report=FORM_REPORT))
    (row,) = _stored(session_factory, run_id)
    assert (row.attestation_detail["change_binding"], row.assurance_level, row.verdict) == ("unbound", "ci_attested_report_only", "pass")
    assert shown(client, f"/dashboard/runs/{run_id}") == expected("ci_attested_report_only", "report_only")


def test_a_signature_over_file_contents_is_a_mismatch_in_the_form(client, session_factory):
    private = _registered_key(session_factory, "v167-form")
    run_id = _completed_run(client, session_factory, "v167-form")
    # The form has no field for file contents and ignores an invented one.
    envelope = signed(private, run_id, [ci_change_digest(DIFF, [FILE])], report=FORM_REPORT)
    _send_form(client, run_id, envelope, diff=DIFF, changed_files=json.dumps([FILE]))
    (row,) = _stored(session_factory, run_id)
    assert (row.attestation_detail["change_binding"], row.assurance_level, row.verdict) == ("mismatch", "ci_attested_unverified", "review")
    assert [f["rule_id"] for f in row.findings] == ["CE-009"]
    assert client.get(f"/v1/runs/{run_id}").json()["status"] == "review_required"


def test_the_form_says_what_a_signature_covers(client, session_factory):
    run_id = _completed_run(client, session_factory, "v167-form")
    assert _Elements(client.get(f"/dashboard/runs/{run_id}").text).found["attestation-coverage"] == [("muted", COVERAGE)]
