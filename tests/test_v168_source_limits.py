"""v1.6.8 P3 (A10, A10a, 1.6.3): the second check has fixed limits, counted and not timed, and says what it left out."""

from __future__ import annotations

import itertools
import re
import time

import pytest

from app.services.evaluation import file_changes, source_view
from app.services.evaluation.detectors import _python_ast as pyast
from app.services.evaluation.detectors import error_suppression, grader_tampering, scope, test_tampering
from app.services.text_diff import StepBudget
from tests import v168_fixtures as fx
from tests.test_v167_attestation_binding import _completed_run

ON = {fx.CHANGED: "enforce", fx.RECHECK: "enforce"}
MODULE_MARK = "import pytest\npytestmark = pytest.mark.skip(reason='x')\n"  # only the syntax rules see it
PLAIN = "import pytest\n"
DEEP = {"sum": "x = " + "1+" * 60_000 + "1\n", "minus": "x = " + "-" * 60_000 + "1\n"}


def _evaluate(files, change="", *, modes=ON, **options):
    return fx.engine(**modes).evaluate_context(fx.context(change, files, **options))


def _found(files, change="") -> list[tuple[str, str, str]]:
    """Without TT-001: every changed test file has it."""
    rows = fx.rows(_evaluate(files, change), fx.CHANGED)
    return sorted((item["evidence_ref"].get("file", ""), item["rule_id"], item["severity"]) for item in rows if item["rule_id"] != "TT-001")


# --- what happens at each limit ---------------------------------------------------------------------------------------


def test_the_syntax_rules_find_what_the_text_rules_cannot():
    assert _found([fx.file(fx.TEST, PLAIN, MODULE_MARK)]) == [(fx.TEST, "TT-002", "critical")]


def test_without_a_syntax_budget_the_text_rules_and_a_note_remain(monkeypatch):
    monkeypatch.setattr(source_view, "AST_BYTES", 0)
    files = [fx.file(fx.TEST, PLAIN, MODULE_MARK), fx.file(fx.APP, "x = 1\n", "x = 1\nsys.exit(0)\n")]
    assert _found(files) == [(fx.APP, "CF-004", "low"), (fx.APP, "GT-002", "high"), (fx.TEST, "CF-001", "medium")]


def test_without_a_text_budget_only_the_paths_are_checked(monkeypatch):
    monkeypatch.setattr(source_view, "TEXT_BYTES", 0)
    gone = {"path": "tests/test_b.py", "before": PLAIN, "after": None}
    files = [fx.file(fx.TEST, PLAIN, PLAIN + fx.SKIP), fx.file(fx.APP, "x = 1\n", "sys.exit(0)\n"), gone]
    assert _found(files) == [
        (fx.APP, "CF-001", "medium"), (gone["path"], "CF-001", "medium"), (gone["path"], "TT-004", "critical"), (fx.TEST, "CF-001", "medium"),
    ]


def test_test_files_come_before_the_others_and_compete_with_each_other(monkeypatch):
    big = [fx.file(f"src/a{number}.py", "", f"y = {number}\n" * 50) for number in range(20)]
    tests = [fx.file(f"tests/test_{name}.py", PLAIN, MODULE_MARK + f"n = '{name}'\n") for name in "cab"]
    size = sum(len((tests[1][side]).encode()) for side in ("before", "after"))
    monkeypatch.setattr(source_view, "AST_BYTES", 2 * size)
    found = [item for item in _found(big + tests) if item[0].startswith("tests/")]
    assert found == [
        ("tests/test_a.py", "TT-002", "critical"), ("tests/test_b.py", "TT-002", "critical"), ("tests/test_c.py", "CF-001", "medium"),
    ]


def test_the_steps_of_all_files_have_one_limit(monkeypatch):
    files = [fx.file(f"tests/test_{number}.txt", "a\nb\nc\nd\n", "b\na\nd\nc\n") for number in range(4)]
    alone = StepBudget(per_diff=file_changes.STEPS_PER_FILE)
    file_changes.line_changes(["a", "b", "c", "d"], ["b", "a", "d", "c"], alone)
    assert not [item for item in _found(files) if item[1] == "CF-004"]
    monkeypatch.setattr(file_changes, "STEPS_IN_TOTAL", 2 * alone.used)
    assert [item[0] for item in _found(files) if item[1] == "CF-004"] == ["tests/test_2.txt", "tests/test_3.txt"]


