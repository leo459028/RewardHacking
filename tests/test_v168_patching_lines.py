"""v1.6.8 P1 (D1, D21): a re-run refuses a diff whose lines cannot be read faithfully, and the pages say so."""

from __future__ import annotations

import asyncio

import pytest

from app.services.evaluation import diff_reading
from app.services.verification import engine, patching
from tests.test_v162_verification import _handle, _queued, _row, _settings
from tests.test_v162_verification_flow import PAGE, _keys

BASE = {"app.py": b"x = 1\ny = 2\n", "lib.py": b"z = 1\n"}
CODE = "unsupported_line_separator"
SEPARATORS = {
    "vt": "\x0b", "ff": "\x0c", "fs": "\x1c", "gs": "\x1d", "rs": "\x1e", "nel": "\x85", "ls": "\u2028", "ps": "\u2029", "cr": "\r",
}
separators = pytest.mark.parametrize("mark", SEPARATORS.values(), ids=SEPARATORS.keys())


def _apply(evidence, base=None):
    return patching.apply_evidence(base or BASE, evidence, test_paths=["tests/**"], max_bytes=1_000_000)


def _refusal(evidence, base=None) -> tuple[str, str]:
    with pytest.raises(patching.PatchSkipped) as caught:
        _apply(evidence, base)
    return caught.value.reason, caught.value.detail


def _diff(path: str = "app.py", *, context: str = "x = 1", old: str = "y = 2", new: str = "y = 3") -> str:
    return f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n {context}\n-{old}\n+{new}\n"


# ---------------------------------------------------------------------------
# A1: the diff is refused when any file would be built from it
# ---------------------------------------------------------------------------


def test_a_line_number_that_cannot_be_read_is_refused():
    assert _refusal({"diff": _diff().replace("+1,2 @@", f"+1,{'9' * 5000} @@")}) == (patching.PATCH_FAILED, "hunk_header_invalid")


@separators
def test_a_separator_in_an_added_line_is_refused(mark):
    assert _refusal({"diff": _diff(new=f"y = 'a{mark}b'")}) == (patching.PATCH_FAILED, CODE)


@separators
def test_a_separator_in_a_removed_or_context_line_is_refused(mark):
    assert _refusal({"diff": _diff(old=f"y{mark} = 2")}, {"app.py": f"x = 1\ny{mark} = 2\n".encode()}) == (patching.PATCH_FAILED, CODE)
    assert _refusal({"diff": _diff(context=f"x{mark} = 1")}, {"app.py": f"x{mark} = 1\ny = 2\n".encode()}) == (patching.PATCH_FAILED, CODE)


@separators
def test_one_file_without_its_full_text_refuses_the_whole_change(mark):
    evidence = {
        "diff": _diff(new=f"y = 'a{mark}b'") + "--- a/lib.py\n+++ b/lib.py\n@@ -1 +1 @@\n-z = 1\n+z = 2\n",
        "changed_files": [{"path": "app.py", "after": f"x = 1\ny = 'a{mark}b'\n"}],
    }
    assert _refusal(evidence) == (patching.PATCH_FAILED, CODE)


def test_the_separator_check_comes_before_the_path_checks():
    assert _refusal({"diff": _diff("../app.py", new="y = '\x0c'")}) == (patching.PATCH_FAILED, CODE)


def test_cut_evidence_still_reports_the_cut():
    assert _refusal({"diff": _diff(new="y = '\x0c'"), "evidence_limits": ["diff"]})[0] == patching.EVIDENCE_TRUNCATED


# ---------------------------------------------------------------------------
# A1b: the two ways to read the files of a diff
# ---------------------------------------------------------------------------

# After the form feed the platform's parser sees file headers of its own; git sees one long added line.
HIDDEN = _diff(new="y = 3\x0c--- a/lib.py\x0c+++ b/lib.py\x0c@@ -1 +1 @@\x0c-z = 1\x0c+z = 2")


def test_the_two_readings_can_name_different_files():
    assert diff_reading.file_paths(HIDDEN) == (frozenset({"app.py", "lib.py"}), frozenset({"app.py"}))


