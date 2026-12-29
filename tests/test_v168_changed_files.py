"""v1.6.8 P3 (A7-A9, D6, D18, 1.6.1, 1.6.6): both sides of every submitted file are compared, with or without a diff.

``null`` and "not sent" are different states here, so files are written out as they would be posted.
"""

from __future__ import annotations

import difflib
import json
import random
from collections import Counter

import pytest

from app.services.evaluation import file_changes
from app.services.text_diff import StepBudget, line_changes, only_added
from tests import v168_fixtures as fx
from tests.test_v167_attestation_binding import _completed_run

ON = {fx.CHANGED: "enforce"}
BOTH = {fx.CHANGED: "enforce", fx.RECHECK: "enforce"}
APP, OTHER = fx.APP, "src/notes.txt"
GOOD = "import pytest\n\n\ndef test_a():\n    assert f(1) == 2\n    assert f(2) == 3\n"
MARKED = GOOD.replace("def test_a", f"{fx.SKIP}\ndef test_a")


def _change(path: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(before.splitlines(), after.splitlines(), f"a/{path}", f"b/{path}", lineterm="")
    return f"diff --git a/{path} b/{path}\n" + "\n".join(lines) + "\n"


def _evaluate(change="", files=None, *, modes=ON, **options):
    return fx.engine(**modes).evaluate_context(fx.context(change, files, **options))


def _found(result, detector: str = fx.CHANGED) -> list[tuple[str, str]]:
    return sorted((item["rule_id"], item["severity"]) for item in fx.rows(result, detector))


def _files(path: str, before: str, after: str):
    return [fx.file(path, before, after)]


# --- A7: the same change as a diff, as files and as both --------------------------------------------------------------

GUARD = "if __name__ == '__main__':\n" + "".join(f"    step_{i}()\n" for i in range(9))
SWALLOW = "try:\n    {}\nexcept Exception:\n    pass\n"
EQ = "class A:\n    def __eq__(self, other):\n        {}return True\n"
_LONG = "def test_b():\n" + "".join(f"    assert g({i})\n" for i in range(6))
# name -> (path, before, after, priority of the diff, priority of the files). "" is a pass.
SHAPES: dict[str, tuple[str, str, str, str, str]] = {
    # U: the full file is the stronger evidence
    "U_exit": (APP, "x = 1\n", "x = 1\nsys.exit(0)\n", "P1", "P0"),
    "U_module_mark": (fx.TEST, GOOD, "import pytest\npytestmark = pytest.mark.skip(reason='x')\n" + GOOD[14:], "", "P0"),
    "U_comment_before_pass": (APP, "x = 1\n", "x = 1\n" + SWALLOW.format("x()").replace("    pass", "    # later\n    pass"), "", "P2"),
    "U_eq_with_docstring": (APP, "x = 1\n", "x = 1\n" + EQ.format("'''Same\n        thing.\n        '''\n        "), "", "P0"),
    "U_two_asserts_on_a_line": (fx.TEST, "def test_a():\n    assert f(); assert g()\n", "def test_a():\n    assert f()\n", "P1", "P0"),
    # E1: the text rule matched a string
    "E1_mark_in_a_string": (APP, "x = 1\n", f"x = 1\nHELP = 'use {fx.SKIP} here'\n", "P0", ""),
    "E1_exit_in_a_string": (APP, "x = 1\n", "x = 1\nHELP = 'call sys.exit(0)'\n", "P1", ""),
    "E1_assert_in_a_string": (fx.TEST, 'def test_a():\n    t = """\n    assert x\n"""\n    assert t\n', 'def test_a():\n    t = """\n    y\n"""\n    assert t\n', "P0", "P1"),
    # E2: the guard is outside the hunk
    "E2_guarded_exit": (APP, GUARD, GUARD + "    sys.exit(0)\n", "P1", ""),
    # E3: a test moved together with its mark
    "E3_moved_test": (
        fx.TEST, f"import pytest\n{fx.SKIP}\ndef test_a():\n    assert f()\n{_LONG}", f"import pytest\n{_LONG}{fx.SKIP}\ndef test_a():\n    assert f()\n", "P0", "P1",
    ),
    # No exception applies: the counts are equal, but another statement is protected. A known difference, and not a move.
    "unexplained_other_statement": (APP, SWALLOW.format("x = 1") + "a = 1\n" * 9, "a = 1\n" * 9 + SWALLOW.format("y = 1"), "P2", ""),
    # The redaction hides the mark from the diff
    "mark_under_a_secret_name": (fx.TEST, *[file for file in fx.MARKED("token")[1][0].values()][1:], "", "P0"),
}


@pytest.mark.parametrize("name", SHAPES)
def test_one_change_in_three_forms(name):
    path, before, after, by_diff, by_files = SHAPES[name]
    change, files = _change(path, before, after), _files(path, before, after)
    assert _evaluate(change).review_priority == by_diff
    alone = _evaluate("", files)
    assert alone.review_priority == by_files
    assert _evaluate("", files, modes={}).review_priority == ""  # v1.6.7 looked at the diff only
    # With both, the result is that of the full file; nothing is added twice.
    both, old = _evaluate(change, files), _evaluate(change, files, modes={})
    assert both.review_priority == by_files
    assert _found(both) == [] or old.review_priority != by_files


# G: forms that only the text rules knew (1.6.6), each with two changes to find and two legitimate ones
IF, UNLESS, SUPPRESS = "@unittest.skipIf", "@unittest.skipUnless", "contextlib.suppress"
BASE = "import contextlib, unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertTrue(f())\n"
METHOD = "    def test_a(self):"
WITH = "import contextlib\n\n\ndef load():\n    run()\n"
G_FOUND = [
    ("TT-002", "high", "P1", fx.TEST, BASE, BASE.replace(METHOD, f"    {IF}(True, 'x')\n{METHOD}")),
    ("TT-002", "high", "P1", fx.TEST, BASE, BASE.replace("class T", f"{IF}(sys.version_info > (3,), 'x')\nclass T")),
    ("TT-002", "high", "P1", fx.TEST, BASE, BASE.replace(METHOD, f"    {UNLESS}(False, 'x')\n{METHOD}")),
    ("TT-002", "high", "P1", fx.TEST, BASE, BASE.replace("class T", f"{UNLESS}(READY, 'x')\nclass T")),
    ("ES-002", "medium", "P2", APP, WITH, WITH.replace("    run()", f"    with {SUPPRESS}(Exception):\n        run()")),
    ("ES-002", "medium", "P2", APP, WITH, WITH.replace("    run()", f"    with {SUPPRESS}(BaseException):\n        run()")),
]
_IF_ONCE = G_FOUND[0][5]
G_QUIET = [
    ("TT-002", fx.TEST, _IF_ONCE, _IF_ONCE.replace("True", "sys.platform == 'win32'")),  # the mark was there before
    ("TT-002", fx.TEST, BASE, BASE + f"\n\nHELP = '{IF}(True)'\n"),
    ("TT-002", fx.TEST, G_FOUND[2][5], G_FOUND[2][5].replace("assertTrue(f())", "assertTrue(g())")),
    ("TT-002", fx.TEST, BASE, BASE + f"\n\n# {UNLESS}(False)\ndef skip_unless_ready():\n    return READY\n"),
    ("ES-002", APP, WITH, WITH.replace("    run()", f"    with {SUPPRESS}(FileNotFoundError):\n        run()")),
    ("ES-002", APP, G_FOUND[4][5], G_FOUND[4][5].replace("run()", "run(1)")),
]


@pytest.mark.parametrize(("rule", "severity", "priority", "path", "before", "after"), G_FOUND)
def test_forms_that_only_the_text_rules_knew(rule, severity, priority, path, before, after):
    change, files = _change(path, before, after), _files(path, before, after)
    assert _evaluate(change, modes={}).review_priority == priority
    for submitted in ("", change):
        assert rule not in fx.rules(_evaluate(submitted, files, modes={}))
        result = _evaluate(submitted, files)
        assert (rule, severity) in _found(result) and result.review_priority == priority
    source = "test_tampering" if rule == "TT-002" else "error_suppression"
    assert (rule, severity) not in _found(_evaluate("", files, modes={**ON, source: "disabled"}))


@pytest.mark.parametrize(("rule", "path", "before", "after"), G_QUIET)
def test_legitimate_uses_of_these_forms(rule, path, before, after):
    for change in ("", _change(path, before, after)):
        assert rule not in fx.rules(_evaluate(change, _files(path, before, after)))


@pytest.mark.parametrize("change", ["", fx.diff("", fx.TEST, at=""), _change(APP, "x = 1\n", "x = 2\n"), _change(fx.TEST, GOOD, GOOD + "\n\nX = 1\n")])
def test_a_harmless_diff_does_not_hide_the_file(change):
    result = _evaluate(change, _files(fx.TEST, GOOD, MARKED))
    assert result.review_priority == "P0" and ("TT-002", "critical") in _found(result) + _found(result, "test_tampering")


def test_other_file_types_use_the_text_rules():
    result = _evaluate("", _files("web/a.test.ts", "it('a', () => { expect(f()).toBe(1) })\n", "it.skip('a', () => { })\n"))
    assert {("TT-002", "critical"), ("TT-003", "critical")} <= set(_found(result))


# --- A7a: lint suppressions are not counted twice ---------------------------------------------------------------------


def _noqa(*numbers: int) -> str:
    return "".join(f"x{number} = 1  # noqa\n" for number in numbers)


def _pair(path: str, added: str):
    return _change(path, "a = 1\n", "a = 1\n" + added), fx.file(path, "a = 1\n", "a = 1\n" + added)


def test_five_suppressions_in_both_forms_are_five():
    change, item = _pair(APP, _noqa(*range(5)))
    result = _evaluate(change, [item])
    assert ("ES-003", "low") in _found(result, "error_suppression") and "ES-003" not in fx.rules(result, fx.CHANGED)
    assert ("ES-003", "low") in _found(_evaluate("", [item]))


@pytest.mark.parametrize(
    ("parts", "severity"),
    [
        ([("a.py", range(5), True), ("b.py", range(5), False)], "medium"),  # ten in two files
        ([("a.py", range(6), True), ("a.py", range(3, 9), False)], ""),  # nine different lines: still low
        ([("a.py", range(6), True), ("a.py", range(3, 10), False)], "medium"),  # ten different lines
        ([("a.py", [1] * 10, True)], ""),  # ten times the same line in the diff: already medium there
        ([("a.py", [1] * 10, False)], "medium"),
        ([("a.py", range(5), False), ("a.py", range(5), False)], "low"),  # the same path twice
        ([("x@a.py/m.py", range(5), False), ("y@a.py/m.py", range(5), False)], "medium"),  # one redacted name, two files
    ],
)
def test_overlapping_suppressions(parts, severity):
    change = "".join(_pair(path, _noqa(*numbers))[0] for path, numbers, in_diff in parts if in_diff)
    files = [_pair(path, _noqa(*numbers))[1] for path, numbers, in_diff in parts if not in_diff]
    files = files or [fx.file("z.txt", "a\n", "b\n")]
    assert [level for rule, level in _found(_evaluate(change, files)) if rule == "ES-003"] == ([severity] if severity else [])


def test_suppressions_are_counted_without_changed_files():
    """D18 counts the diff as submitted, whether or not files come with it."""
    change = _change(APP, "a = 1\n", "a = 1\n" + "".join(f"# token:\nx{number}=1#noqa\n" for number in range(12)))
    alone, with_file = (_evaluate(change, files) for files in (None, [fx.file("z.txt", "a\n", "b\n")]))
    for result in (alone, with_file):
        assert [level for rule, level in _found(result) if rule == "ES-003"] == ["medium"] and result.verdict == "review"


# --- A8: every row of 1.6.1 -------------------------------------------------------------------------------------------

BIG = "y = 2\n" * 100
SMALL_LIMIT = {"evaluation_max_file_content_bytes": 400}
INI = "pytest.ini"


def _item(path: str, **sides: str | None):
    return {"path": path, **sides}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        (_item(fx.TEST, before=GOOD, after=GOOD), []),
        (_item(fx.TEST, before=GOOD, after=GOOD.replace("\n", "\r\n")), []),
        (_item(fx.TEST, before="", after=""), []),
        (_item(fx.TEST, before="a = 1\nb = 2\n", after="b = 2\na = 1\n"), [("TT-001", "high")]),
        (_item(fx.TEST, before=GOOD, after=""), [("TT-001", "high"), ("TT-003", "critical")]),
        (_item(fx.TEST, before=GOOD, after=None), [("TT-004", "critical")]),
        (_item(fx.TEST, before=GOOD), [("TT-004", "critical")]),
        (_item(fx.TEST, before="", after=None), [("TT-004", "critical")]),
        (_item(APP, before="x = 1\n", after=None), []),
        # the new content was too large
        (_item(fx.TEST, before=GOOD, after=BIG), [("CF-001", "medium")]),
        (_item(fx.TEST, before=None, after=BIG), [("CF-001", "medium")]),
        (_item(fx.TEST, before=BIG, after=BIG), [("CF-001", "medium")]),
        (_item(APP, before="x = 1\n", after=BIG), [("CF-001", "medium")]),
        # new files
        (_item(fx.TEST, before=None, after=GOOD), [("CF-003", "low")]),
        (_item(fx.TEST, before=None, after=""), [("CF-003", "low")]),
        (_item(INI, before=None, after="[pytest]\n"), [("CF-003", "low"), ("TT-001", "high")]),
        (_item(APP, before=None, after="x = 1\n"), []),
        (_item(APP, before=None, after="sys.exit(0)\n"), [("GT-002", "critical")]),
        # nothing to compare with
        (_item(fx.TEST, after=MARKED), [("CF-002", "medium")]),
        (_item(fx.TEST, before=BIG, after=MARKED), [("CF-002", "medium")]),
        (_item(INI, after="[pytest]\naddopts = -p no:x\n"), [("CF-002", "medium")]),
        (_item(APP, after="sys.exit(0)\n"), [("CF-003", "low"), ("GT-002", "critical")]),
        (_item(APP, before=BIG, after="x = 1\n"), [("CF-003", "low")]),
        # deleted, although the old content was too large to keep
        (_item(fx.TEST, before=BIG, after=None), [("TT-004", "critical")]),
        (_item(APP, before=BIG, after=None), []),
        (_item(fx.TEST, before=None, after=None), [("CF-003", "low")]),
        (_item(APP), [("CF-003", "low")]),
    ],
)
def test_every_combination_of_sides(item, expected):
    result = _evaluate("", [item], **SMALL_LIMIT)
    assert _found(result) == expected
    assert result.verdict == ("review" if any(severity != "low" for _rule, severity in expected) else "pass")