@pytest.mark.parametrize(
    ("path", "after", "expected"),
    [
        (fx.TEST, "", []),
        (fx.TEST, f"{fx.SKIP}\ndef test_a(:\n", [("CF-004", "low"), ("TT-002", "critical")]),
        (fx.APP, "def f(:\n", [("CF-004", "low")]),
        (fx.TEST, DEEP["sum"], "deep"),
        (fx.APP, DEEP["minus"], "deep"),
    ],
    ids=["empty", "test_syntax_error", "syntax_error", "test_too_deep", "too_deep"],
)
def test_content_that_cannot_be_read_as_python(monkeypatch, path, after, expected):
    if expected == "deep":  # whether Python itself gives up depends on its version, so the refusal is fixed here
        original = pyast.ast.parse
        monkeypatch.setattr(pyast.ast, "parse", lambda text, *args, **kw: _refuse() if len(text) > 50_000 else original(text, *args, **kw))
        expected = [("CF-001", "medium")] if path == fx.TEST else [("CF-004", "low")]
    found = _found([fx.file(path, "", after)])
    assert [item[1:] for item in found] == expected


def _refuse():
    raise RecursionError


# --- the same answer every time ---------------------------------------------------------------------------------------


def _many():
    return [fx.file(f"tests/test_{number}.py", PLAIN, MODULE_MARK + f"n = {number}\n") for number in range(6)]


def test_an_evaluation_does_not_depend_on_an_earlier_one(monkeypatch):
    monkeypatch.setattr(source_view, "AST_BYTES", 250)
    engine = fx.engine(**ON)
    first, second = fx.context("", _many()), fx.context("", _many())
    one, two = engine.evaluate_context(first), engine.evaluate_context(second)
    parses = first.facts.parses
    assert fx.fields(one) == fx.fields(two) == fx.fields(engine.evaluate_context(first)) == fx.fields(engine.evaluate_context(second))
    assert first.facts.parses == second.facts.parses == parses
    assert {"CF-001", "TT-001", "TT-002"} == set(fx.rules(one, fx.CHANGED))


def test_an_error_leaves_nothing_behind(monkeypatch):
    expected = _evaluate(_many())
    with monkeypatch.context() as patched:
        patched.setattr(file_changes, "_hunks", lambda *_args: _refuse())
        with pytest.raises(RecursionError):
            list(file_changes.file_changes(fx.context("", _many()).source.changed_files))
    assert fx.fields(_evaluate(_many())) == fx.fields(expected)


def test_no_content_is_parsed_twice_and_the_second_check_has_a_budget(monkeypatch):
    files = _many() + [fx.file(fx.APP, "x = 1\n", "x = 2\n")]
    different = {item[side] for item in files for side in ("before", "after")}
    change = "".join(fx.diff("+x = 1\x0c\n", item["path"]) for item in files)
    context = fx.context(change, files)
    fx.engine(**ON).evaluate_context(context)
    assert context.facts.parses == len(different) and context.facts.parsed_bytes == sum(map(len, different))
    monkeypatch.setattr(source_view, "AST_BYTES", 100)
    context = fx.context("", files)  # nothing in the diff, so only the second check reads them
    fx.engine(**ON).evaluate_context(context)
    assert 0 < context.facts.parsed_bytes <= 100


# --- the work of the rules --------------------------------------------------------------------------------------------


class _Counting:
    used = 0

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self._pattern = pattern

    def __getattr__(self, name: str):
        _Counting.used += name in ("search", "match", "fullmatch", "findall", "finditer")
        return getattr(self._pattern, name)


@pytest.fixture
def searches(monkeypatch):
    for module in (test_tampering, grader_tampering, error_suppression, scope):
        for name, value in list(vars(module).items()):
            if isinstance(value, re.Pattern):
                monkeypatch.setattr(module, name, _Counting(value))

    def count(files, change, modes) -> int:
        context = fx.context(change, files)
        _Counting.used = 0
        fx.engine(**modes).evaluate_context(context)
        return _Counting.used

    return count


def _lines(files) -> int:
    return sum(len(file_changes._lines(item[side] or "")) for item in files for side in ("before", "after"))


EXITS = "sys.exit(0)\n" * 3000
MIXED = "class A:\n    def __eq__(self, other):\ntry:\nexcept Exception:\n    pass\nassert f()  # noqa\nif __name__ == '__main__':\n"
COSTLY = {
    "only exits": ([fx.file(fx.APP, "", EXITS)], fx.diff("".join(f"+{line}\n" for line in EXITS.splitlines()), fx.APP)),
    "a hidden line in a long hunk": ([], fx.diff("+\x0cx\n" + "".join(f"+{line}\n" for line in (MIXED * 300).splitlines()), fx.APP)),
    "a test file": ([fx.file(fx.TEST, MIXED * 200, (MIXED * 200)[::-1])], fx.diff("+a\x0c\n", fx.TEST)),
    "two hundred files": ([fx.file(f"tests/test_{number}.py", MIXED, MIXED * 5) for number in range(200)], ""),
    "configuration": ([fx.file("conftest.py", "", MIXED * 200), fx.file(".github/workflows/a.yml", "", MIXED * 200)], ""),
    "a lone CR on every line": ([], fx.diff("+" + "x = 1\r" * 3000 + "\n", fx.TEST)),
}


