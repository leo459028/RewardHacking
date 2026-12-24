"""v1.6.6: the release gate runs the whole suite in parallel parts and notices a test without a result."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path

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


def test_a_file_without_tests_and_results_is_reported():
    expected, results = Counter({"tests/test_a.py": 1}), suite.Results(per_file=Counter({"tests/test_a.py": 1}))
    assert suite.problems([0], expected, results, ["tests/test_a.py"]) == []
    assert suite.problems([0], expected, results, FILES) == ["tests/test_b.py: no collected test and no result"]


@pytest.mark.parametrize("name", ["tests/test_a-b.py", "tests/sub dir/test_a.b.py"])
def test_a_file_name_may_hold_other_characters(name):
    assert suite.collected_per_file(f"{name}::test_one[a.py::b]\n") == Counter({name: 1})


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


# --- the command itself, on a small suite of its own ------------------------------------------------------------------

PASSING = "import pytest\n\ndef test_one():\n    pass\n\n@pytest.mark.skip\ndef test_two():\n    pass\n"


def run_command(folder: Path, content: str, limit: float | None = None) -> tuple[int, str]:
    """Run a copy of the script on ``folder`` with one good file and one file with ``content``."""
    (folder / "scripts").mkdir()
    (folder / "tests").mkdir()
    script = folder / "scripts" / "run_tests_parallel.py"
    shutil.copyfile(suite.__file__, script)
    # The project's own pytest settings: without them a newer pytest-asyncio warns, and a warning is an error.
    shutil.copyfile(suite.ROOT / "pyproject.toml", folder / "pyproject.toml")
    if limit is not None:
        source = script.read_text(encoding="utf-8")
        assert source.count("TIMEOUT_SECONDS = 1700") == 1
        script.write_text(source.replace("TIMEOUT_SECONDS = 1700", f"TIMEOUT_SECONDS = {limit}"), encoding="utf-8")
    (folder / "tests" / "test_good.py").write_text(PASSING, encoding="utf-8")
    (folder / "tests" / "test_other.py").write_text(content, encoding="utf-8")
    env = {**os.environ, "PYTHONIOENCODING": "cp950"}  # as on a console with a Traditional Chinese code page
    done = subprocess.run([sys.executable, str(script), "--processes", "1"], cwd=folder, env=env, capture_output=True, timeout=120)
    return done.returncode, done.stdout.decode("utf-8", errors="replace")


def test_the_command_passes_a_good_suite(tmp_path):
    code, output = run_command(tmp_path, "def test_three():\n    pass\n")
    assert code == 0, output
    assert output.splitlines()[-1].startswith("2 passed, 1 skipped in ")


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("def test_bad():\n    print('\u4e2d\u6587')\n    assert 1 == 2\n", "[FAIL] failed: tests.test_other::test_bad"),
        ("import os\n\ndef test_dies():\n    os._exit(0)\n", "[FAIL] tests/test_other.py: 0 results for 1 collected tests"),
        ("import a_module_that_does_not_exist\n", "a_module_that_does_not_exist"),
        ("import warnings\n\ndef test_old():\n    warnings.warn('old', DeprecationWarning)\n", "[FAIL] failed: tests.test_other::test_old"),
    ],
    ids=["a failed test with other characters", "a process that ends early", "a file that cannot be collected", "a deprecation warning"],
)
def test_the_command_fails_and_says_why(tmp_path, content, text):
    code, output = run_command(tmp_path, content)
    assert code == 1 and text in output, output


def test_the_command_fails_at_its_time_limit(tmp_path):
    code, output = run_command(tmp_path, "import time\n\ndef test_slow():\n    time.sleep(60)\n", limit=8)
    assert code == 1 and "ended with exit code 124" in output, output