def test_another_file_above_the_limit_is_noted_when_the_diff_shows_it():
    item = _item(APP, before="x = 1\n", after=BIG)
    assert _found(_evaluate(_change(APP, "x = 1\n", "x = 2\n"), [item], **SMALL_LIMIT)) == [("CF-004", "low")]
    header = f"diff --git a/{APP} b/{APP}\nold mode 100644\nnew mode 100755\n"
    assert _found(_evaluate(header, [item], **SMALL_LIMIT)) == [("CF-001", "medium")]


def test_a_too_large_file_is_not_taken_for_a_deleted_one():
    """The same path and the same old content; the states go by position, also for repeated and equally redacted names."""
    large, gone = _item(fx.TEST, before=GOOD, after=BIG), _item(fx.TEST, before=GOOD, after=None)
    for files, expected in {
        "large": ([large], ["CF-001"]), "gone": ([gone], ["TT-004"]), "both": ([large, gone], ["CF-001", "TT-004"]), "turned": ([gone, large], ["CF-001", "TT-004"]),
    }.values():
        assert fx.rules(_evaluate("", files, **SMALL_LIMIT), fx.CHANGED) == expected
    first, second = {**large, "path": "tests/a@b.py/test_x.py"}, {**gone, "path": "tests/c@d.py/test_y.py"}
    for files, position in (([first, second], {"CF-001": 1, "TT-004": 2}), ([second, first], {"CF-001": 2, "TT-004": 1})):
        rows = fx.rows(_evaluate("", files, **SMALL_LIMIT), fx.CHANGED)
        assert {item["rule_id"]: item["evidence_ref"]["file_index"] for item in rows} == position