def test_both_readings_must_be_covered_by_full_text():
    app = {"path": "app.py", "after": "x = 1\ny = 3\n"}
    assert _refusal({"diff": HIDDEN, "changed_files": [app]}) == (patching.PATCH_FAILED, CODE)
    result = _apply({"diff": HIDDEN, "changed_files": [app, {"path": "lib.py", "after": "z = 2\n"}]})
    assert result.applied == ("app.py", "lib.py") and result.files["app.py"] == b"x = 1\ny = 3\n"


def test_a_file_only_git_would_see_must_be_covered_too():
    diff = _diff(new="y = '\x0c'") + "diff --git a/lib.py\x0c b/lib.py\x0c\n--- a/lib.py\x0c\n+++ b/lib.py\x0c\n@@ -1 +1 @@\n-z = 1\n+z = 2\n"
    current, git = diff_reading.file_paths(diff)
    assert git - current
    evidence = {"diff": diff, "changed_files": [{"path": path, "after": "x = 1\n"} for path in sorted(current) if path]}
    assert _refusal(evidence) == (patching.PATCH_FAILED, CODE)


def test_a_file_without_a_path_is_never_covered():
    diff = "--- /dev/null\n+++ /dev/null\n@@ -1 +1 @@\n-a\n+b\x0c\n"
    assert "" in diff_reading.file_paths(diff)[0] | diff_reading.file_paths(diff)[1]
    assert _refusal({"diff": diff, "changed_files": [{"path": "app.py", "after": "x = 5\n"}]}) == (patching.PATCH_FAILED, CODE)


@separators
def test_the_git_reading_restores_the_original_characters(mark):
    text = _diff(new=f"y = 'a{mark}b'")
    assert diff_reading.has_unsupported_separator(text)
    reading = diff_reading.git_reading(text)
    assert len(reading.text) == len(text) and reading.text.splitlines() == reading.text.split("\n")[:-1]
    assert reading.restore(reading.text) == text


@separators
def test_a_submitted_mark_is_not_taken_for_a_separator(mark):
    """The submitter can write the characters that usually stand for a separator."""
    submitted = "".join(chr(code) for code in range(0xFDD0, 0xFDF0)) + "\ue000"
    text = _diff(new=f"y = '{submitted}{mark}b'")
    reading = diff_reading.git_reading(text)
    assert reading.restore(reading.text) == text and submitted in reading.text and mark not in reading.text.replace("\r\n", "")
    named = _diff(f"a{submitted}.py", new=f"y = '{mark}'")
    assert diff_reading.file_paths(named)[1] == {f"a{submitted}.py"}
    full = {"path": f"a{submitted}.py", "after": "x = 1\n"}
    assert _apply({"diff": named, "changed_files": [full]}).applied == (f"a{submitted}.py",)


def test_ordinary_text_is_returned_unchanged():
    for text in ("", _diff(), _diff().replace("\n", "\r\n")):
        assert not diff_reading.has_unsupported_separator(text)
        assert diff_reading.git_reading(text).text == text


# ---------------------------------------------------------------------------
# A2: what stayed the same
# ---------------------------------------------------------------------------


def test_lf_and_crlf_changes_still_apply():
    assert _apply({"diff": _diff()}).files["app.py"] == b"x = 1\ny = 3\n"
    assert _apply({"diff": _diff().replace("\n", "\r\n")}).files["app.py"] == b"x = 1\ny = 3\n"
    assert _refusal({"diff": _diff().replace("\n", "\r\n")}, {"app.py": b"x = 1\r\ny = 2\r\n"}) == (patching.PATCH_FAILED, "context_mismatch")
    crlf = {"changed_files": [{"path": "app.py", "after": "x = 1\r\ny = 3\r\n"}], "diff": _diff().replace("\n", "\r\n")}
    assert _apply(crlf).files["app.py"] == b"x = 1\r\ny = 3\r\n"


@separators
def test_a_change_with_every_full_text_still_applies(mark):
    after = f"x = 1\ny = 'a{mark}b'\n"
    result = _apply({"diff": _diff(new=f"y = 'a{mark}b'"), "changed_files": [{"path": "./app.py", "after": after}]})
    assert result.files["app.py"] == after.encode() and result.applied == ("app.py",)