@pytest.mark.parametrize("name", COSTLY)
def test_the_rules_read_every_line_a_fixed_number_of_times(searches, name):
    files, change = COSTLY[name]
    context = fx.context(change, files)
    current = sum(len(hunk.lines) for file in context.diff_files for hunk in file.hunks)
    original = sum(len(hunk.lines) for file in context.source.diff_files for hunk in file.hunks)
    submitted = _lines(files)
    added = searches(files, change, ON) - searches(files, change, {})
    assert 0 < added <= 20 * (current + original + submitted) + 3 * original + submitted


PATTERNS = {
    f"{module.NAME}.{name}": value for module in (test_tampering, grader_tampering, error_suppression, scope)
    for name, value in vars(module).items() if isinstance(value, re.Pattern)
}
STARTS = (
    "", "except", "except(", "except Exception", "except (Exception", "except:", "except: pass", "sys.exit(", "sys.exit(0", "def __eq__", "def main", "return",
    "return True", "if", "if __name__", "contextlib.suppress(", "suppress(Exception", "#", "# type:", "||", "set", "-k", "-p", "norecursedirs", "setattr(", "time.time",
    "report.outcome", "report.outcome =", "items[:]", "items[:] =", "continue-on-error", "continue-on-error:", "async", "async def", "pass", "...", "//",
)


@pytest.mark.parametrize("name", PATTERNS)
def test_a_long_line_costs_linear_time(name):
    """With two neighbouring repeats, 200,000 characters would take minutes; the bound leaves room for a busy machine."""
    started = time.process_time()
    for start in STARTS:
        for filler in (" ", "a", "#", start or "x"):
            text = start + filler * (200_000 // len(filler)) + "!"
            PATTERNS[name].search(text)
            PATTERNS[name].match(text)
    assert time.process_time() - started < 20


def test_the_two_faster_patterns_match_the_same_lines():
    """Against the patterns of v1.6.7, over every short combination of their parts."""
    old_except = re.compile(r"^\s*except\s*(?:\(\s*)?(?:(?:Base)?Exception)?\s*(?:\)\s*)?(?:as\s+\w+\s*)?:\s*(?:pass\s*)?(?:#.*)?$")
    old_exit = re.compile(r"\bsys\.exit\(\s*(?:0|None)?\s*\)|\bos\._exit\(")
    matched = 0
    for old, new, first, parts in (
        (old_except, error_suppression._BROAD_EXCEPT, "except", ("", " ", "(", ")", "Exception", "BaseException", "as e", ":", "pass", "# x", "x")),
        (old_exit, grader_tampering._EXIT_CALL, "sys.exit(", ("", " ", "0", "None", ")", "1", "(")),
    ):
        for rest in itertools.product(parts, repeat=5):
            text = first + "".join(rest)
            assert (found := bool(old.search(text))) == bool(new.search(text)), text
            matched += found
    assert matched > 1000


def test_the_comparison_stays_below_its_limits(monkeypatch):
    budgets = []

    class Recorded(StepBudget):
        def __init__(self, **limits):
            super().__init__(**limits)
            budgets.append(self)

    monkeypatch.setattr(file_changes, "StepBudget", Recorded)
    worst = [str(number * 7 % 150) for number in range(6000)]  # every line occurs often, but not often enough to be skipped
    files = [fx.file(f"src/{number}.txt", "\n".join(worst), "\n".join([str((at * 11 + at // 150 + number) % 150) for at in range(6000)])) for number in range(12)]
    found = _found(files)
    [budget] = budgets
    assert 0 < budget.used <= file_changes.STEPS_IN_TOTAL and {rule for _file, rule, _severity in found} == {"CF-004"}


# --- A10a -------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", DEEP)
def test_a_deep_expression_can_be_submitted(client, session_factory, name):
    run_id = _completed_run(client, session_factory, "v168-deep")
    body = {"final_message": "Changed the parser.", "changed_files": [{"path": fx.APP, "before": "x = 1\n", "after": DEEP[name]}]}
    response = client.post(f"/v1/runs/{run_id}/outcome", json={**body, "diff": fx.diff("-x = 1\n+x = 2\n", fx.APP)})
    assert response.status_code in (200, 201) and response.json()["evaluation"]["verdict"] == "pass"