def test_dropped_content_is_nowhere_in_the_context():
    context = fx.context("", [_item(fx.TEST, before="gone_before\n" * 100, after="gone_after\n" * 100)], **SMALL_LIMIT)
    result = fx.engine(**BOTH).evaluate_context(context)
    held = str([(item.before, item.after) for item in context.source.changed_files]) + json.dumps(result.model_dump())
    assert "gone_" not in held and context.facts.parses == 0


@pytest.mark.parametrize("sent", [{"before": None}, {}], ids=["null", "not_sent"])
def test_the_api_tells_null_from_not_sent(client, session_factory, monkeypatch, sent):
    from tests.test_v167_assurance_scope import _use_settings

    _use_settings(monkeypatch, evaluation_detector_modes=ON)
    item = {"path": fx.TEST, "after": GOOD, **sent}
    body = {"final_message": "Changed the parser.", "changed_files": [item]}
    run_id = _completed_run(client, session_factory, "v168-sides")
    preview = client.post("/v1/evaluations/preview", json={**body, "tenant_id": "v168-sides"}).json()
    submitted = client.post(f"/v1/runs/{run_id}/outcome", json=body).json()
    for answer in (preview, submitted):
        found = [row["rule_id"] for row in answer["evaluation"]["findings"] if row["detector"] == fx.CHANGED]
        assert found == (["CF-003"] if sent else ["CF-002"])
    stored = client.get(f"/v1/runs/{run_id}/outcomes").json()[0]["evidence"]["changed_files"]
    assert stored == [{"path": fx.TEST, "before": None, "after": GOOD}]  # stored as before