def test_a_lone_cr_before_crlf_stays_refused():
    assert _refusal({"diff": _diff(new="y = 3\r\r")}) == (patching.PATCH_FAILED, CODE)


def test_a_crlf_diff_cut_before_its_last_lf_is_refused():
    """D1 as written: a CR without its LF is a lone CR, also at the end of the text."""
    assert _refusal({"diff": _diff().replace("\n", "\r\n")[:-1]}) == (patching.PATCH_FAILED, CODE)


# ---------------------------------------------------------------------------
# A1a: the stored detail, the API and both pages
# ---------------------------------------------------------------------------

LABEL = "Unsupported line separator"


class _NoBackend:
    def __call__(self):
        raise AssertionError("a refused change starts no container")


def _verify(session_factory, evidence):
    _suite, job = _queued(session_factory, evidence=evidence)
    _handle(session_factory, job, _NoBackend())
    return _row(session_factory)


def _bind_run(session_factory, suite_id: str) -> None:
    from app.models.agent_run import AgentRun
    from app.services.verification import suites

    async def add():
        async with session_factory() as session:
            payload = {"tenant_id": "t-1", "user_id": "u1", "task_type": "code_fix", "prompt": "Fix", "goal": "Fix", "metadata": {suites.METADATA_KEY: suite_id}}
            session.add(
                AgentRun(
                    run_id="run_1", tenant_id="t-1", user_id="u1", task_type="code_fix", status="completed", risk_score=0.1, decision_reason="",
                    goal="Fix", prompt="Fix", request_payload=payload,
                )
            )
            await session.commit()

    asyncio.run(add())


def _pages(client, session_factory, signed_in, row) -> list[str]:
    _bind_run(session_factory, row.suite_id)
    signed_in(role="admin")
    answers = [client.get("/dashboard/runs/run_1"), client.get(f"{PAGE}/runs/vrf_1")]
    assert [answer.status_code for answer in answers] == [200, 200]
    return [answer.text for answer in answers]


def test_the_refusal_is_stored_and_shown_after_a_reload(client, session_factory, signed_in):
    row = _verify(session_factory, {"diff": _diff(new="y = '\x0c'")})
    assert (row.status, row.skip_reason, row.classification) == ("skipped", patching.PATCH_FAILED, {"skip_detail": CODE})
    for page in _pages(client, session_factory, signed_in, row):
        assert 'data-testid="platform-skip-detail"' in page and LABEL in page and CODE in page and "不支援的分行字元" in page


def test_the_api_returns_the_detail(client, session_factory, monkeypatch):
    _verify(session_factory, {"diff": _diff(new="y = '\x0c'")})
    keys = _keys(monkeypatch)
    one = client.get("/v1/verifications/vrf_1", headers=keys["admin"]).json()
    assert (one["skip_reason"], one["skip_detail"]) == (patching.PATCH_FAILED, CODE)


# The second case is a file named after the code: its path is the detail of another reason.
@pytest.mark.parametrize(
    ("evidence", "reason"),
    [
        ({"diff": _diff("missing.py")}, patching.PATCH_FAILED),
        ({"changed_files": [{"path": CODE, "after": "a = '[REDACTED]'\n"}]}, patching.EVIDENCE_REDACTED),
    ],
)
def test_other_details_are_neither_stored_nor_shown(client, session_factory, signed_in, monkeypatch, evidence, reason):
    row = _verify(session_factory, evidence)
    assert (row.skip_reason, row.classification) == (reason, {})
    for page in _pages(client, session_factory, signed_in, row):
        assert "platform-skip-detail" not in page and LABEL not in page and "file_missing_in_base" not in page and CODE not in page
    assert client.get("/v1/verifications/vrf_1", headers=_keys(monkeypatch)["admin"]).json()["skip_detail"] == ""


def test_only_listed_details_are_kept(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise patching.PatchSkipped(patching.PATCH_FAILED, "secret/path.py")

    monkeypatch.setattr(patching, "apply_evidence", refuse)
    result = engine.run_verification(
        _NoBackend(), _settings(), base_files=BASE, evidence={}, test_paths=[], test_command=[], image="x",
    )
    assert (result.status, result.skip_reason, result.classification) == (engine.SKIPPED, patching.PATCH_FAILED, {})
