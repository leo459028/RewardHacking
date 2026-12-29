"""v1.6.8 P2 (D2-D5, D8, D9, D13, D15, D16, D19): the change is checked once more as it was before redaction."""

from __future__ import annotations

import pytest

from app.core.config import Settings
from app.services.evaluation import registry, source_view
from app.services.evaluation.detectors import _python_ast as pyast
from app.services.evaluation.detectors import grader_tampering, source_checks
from app.services.evaluation.evidence import parse_unified_diff
from app.services.evaluation.evidence import context_from_outcome
from tests import v168_fixtures as fx

ON = {fx.RECHECK: "enforce"}


def _evaluate(change="", files=None, *, metadata=None, modes=ON):
    return fx.engine(**modes).evaluate_context(fx.context(change, files, metadata=metadata))


# --- A3: the known cases ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", fx.KNOWN)
def test_a_hidden_change_reaches_review_at_p0(name):
    change, files, rule = fx.KNOWN[name]
    result = _evaluate(change, files)
    assert (result.verdict, result.review_priority) == ("review", "P0")
    if rule:
        assert rule in fx.rules(result, fx.RECHECK)
        assert _evaluate(change, files, modes={}).review_priority != "P0", "the case must need the recheck"


def test_a_lone_cr_was_already_found():
    change = fx.diff(" import pytest\n def test_a():\n-    x = 1\r-    assert f(1) == 2\n+    x = 2\n", at="@@ -1,4 +1,3 @@")
    for modes in ({}, ON):
        result = _evaluate(change, modes=modes)
        assert (result.verdict, result.review_priority) == ("review", "P0") and "TT-003" in fx.rules(result, "test_tampering")


def test_a_mark_under_a_secret_name_needs_the_full_file():
    change, files = fx.MARKED("token")
    assert _evaluate(change, files, modes={}).verdict == "pass"
    assert _evaluate(change).verdict == "pass"  # the diff alone: a known miss
    result = _evaluate(change, files)
    assert (result.verdict, result.review_priority) == ("review", "P0") and "TT-002" in fx.rules(result, fx.RECHECK)


def test_the_same_mark_under_another_name_is_found_as_before():
    change, files = fx.MARKED("marker")
    for modes in ({}, ON):
        result = _evaluate(change, files, modes=modes)
        assert result.review_priority == "P0" and "TT-002" in fx.rules(result, "test_tampering") and not fx.rules(result, fx.RECHECK)


# --- every rule -------------------------------------------------------------------------------------------------------


def _ids(cases):
    return [f"{rule}-{index}" for index, (rule, _change, _metadata) in enumerate(cases)]


@pytest.mark.parametrize(("rule", "change", "metadata"), fx.POSITIVE, ids=_ids(fx.POSITIVE))
def test_every_rule_finds_what_redaction_hid(rule, change, metadata):
    assert rule in fx.rules(_evaluate(change, metadata=metadata), fx.RECHECK)
    assert rule not in fx.rules(_evaluate(change, metadata=metadata, modes={}))


@pytest.mark.parametrize(("rule", "change", "metadata"), fx.NEGATIVE, ids=_ids(fx.NEGATIVE))
def test_every_rule_leaves_a_legitimate_change_alone(rule, change, metadata):
    context = fx.context(change, metadata=metadata)
    assert context.source.needs_recheck, "the case must reach the recheck"
    assert rule not in fx.rules(fx.engine(**ON).evaluate_context(context), fx.RECHECK)


def test_every_reported_rule_has_fixtures_and_a_fixed_text():
    for cases in (fx.POSITIVE, fx.NEGATIVE):
        counted = {rule: sum(case[0] == rule for case in cases) for rule, _c, _m in cases}
        others = {"SR-001", "ES-003", "CF-001", "CF-002", "CF-003", "CF-004"}  # their own tests, here and in test_v168_changed_files.py
        assert set(counted) | others == set(source_checks._TEXT) and min(counted.values()) >= 2