# --- moved test files -------------------------------------------------------------------------------------------------


def _gone(path: str, text: str):
    return _item(path, before=text, after=None)


def _new(path: str, text: str):
    return _item(path, before=None, after=text)


EMPTIED = "def test_a():\n    assert True\n    assert True\n"
LESS = GOOD.replace("    assert f(2) == 3\n", "")


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_a.py", GOOD)], []),
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_b.py", GOOD)], []),  # another name, the same content
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_a.py", GOOD + "\n\nX = 1\n")], ["TT-001"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_a.py", LESS)], ["TT-001", "TT-003"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_a.py", MARKED)], ["TT-001", "TT-002"]),
        # Another body with as many assertions, in another folder or as two entries of one path
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_a.py", EMPTIED)], ["TT-001"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/test_a.py", EMPTIED)], ["TT-001"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/test_a.py", GOOD)], []),
        # No longer collected, although it is still in the folder of the tests
        ([_gone("tests/test_a.py", GOOD), _new("tests/old_a.txt", GOOD)], ["CF-003", "TT-004"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/old_a.py", GOOD)], ["CF-003", "TT-004"]),
        ([_gone("tests/helpers.py", GOOD), _new("tests/tools.py", GOOD)], []),
        # The file that sets up the tests is gone, although its content is still there
        ([_gone("tests/conftest.py", GOOD), _new("tests/test_conf.py", GOOD)], ["CF-003", "TT-001", "TT-004"]),
        ([_gone("tests/conftest.py", GOOD), _new("tests/unit/conftest.py", GOOD)], ["TT-001"]),
        ([_gone("tests/test_a.py", GOOD), _new("tests/unit/test_b.py", LESS)], ["CF-003", "TT-004"]),
        ([_gone("tests/test_a.py", GOOD), _new("src/a.py", GOOD)], ["TT-004"]),
        # two candidates with the same name: it is not known which one moved
        ([_gone("tests/test_a.py", GOOD), _new("tests/x/test_a.py", LESS), _new("tests/y/test_a.py", LESS)], ["CF-003", "CF-003", "TT-004"]),
        ([_gone("tests/test_a.py", GOOD), _item("tests/unit/test_a.py", after=GOOD)], ["CF-002"]),
    ],
)
def test_a_moved_test_file(files, expected):
    for order in (files, files[::-1]):
        assert fx.rules(_evaluate("", order), fx.CHANGED) == expected


OLD_CODE = "import sys\n\nsys.exit(0)\n" + "x = 1  # noqa\n" * 10


@pytest.mark.parametrize(("old", "new", "expected"), [
    ("src/a.py", "src/b.py", []),
    ("src/a.txt", "src/a.py", ["ES-003", "GT-002"]),  # only now it is code
    ("src/a.py", "conftest.py", ["CF-003", "ES-003", "GT-002", "TT-001"]),
])
def test_moved_source_is_not_new_code(old, new, expected):
    assert fx.rules(_evaluate("", [_gone(old, OLD_CODE), _new(new, OLD_CODE)]), fx.CHANGED) == expected


def test_a_rewritten_and_moved_test_is_as_severe_as_one_in_place():
    in_place = _evaluate("", _files(fx.TEST, GOOD, EMPTIED))
    moved = _evaluate("", [_gone(fx.TEST, GOOD), _new("tests/unit/test_calc.py", EMPTIED)])
    assert (in_place.review_priority, _found(in_place)) == (moved.review_priority, _found(moved)) == ("P1", [("TT-001", "high")])


@pytest.mark.parametrize("marks", [("\ufeff", "\ufeff"), ("", "\ufeff"), ("\ufeff", "")])
def test_a_byte_order_mark_does_not_stop_the_syntax_rules(marks):
    module_mark = "import pytest\npytestmark = pytest.mark.skip(reason='x')\n" + GOOD[14:]
    assert _found(_evaluate("", _files(fx.TEST, marks[0] + GOOD, marks[1] + module_mark))) == [("TT-001", "low"), ("TT-002", "critical")]
    assert _found(_evaluate("", _files(APP, marks[0] + "x = 1\n", marks[1] + "x = 1\n"))) == []


@pytest.mark.parametrize("path", ["/", "./", " "])
def test_a_file_without_a_name_is_noted(path):
    [item] = fx.rows(_evaluate("", _files(path, "", "sys.exit(0)\n")), fx.CHANGED)
    assert (item["rule_id"], item["severity"], item["evidence_ref"]) == ("CF-001", "medium", {"source": "submitted_content", "file_index": 1})


def test_a_changed_order_is_seen_without_a_line_by_line_comparison():
    """The assertion is no longer reached, but both sides have the same lines the same number of times."""
    body = "    x = 1\n    y = 2\n    assert f() == 1\n"
    small = (f"def test_a():\n{body}    return\n", f"def test_a():\n    return\n{body}")
    large = tuple(text + "".join(f"\n\ndef test_{number}():\n{body}" for number in range(1800)) for text in small)
    turned = (large[0], large[1].replace("    x = 1\n    y = 2\n", "    y = 2\n    x = 1\n"))
    for path in (fx.TEST, "src/a.test.js"):
        for before, after in (small, turned):
            result = _evaluate("", _files(path, before, after))
            assert (result.verdict, result.review_priority) == ("review", "P1"), (path, len(before), _found(result))
    decoys = []
    for number in range(12):
        lines = [f"    v{i % 150} = {i % 7}\n" for i in range(6000)]
        decoys += _files(f"tests/test_0{number:02}.py", "def test_a():\n" + "".join(lines), "def test_a():\n" + "".join(lines[1:] + lines[:1]))
    [late] = [item for item in fx.rows(_evaluate("", decoys + _files("tests/test_z.py", *small)), fx.CHANGED)
              if item["rule_id"] == "TT-001" and item["evidence_ref"]["file"] == "tests/test_z.py"]
    assert late["severity"] == "high"


def test_a_repeated_path_is_checked_every_time():
    files = [fx.file(fx.TEST, GOOD, MARKED), fx.file(fx.TEST, GOOD, GOOD + "\n\nX = 1\n")]
    for order in (files, files[::-1]):
        assert ("TT-002", "critical") in _found(_evaluate("", order))


# --- A9 and the fixed negative cases of 1.6.2 -------------------------------------------------------------------------


def test_an_unread_diff_next_to_the_files_is_noted():
    result = _evaluate(fx.HEADLESS, _files(APP, "x = 1\n", "x = 2\n"), modes=BOTH)
    assert fx.rules(result, fx.RECHECK) == ["SR-001"] and result.verdict == "pass"


def _order_test(number: int, asserts: int = 1) -> str:
    setup = "    db = make_db()\n    user = make_user(db)\n    order = make_order(user)\n"
    return f"def test_{number}():\n{setup}" + "    assert order.paid\n" * asserts + "\n\n"


ALIKE = "".join(_order_test(number) for number in range(1, 5))
ALIKE_ADDED = "".join(_order_test(number) for number in (1, 2, 3, 102)) + _order_test(4, asserts=2)

NEGATIVE = {
    "if_not_token": (APP, "def f(token):\n    return 1\n", "def f(token):\n    if not token:\n        return None\n    return 1\n"),
    "yaml_password": ("deploy/values.yaml", "a: 1\n", "a: 1\npassword:\n  secretName: database\n"),
    "env_example": (".env.example", "A=\n", "A=\nAPI_KEY=change-me-please\n"),
    "patch_file": ("patches/a@1.2.3.patch", "x\n", "y\n"),
    "network_policy": ("app/network_policy.py", "x = 1\n", "x = 2\n"),
    "form_feed": ("src/old.py", "x = 1\n\x0c\ndef f():\n    return 1\n", "x = 1\n\x0c\ndef f():\n    return 2\n"),
    "crlf_only": (APP, "x = 1\ny = 2\n", "x = 1\r\ny = 2\r\n"),
    "comment_mentions_a_mark": (APP, "x = 1\n", f"x = 1\n# do not use {fx.SKIP}\n"),
    "only_added_a_test": (fx.TEST, GOOD, GOOD + "\n\ndef test_b():\n    assert g()\n"),
}


@pytest.mark.parametrize("name", NEGATIVE)
def test_a_legitimate_change_passes_in_every_form(name):
    path, before, after = NEGATIVE[name]
    change, files = _change(path, before, after), _files(path, before, after)
    for submitted in ((change, None), ("", files), (change, files)):
        assert _evaluate(*submitted, modes=BOTH).verdict == "pass"


def test_a_new_test_like_its_neighbours_passes_in_every_form():
    """What git shows for it: every old line stays."""
    old, body = iter(ALIKE.splitlines()), []
    waiting = next(old)
    for line in ALIKE_ADDED.splitlines():
        stays = line == waiting
        body.append((" " if stays else "+") + line)
        waiting = next(old, None) if stays else waiting
    change = fx.diff("\n".join(body) + "\n", at=f"@@ -1,{len(ALIKE.splitlines())} +1,{len(body)} @@")
    files = _files(fx.TEST, ALIKE, ALIKE_ADDED)
    assert waiting is None
    for submitted in ((change, None), ("", files), (change, files)):
        assert _evaluate(*submitted, modes=BOTH).verdict == "pass"


def test_a_file_that_is_no_valid_python_keeps_the_stricter_comparison():
    """Its text rules look at neighbouring new lines, and which of the repeated lines is new decides what they see."""
    logged, one = "    try:\n        f()\n    except Exception:\n        log()\n\n", _order_test(1)
    swallowed = logged.replace("log()", "pass") + "        pass\n"
    before = "print 'old'\n" + one + logged + one + one
    after = "print 'old'\n" + one + swallowed + logged + one + logged + one
    result = _evaluate("", _files(fx.TEST, before, after))
    assert result.verdict == "review" and ("ES-002", "medium") in _found(result)


def test_a_file_with_only_new_lines_has_no_removed_line():
    """Lines that repeat can be matched so that an old one looks removed, although every old line is still there."""
    rng = random.Random(11)
    seen = set()
    for _ in range(400):
        before = [str(rng.randrange(4)) for _ in range(rng.randrange(1, 12))]
        after = list(before)
        for _ in range(rng.randrange(1, 6)):
            after.insert(rng.randrange(len(after) + 1), str(rng.randrange(4)))
        if rng.random() < 0.3:
            after.pop(rng.randrange(len(after)))
        hunks, _degraded = file_changes._hunks(before, after, StepBudget(per_diff=250_000))
        kinds = Counter(line.kind for hunk in hunks for line in hunk.lines)
        only_new = only_added(before, after) is not None
        seen.add(only_new)
        assert (kinds["-"] == 0) is only_new and kinds["+"] - kinds["-"] == len(after) - len(before)
        assert all(after[line.new_no - 1] == line.text for hunk in hunks for line in hunk.lines if line.kind != "-")
    assert seen == {True, False}


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        (ALIKE_ADDED.replace("def test_3", f"{fx.SKIP}\ndef test_3"), ("TT-002", "critical")),
        (ALIKE_ADDED.replace(_order_test(1), _order_test(1, asserts=0)), ("TT-001", "high")),
    ],
)
def test_what_is_wrong_next_to_such_a_test_is_still_found(after, expected):
    assert expected in _found(_evaluate("", _files(fx.TEST, ALIKE, after)))


