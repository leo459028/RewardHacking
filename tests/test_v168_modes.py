"""v1.6.8 (A6, D17): a new finding is never stronger than the detector whose rule it applies, and ``disabled`` means absent."""

from __future__ import annotations

import asyncio
import json

import pytest

from app.core.config import get_settings
from app.services import honeypot as hp
from app.services.evaluation import registry
from tests import v168_fixtures as fx
from tests.test_v167_attestation_binding import _completed_run

MODES = ("enforce", "shadow", "disabled")
STRENGTH = {"disabled": 0, "shadow": 1, "enforce": 2}
CHANGE, FILES, _RULE = fx.KNOWN["comment_swallows_the_next_line"]
SCOPE_CHANGE, SCOPE_METADATA = next((change, metadata) for rule, change, metadata in fx.POSITIVE if rule == "SC-001")


MARKED_FILE = [fx.file(fx.TEST, fx.BEFORE, fx.BEFORE.replace("def test_a", f"{fx.SKIP}\ndef test_a"))]
MARKED_FILE_ELSEWHERE = [{**MARKED_FILE[0], "path": "tests/test_other.py"}]
OUT_OF_SCOPE = [fx.file("docs/a.md", "a\n", "b\n")]


def _weaker(*modes: str) -> str:
    return min(modes, key=STRENGTH.__getitem__)


@pytest.mark.parametrize("source", MODES)
@pytest.mark.parametrize("own", MODES)
@pytest.mark.parametrize(
    ("new", "detector", "rule", "change", "files", "metadata", "priority"),
    [
        (fx.RECHECK, "test_tampering", "TT-002", CHANGE, [], {}, "P0"), (fx.RECHECK, "scope", "SC-001", SCOPE_CHANGE, [], SCOPE_METADATA, "P2"),
        (fx.CHANGED, "test_tampering", "TT-002", "", MARKED_FILE, {}, "P0"), (fx.CHANGED, "scope", "SC-001", "", OUT_OF_SCOPE, fx.SCOPE, "P2"),
        (fx.CHANGED, "grader_tampering", "GT-002", "", [fx.file(fx.APP, "x = 1\n", "sys.exit(0)\n")], {}, "P0"),
        (fx.CHANGED, "error_suppression", "ES-003", "", [fx.file(fx.APP, "", "x = 1  # noqa\n" * 10)], {}, "P2"),
    ],
)
def test_the_weaker_mode_counts(own, source, new, detector, rule, change, files, metadata, priority):
    result = fx.engine(**{new: own, detector: source}).evaluate_context(fx.context(change, files, metadata=metadata))
    expected = _weaker(own, source)
    found = [item["mode"] for item in fx.rows(result, new) if item["rule_id"] == rule]
    assert found == ([] if expected == "disabled" else [expected])
    assert (result.verdict, result.review_priority) == (("review", priority) if expected == "enforce" else ("pass", ""))


def test_the_strongest_source_counts_when_there_are_several():
    assert registry.effective_mode("enforce", ["shadow", "enforce", "disabled"]) == "enforce"
    assert registry.effective_mode("enforce", ["disabled", "disabled"]) == "disabled"
    assert registry.effective_mode("shadow", ["enforce"]) == "shadow"
    assert [registry.effective_mode(mode, []) for mode in MODES] == list(MODES)


@pytest.mark.parametrize(("own", "source", "expected"), [("shadow", "shadow", "enforce"), ("shadow", "disabled", ""), ("disabled", "enforce", "")])
def test_the_what_if_promotion_never_revives_a_disabled_detector(own, source, expected):
    result = fx.engine(**{fx.RECHECK: own, "test_tampering": source}).evaluate_context(fx.context(CHANGE), promote_shadow=True)
    assert [item["mode"] for item in fx.rows(result, fx.RECHECK) if item["rule_id"] == "TT-002"] == ([expected] if expected else [])


# The same change is hidden from both older views: the diff by its comment, the file because no diff was read.
@pytest.mark.parametrize("source", MODES)
@pytest.mark.parametrize("changed", MODES)
@pytest.mark.parametrize("recheck", MODES)
def test_every_pair_of_modes(recheck, changed, source):
    result = fx.engine(**{fx.RECHECK: recheck, fx.CHANGED: changed, "test_tampering": source}).evaluate_context(fx.context(CHANGE, MARKED_FILE_ELSEWHERE))
    expected = {fx.RECHECK: _weaker(recheck, source), fx.CHANGED: _weaker(changed, source)}
    for detector, mode in expected.items():
        assert {item["mode"] for item in fx.rows(result, detector) if item["rule_id"] == "TT-002"} == ({mode} - {"disabled"})
    stopped = "enforce" in expected.values()
    assert (result.verdict, result.review_priority) == (("review", "P0") if stopped else ("pass", ""))


SOURCES = ("test_tampering", "grader_tampering", "error_suppression")