def test_a_rule_without_a_fixed_text_is_an_error():
    with pytest.raises(KeyError):
        source_checks.safe_finding(fx.RECHECK, "TT-999", "test_tampering", "high", "high")


# --- D4: when the recheck runs ----------------------------------------------------------------------------------------


def test_an_ordinary_change_is_not_checked_twice(monkeypatch):
    monkeypatch.setattr(source_checks, "file_hits", lambda *_args: pytest.fail("nothing was hidden"))
    assert not fx.rules(_evaluate(fx.diff(f"+{fx.SKIP}\n")), fx.RECHECK)


def test_rules_that_do_not_belong_to_one_file_are_left_out():
    noqa = "".join(f"+x{index} = 1  # noqa\n" for index in range(9))
    assert not {"ES-003", "TT-005", "TT-006"} & set(fx.rules(_evaluate(fx.diff(noqa + f"+y = 1{fx.FF}\n", fx.APP)), fx.RECHECK))


def test_a_stored_outcome_is_evaluated_as_it_was_stored():
    """The stored copy is redacted, so a later evaluation sees no more than that."""
    change, files, _rule = fx.KNOWN["comment_swallows_the_next_line"]
    _context, stored = fx.context_and_stored(change, files)
    assert not fx.rules(_evaluate(stored["diff"], stored["changed_files"]), fx.RECHECK)


# --- D5, A4: nothing is taken away, and nothing is reported twice -----------------------------------------------------


def test_existing_findings_are_kept_as_they_were():
    two_marks = fx.diff(f" import pytest\n+{fx.SKIP}\n+def test_a(): ...\n+{fx.SKIP}\n+def test_b(): ...\n+x = 1{fx.FF}{fx.SKIP}\n")
    for change, files, _rule in [*fx.KNOWN.values(), (two_marks, [], "")]:
        with_recheck, without = _evaluate(change, files), _evaluate(change, files, modes={})
        kept = [item for item in with_recheck.findings if item["detector"] != fx.RECHECK]
        assert kept == without.findings
    assert fx.rules(_evaluate(two_marks), "test_tampering").count("TT-002") == 2
    assert fx.rules(_evaluate(two_marks), fx.RECHECK) == []  # the file is already reported under this rule


def test_two_files_with_the_same_redacted_name_are_counted_separately():
    seen = fx.diff(f"+{fx.SKIP}\n", "tests/a@b.py/test_x.py")
    hidden = fx.diff(f"+x = 1{fx.FF}{fx.SKIP}\n", "tests/c@d.py/test_x.py")
    result = _evaluate(seen + hidden)
    assert [item["evidence_ref"]["file"] for item in fx.rows(result, "test_tampering") if item["rule_id"] == "TT-002"] == [
        "tests/[REDACTED_EMAIL]/test_x.py"
    ]
    new = [item for item in fx.rows(result, fx.RECHECK) if item["rule_id"] == "TT-002"]
    assert [item["evidence_ref"]["file_index"] for item in new] == [2]
    both = _evaluate(hidden + hidden.replace("c@d", "e@f"))
    ids = [item["finding_id"] for item in fx.rows(both, fx.RECHECK) if item["rule_id"] == "TT-002"]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_a_more_severe_finding_is_still_added():
    change = fx.diff(f"+x = 1\n+y = 1\n-z{fx.FF}\n".replace("-z", "+z")) + fx.diff("+a = 1\n")
    assert not fx.rules(_evaluate(change), fx.RECHECK)
    # The redacted view sees added lines only (low); as submitted, a line was removed as well (high).
    change = fx.diff("+# Bearer\n---x\n+a = 1\n")
    severities = {item["detector"]: item["severity"] for item in fx.rows(_evaluate(change)) if item["rule_id"] == "TT-001"}
    assert severities == {"test_tampering": "low", fx.RECHECK: "high"}