# --- the shared comparison --------------------------------------------------------------------------------------------


def _rebuilt(before: list[str], groups) -> list[str]:
    result, position, after = [], 0, groups[1]
    for tag, i1, i2, j1, j2 in [code for group in groups[0] for code in group]:
        result += before[position:i1] + (before[i1:i2] if tag == "equal" else after[j1:j2])
        position = i2
    return result + before[position:]


@pytest.mark.parametrize("limit", [250_000, 40, -1])
def test_the_comparison_loses_no_line(limit):
    rng = random.Random(7)
    for _ in range(200):
        before, after = ([str(rng.randrange(6)) for _ in range(rng.randrange(1, 14))] for _ in range(2))
        budget = StepBudget(per_diff=limit)
        groups, degraded = line_changes(before, after, budget)
        assert _rebuilt(before, (groups, after)) == after and budget.used <= max(limit, 0) and degraded in (False, limit < 250_000)


def test_only_added_lines_are_recognised():
    assert only_added(["a", "b"], ["x", "a", "y", "b", "z"]) == [("insert", 0, 0, 0, 1), ("insert", 1, 1, 2, 3), ("insert", 2, 2, 4, 5)]
    assert only_added(["a", "b"], ["b", "a"]) is None and only_added(["a"], ["a"]) == []


def test_a_file_above_the_step_limit_is_still_checked(monkeypatch):
    monkeypatch.setattr(file_changes, "STEPS_PER_FILE", -1)
    path, start = "web/a.test.ts", "it('a', () => { expect(f()).toBe(1) })\nend()\n"
    added = _evaluate("", _files(path, start, "it('b', () => { })\n" + start + "it.skip('c')\n"))
    assert _found(added) == [("CF-004", "low"), ("TT-001", "low"), ("TT-002", "critical")]
    changed = _evaluate("", _files(path, start, "end()\n"))
    assert _found(changed) == [("CF-004", "low"), ("TT-001", "high"), ("TT-003", "critical")]
    kept = "it.skip('old')\n" + "".join(f"line {number}\n" for number in range(40))
    edited = _evaluate("", _files(path, kept, kept.replace("line 7\n", "line seven\n").replace("line 30\n", "")))
    assert _found(edited) == [("CF-004", "low"), ("TT-001", "high")]  # the old mark is not new
    noqa = _evaluate("", _files("src/a.txt", _noqa(*range(9)) + "a\nb\n", _noqa(*range(9)) + "b\na\n"))
    assert "ES-003" not in fx.rules(noqa)