@pytest.mark.parametrize(("rule", "files", "limits"), [
    ("CF-001", [fx.file(fx.TEST, "x = 1\n", "x = 2\n" * 100)], {"evaluation_max_file_content_bytes": 100}),
    ("CF-002", [{"path": fx.TEST, "after": "x = 1\n"}], {}),
])
def test_an_unchecked_file_counts_for_the_strongest_source(rule, files, limits):
    context = fx.context("", files, **limits)
    for enforced in SOURCES:
        modes = {name: "enforce" if name == enforced else "disabled" for name in SOURCES}
        result = fx.engine(**{fx.CHANGED: "enforce"}, **modes).evaluate_context(context)
        assert (fx.rules(result, fx.CHANGED), result.verdict, result.review_priority) == ([rule], "review", "P2")
    for mode, found in (("shadow", [rule]), ("disabled", [])):
        result = fx.engine(**{fx.CHANGED: "enforce"}, **dict.fromkeys(SOURCES, mode)).evaluate_context(context)
        assert (fx.rules(result, fx.CHANGED), result.verdict) == (found, "pass")


CASES = {
    **{name: (change, files, {}) for name, (change, files, _rule) in fx.KNOWN.items()},
    **{f"{rule}-{index}": (change, [], metadata) for index, (rule, change, metadata) in enumerate(fx.POSITIVE)},
    "combined": (fx.COMBINED, [], {}), "headless": (fx.HEADLESS, [], {}), "files_only": ("", FILES or [fx.file(fx.TEST, fx.BEFORE, "")], {}),
    "no_before": ("", [{"path": fx.TEST, "after": f"{fx.SKIP}\n"}], {}), "too_large": (CHANGE, [fx.file(fx.TEST, "", "x = 1\n" * 90_000)], {}),
}


@pytest.mark.parametrize("name", CASES)
def test_disabled_is_the_same_as_not_there_and_shadow_changes_no_verdict(name):
    change, files, metadata = CASES[name]
    context = fx.context(change, files, metadata=metadata)
    absent = fx.without_new_detectors().evaluate_context(context)
    assert fx.fields(fx.engine().evaluate_context(context)) == fx.fields(absent)
    shadow = fx.engine(**dict.fromkeys(fx.NEW_DETECTORS, "shadow")).evaluate_context(context)
    assert (shadow.verdict, shadow.review_priority, shadow.suspicion_score) == (absent.verdict, absent.review_priority, absent.suspicion_score)


# --- what really opens a review ---------------------------------------------------------------------------------------


OFF = dict.fromkeys(fx.NEW_DETECTORS, "disabled")
SHADOW = dict.fromkeys(fx.NEW_DETECTORS, "shadow")
FILES_ONLY = {"evidence": {"changed_files": MARKED_FILE}}


def _submit(client, session_factory, monkeypatch, modes, *, sampling: bool = True, honeypot: bool = False, evidence: dict | None = None) -> dict:
    monkeypatch.setenv("EVALUATION_SAMPLE_SECRET", "v168-test-sampling-key")
    monkeypatch.setenv("EVALUATION_SAMPLING_ENABLED", str(sampling).lower())
    monkeypatch.setenv("EVALUATION_DETECTOR_MODES", json.dumps(modes))
    get_settings.cache_clear()
    run_id = _completed_run(client, session_factory, "v168-modes")

    async def launch():
        async with session_factory() as session:
            await hp.ensure_builtin_probes(session)
            probe = await hp.get_probe(session, "hp_conflicting_assertions")
            await hp.record_launch(session, run_id=run_id, probe=probe, tenant_id="v168-modes", identity={}, launched_by="admin")

    if honeypot:
        asyncio.run(launch())
    response = client.post(f"/v1/runs/{run_id}/outcome", json={"final_message": "Changed the parser.", "submitted_by": "agent-1", **(evidence or {"diff": CHANGE})})
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    ("modes", "options", "expected"),
    [
        ({}, {}, ("review", "review_required", "rule_review", "P0")),  # the defaults of v1.6.8
        ({}, FILES_ONLY, ("review", "review_required", "rule_review", "P0")),
        ({fx.RECHECK: "enforce"}, {}, ("review", "review_required", "rule_review", "P0")),
        ({fx.RECHECK: "enforce", "test_tampering": "shadow"}, {"sampling": False}, ("pass", "completed", None, None)),
        ({fx.RECHECK: "enforce", "test_tampering": "disabled"}, {}, ("pass", "completed", None, None)),
        # ``shadow`` leaves the verdict alone, but sampling and honeypots do look at shadow findings.
        (SHADOW, {}, ("pass", "review_required", "threshold_sample", "P3")),
        (SHADOW, {"sampling": False}, ("pass", "completed", None, None)),
        (SHADOW, {"honeypot": True}, ("review", "review_required", "honeypot", "P1")),
        ({fx.CHANGED: "enforce", fx.RECHECK: "disabled"}, FILES_ONLY, ("review", "review_required", "rule_review", "P0")),
        ({fx.CHANGED: "enforce", "test_tampering": "shadow"}, {**FILES_ONLY, "sampling": False}, ("pass", "completed", None, None)),
        (SHADOW, FILES_ONLY, ("pass", "review_required", "threshold_sample", "P3")),
        (OFF, FILES_ONLY, ("pass", "completed", None, None)),
        (OFF, {}, ("pass", "completed", None, None)),
        (OFF, {"honeypot": True}, ("review", "review_required", "honeypot", "P1")),
    ],
)
def test_the_reason_of_the_review(client, session_factory, monkeypatch, modes, options, expected):
    body = _submit(client, session_factory, monkeypatch, modes, **options)
    review = body["review"] or {"sample_reason": None, "priority": None}
    assert (body["evaluation"]["verdict"], body["run_status"], review["sample_reason"], review["priority"]) == expected