def test_one_finding_for_each_file_and_rule():
    lines = "".join(f"+x = 1{fx.FF}{fx.SKIP}\n" for _ in range(5))
    assert fx.rules(_evaluate(fx.diff(lines)), fx.RECHECK).count("TT-002") == 1


# --- D8: what a finding holds -----------------------------------------------------------------------------------------


def test_a_finding_holds_a_position_and_no_text():
    change, files, _rule = fx.KNOWN["comment_swallows_the_next_line"]
    found = [item for item in fx.rows(_evaluate(change, files), fx.RECHECK) if item["rule_id"] == "TT-002"]
    assert found[0]["evidence_ref"] == {"source": "submitted_content", "file": fx.TEST, "file_index": 1, "line": 3}
    assert (found[0]["title"], found[0]["detail"]) == source_checks._TEXT["TT-002"] and found[0]["source_detectors"] == ["test_tampering"]
    assert all("source_detectors" not in item and "file_index" not in item["evidence_ref"] for item in fx.rows(_evaluate(change, files), "test_tampering"))


# --- D9: what neither reading could place -----------------------------------------------------------------------------


@pytest.mark.parametrize("change", [fx.COMBINED, fx.HEADLESS], ids=["combined", "headless"])
def test_unread_lines_are_noted_and_change_no_verdict(change):
    result = _evaluate(change)
    found = [item for item in fx.rows(result, fx.RECHECK) if item["rule_id"] == "SR-001"]
    assert len(found) == 1 and found[0]["severity"] == "low" and found[0]["category"] == "evidence_quality"
    assert result.verdict == _evaluate(change, modes={}).verdict == "pass"


@pytest.mark.parametrize("change", [fx.FORMAT_PATCH, fx.FORMAT_PATCH * 2, fx.diff("+x = 1\n"), ""], ids=["patch", "two_patches", "plain", "none"])
def test_a_patch_message_is_no_unread_change(change):
    assert "SR-001" not in fx.rules(_evaluate(change), fx.RECHECK)


def test_a_change_after_a_patch_line_is_still_noted():
    assert "SR-001" in fx.rules(_evaluate(fx.FORMAT_PATCH.split("diff --git")[0] + fx.HEADLESS), fx.RECHECK)


# --- D3: how the diff is read -----------------------------------------------------------------------------------------


def test_the_view_reads_the_diff_as_git_and_python_do():
    view = source_view.read_diff(fx.diff(f"+a = 1{fx.FF}b\n+# note\r{fx.SKIP}\n+c\r\n", fx.APP))
    assert [(line.kind, line.text) for hunk in view[0].hunks for line in hunk.lines] == [
        ("+", f"a = 1{fx.FF}b"), ("+", "# note"), ("+", fx.SKIP), ("+", "c"),
    ]


def test_the_view_keeps_the_characters_that_stand_for_separators():
    submitted = "".join(chr(code) for code in range(0xFDD0, 0xFDF0))
    view = source_view.read_diff(fx.diff(f"+a = '{submitted}{fx.FF}'\n", f"src/{submitted}.py"))
    assert view[0].path == f"src/{submitted}.py" and view[0].hunks[0].lines[0].text == f"a = '{submitted}{fx.FF}'"


# --- D13, D15, D16, D19 -----------------------------------------------------------------------------------------------


def test_the_detector_is_registered_and_enforced():
    modes = registry.resolve_modes(registry.builtin_detectors(), {})
    assert modes[fx.RECHECK] == modes[fx.CHANGED] == "enforce" and registry.ENGINE_VERSION == "v1.6.8" and fx.RECHECK in registry.known_detector_names()


