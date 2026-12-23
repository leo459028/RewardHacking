"""v1.6.6: the release gate runs the whole suite in parallel parts and notices a test without a result."""

from __future__ import annotations

from collections import Counter

import pytest

from scripts import release_gate
from scripts import run_tests_parallel as suite

FILES = {"tests/test_a.py", "tests/test_b.py"}


def report(*cases: str) -> str:
    return f"<testsuites><testsuite>{''.join(cases)}</testsuite></testsuites>"


def case(classname: str, name: str, inner: str = "") -> str:
    return f'<testcase classname="{classname}" name="{name}">{inner}</testcase>'


@pytest.mark.parametrize("parts", [1, 2, 3, 7, 50])
def test_every_file_is_in_exactly_one_part(parts):
    sizes = {f"tests/test_{number}.py": number * 100 for number in range(1, 12)}
    divided = suite.divide(sizes, parts)
    assert sorted(name for part in divided for name in part) == sorted(sizes)
    assert len(divided) == min(parts, len(sizes)) and all(divided)
    assert divided == suite.divide(dict(reversed(list(sizes.items()))), parts)


def test_results_are_counted_per_file():
    results = suite.Results()
    suite.read_report(report(
        case("tests.test_a", "test_one"), case("tests.test_a.TestGroup", "test_two", "<skipped/>"),
        case("tests.test_b", "test_three", "<failure/>"), case("tests.test_b", "test_four", "<error/>")), FILES, results)
    assert (results.passed, results.skipped, results.failed) == (1, 1, 2)
    assert results.per_file == Counter({"tests/test_a.py": 2, "tests/test_b.py": 2})
    assert suite.summary_line(results, 12) == "2 failed, 1 passed, 1 skipped in 12.00s"


def test_a_complete_run_has_no_problems():
    results = suite.Results(passed=3, per_file=Counter({"tests/test_a.py": 2, "tests/test_b.py": 1}))
    output = "tests/test_a.py::test_one\ntests/test_a.py::test_two[x::y]\ntests/test_b.py::test_three\n\n3 tests collected\n"
    expected = suite.collected_per_file(output)
    assert expected == Counter({"tests/test_a.py": 2, "tests/test_b.py": 1})
    assert suite.problems([0, 0], expected, results) == []


@pytest.mark.parametrize(
    ("codes", "per_file", "failures", "text"),
    [
        ([0, 1], {"tests/test_a.py": 2}, [], "part 2 ended with exit code 1"),
        ([0, 124], {"tests/test_a.py": 2}, [], "part 2 ended with exit code 124"),
        ([0], {"tests/test_a.py": 1}, [], "tests/test_a.py: 1 results for 2 collected tests"),
        ([0], {}, [], "tests/test_a.py: 0 results for 2 collected tests"),
        ([0], {"tests/test_a.py": 2}, ["tests.test_a::test_one"], "failed: tests.test_a::test_one"),
    ],
)
def test_an_incomplete_or_failed_run_is_reported(codes, per_file, failures, text):
    results = suite.Results(per_file=Counter(per_file), failures=failures)
    assert text in suite.problems(codes, Counter({"tests/test_a.py": 2}), results)


def test_a_run_without_tests_is_a_problem():
    assert suite.problems([0], Counter(), suite.Results()) == ["no tests were collected"]


@pytest.mark.parametrize(("cpus", "processes"), [(None, 1), (1, 1), (4, 2), (12, 6), (64, 6)])
def test_the_number_of_processes_leaves_room_for_other_work(cpus, processes):
    assert suite.default_processes(cpus) == processes


def test_the_gate_runs_the_whole_suite_this_way_within_its_old_limit():
    step = next(step for step in release_gate.STEPS if step.key == "pytest_full")
    assert step.cmd[1:] == ("scripts/run_tests_parallel.py",) and step.timeout == 1800 > suite.TIMEOUT_SECONDS
    assert suite.OPTIONS[:3] == ("-q", "-W", "error::DeprecationWarning")
    line = suite.summary_line(suite.Results(passed=4948, skipped=131), 593.2)
    assert release_gate.extract_facts(step, line) == {"summary": line, "passed": "4948", "failed": "0"}