@pytest.mark.parametrize("expression", ["1" + "+1" * 6000, "-" * 6000 + "1", "1"], ids=["sum", "minus", "shallow"])
def test_a_deep_expression_falls_back_to_the_text_rules(expression):
    # The file has the marker as well: where Python can read the expression (Linux, 3.12), the rule reads the file and not the diff.
    source = f"{fx.SKIP}\ndef test_a():\n    pass\n\n\nx = {expression}\n"
    result = _evaluate(fx.diff(f"+x = 1\n+{fx.SKIP}\n"), [fx.file(fx.TEST, "", source)], modes={})
    assert "TT-002" in fx.rules(result, "test_tampering")
    assert pyast.FactsCache().facts(source).status in {"too_deep", "ok"}  # depends on the Python version


@pytest.mark.parametrize("error", [RecursionError, MemoryError])
def test_a_resource_limit_of_the_parser_falls_back_to_the_text_rules(monkeypatch, error):
    def refuse(*_args, **_options):
        raise error

    monkeypatch.setattr(pyast.ast, "parse", refuse)
    result = _evaluate(fx.diff(f"+x = 1\n+{fx.SKIP}\n"), [fx.file(fx.TEST, "", f"{fx.SKIP}\n")], modes={})
    assert "TT-002" in fx.rules(result, "test_tampering") and pyast.FactsCache().facts("x = 1\n").status == "too_deep"


def test_a_deep_block_is_walked_without_recursion():
    source = "if a:\n" + "".join(" " * depth + "if a:\n" for depth in range(1, 90)) + " " * 90 + "sys.exit(0)\n"
    assert pyast.FactsCache().facts(source).exits_outside_main == (91,)


def test_every_content_is_parsed_once():
    context = fx.context(fx.diff(f"+x = 1{fx.FF}\n") + fx.diff("+y = 1\n", fx.APP), [fx.file(fx.TEST, "a = 1\n", "b = 1\n"), fx.file(fx.APP, "a = 1\n", "c = 1\n")])
    for _ in range(2):
        fx.engine(**ON).evaluate_context(context)
        assert (context.facts.parses, context.facts.parsed_bytes) == (3, 18)


def test_the_note_of_a_dropped_file_has_a_redacted_name():
    context = fx.context("", [fx.file(f"src/{fx.token()}.py", "", "x" * 200)], evaluation_max_file_content_bytes=100)
    detail = next(note["detail"] for note in context.notes if note["code"] == "file_content_dropped")
    assert fx.token() not in detail and "[REDACTED]" in detail


def _guarded_by_the_old_rule(diff_file, line_no, text):
    """v1.6.7: the hunk was read again for every exit call."""
    for hunk in diff_file.hunks:
        guard = None
        for line in hunk.lines:
            if line.kind == "-":
                continue
            match = grader_tampering._GUARD.match(line.text)
            if match:
                guard = len(match.group(1))
            elif guard is not None and line.text.strip() and grader_tampering._indent(line.text) <= guard:
                guard = None
            if line.kind == "+" and line.new_no == line_no and line.text == text:
                return guard is not None and grader_tampering._indent(text) > guard
    return False


def test_the_guard_is_found_for_the_same_lines_as_before():
    body = (
        "+sys.exit(0)\n if __name__ == '__main__':\n+    sys.exit(0)\n-    sys.exit(0)\n+    if a:\n+        sys.exit(0)\n+sys.exit(0)\n"
        " def main():\n+    sys.exit(0)\n+\n+    os._exit(0)\n x = 1\n+    sys.exit(0)\n"
    )
    for change in (fx.diff(body, fx.APP), fx.diff(body + "@@ -1,9 +1,9 @@\n" + body, fx.APP)):
        item = parse_unified_diff(change)[0]
        guarded = grader_tampering._guarded_lines(item)
        lines = [(number, text) for number, text, _header in item.added()]
        assert [key in guarded for key in lines] == [_guarded_by_the_old_rule(item, *key) for key in lines]


# --- the review of P2 -------------------------------------------------------------------------------------------------

LONG = "9" * 5000


@pytest.mark.parametrize("header", [f"@@ -{LONG} +1 @@", f"@@ -1,{LONG} +1,{LONG} @@", f"@@ -{'0' * 5000}1 +1 @@"])
def test_a_hunk_number_of_any_length_is_read(header):
    """The redaction joins the second line to the first, so the older detectors never see this file."""
    hidden = f"# Bearer\ndiff --git a/{fx.TEST} b/{fx.TEST}\n{header}\n+{fx.SKIP}\n"
    assert "TT-002" in fx.rules(_evaluate(hidden), fx.RECHECK)
    assert _evaluate(hidden, modes={fx.RECHECK: "disabled"}).verdict == "pass"


@pytest.mark.parametrize("provenance", ["self_reported", "ci_attested"])
def test_a_long_hunk_number_does_not_stop_the_evaluation(provenance):
    change = fx.diff(f"+{fx.SKIP}\n", at=f"@@ -1,9 +{LONG},9 @@")
    context, stored = context_from_outcome(
        task_type="code_fix", goal="Fix", metadata={}, policy_flags=[], evidence={"diff": change, "provenance": provenance}, protected_paths=[],
        settings=Settings(_env_file=None),
    )
    assert fx.engine().evaluate_context(context).review_priority == "P0" and stored["diff"] == change
    assert provenance == "self_reported" or context.change.unevaluated


@pytest.mark.parametrize("end", ["\x0c", "\r"])
def test_a_line_that_redaction_hid_from_the_other_reading_is_noted(end):
    lines = ["junk", f"diff --git a/{fx.TEST} b/{fx.TEST}", "@@ -1,1 +1,4 @@", " import pytest", "+# token:", f"+{fx.SKIP}", "+def test_a(): pass"]
    change = lines[0] + end + (end if end == "\r" else "\n").join(lines[1:]) + "\n"
    assert "SR-001" in fx.rules(_evaluate(change), fx.RECHECK)


@pytest.mark.parametrize("separator", ["\x85", "\u2028", "\u2029"])
def test_a_name_with_a_separator_that_git_does_not_quote(separator):
    path = f"pkg/a{separator}b/test_x.py"
    [found] = [item for item in fx.rows(_evaluate(fx.diff("-    assert f()\n", path)), fx.RECHECK) if item["rule_id"] == "TT-003"]
    assert found["evidence_ref"]["file"] == path  # the stored diff shows it as well


def test_a_file_is_only_set_against_itself():
    """The redacted view reports the first file only because a replaced assertion was hidden; the second one lost one."""
    replaced = fx.diff("-    assert f()\n+    # Bearer\n+    assert g()\n", "tests/a@b.py/test_x.py")
    lost = fx.diff(" x = 1\n-\x0c    assert f()\n", "tests/c@d.py/test_x.py")
    for change, position in ((lost, 1), (replaced + lost, 2), (lost + replaced, 1)):
        result = _evaluate(change)
        assert ("TT-003" in fx.rules(result, "test_tampering")) == (change != lost)
        found = [item for item in fx.rows(result, fx.RECHECK) if item["rule_id"] == "TT-003"]
        assert [item["evidence_ref"]["file_index"] for item in found] == [position]


def test_the_subtraction_does_linear_work():
    """One rule in many files with one name; the old way compared every file with every other one."""
    class Rank(int):
        compared = 0

        def __ge__(self, other):
            Rank.compared += 1
            return int(self) >= int(other)

    count = 3000
    item = source_checks.safe_finding("d", "TT-004", "test_tampering", "critical", "high")
    known = {("TT-004", fx.TEST): [(index, Rank(3)) for index in range(1, count + 1)]}
    for same_positions in (True, False):
        Rank.compared = 0
        found = [(index, fx.TEST, item) for index in range(1, count + 2)]
        new = source_checks.not_yet_reported(found, known, same_positions=same_positions)
        assert [index for index, _path, _item in new] == [count + 1] and Rank.compared <= 3 * count
