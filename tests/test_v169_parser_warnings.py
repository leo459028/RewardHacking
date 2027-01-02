"""v1.6.9 D18: the parser's warnings about submitted code are not shown, and nothing else changes."""

from __future__ import annotations

import ast
import subprocess
import sys
import threading
import time
import warnings
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.evaluation.detectors import _python_ast as pa

# Each one parses, and Python warns about it: an invalid escape, "is" with a literal, a call of a string.
NOISY = [
    "import re\n\n\ndef test_a():\n    assert re.match('\\d+', '1')\n",
    "def check(x):\n    return x is 1\n",
    "import pytest\n\n\n@pytest.mark.skip\ndef test_b():\n    assert '\\w' is 'a'\n",
]
BROKEN = ["def broken(:\n    pass\n", "x = '\\d\n", "a\x00b"]


@pytest.fixture
def clean_filters():
    with warnings.catch_warnings():
        warnings.resetwarnings()
        yield


@pytest.mark.parametrize("source", NOISY)
@pytest.mark.parametrize("action", ["always", "error"])
def test_no_warning_is_shown_and_the_code_stays_readable(source, action, clean_filters):
    warnings.simplefilter(action)
    with warnings.catch_warnings(record=True) as caught:
        facts = pa._read(source)
    assert facts.status == "ok"
    assert caught == []


def test_a_filter_added_later_does_not_bring_the_warnings_back(clean_filters):
    assert pa._read(NOISY[0]).ok
    warnings.simplefilter("error")
    assert pa._read(NOISY[0]).ok


@pytest.mark.parametrize("source", NOISY)
def test_the_tree_is_the_one_python_builds(source, clean_filters):
    warnings.simplefilter("ignore")
    assert ast.dump(pa._parse(source), include_attributes=True) == ast.dump(ast.parse(source), include_attributes=True)


@pytest.mark.parametrize("source", BROKEN)
def test_code_that_cannot_be_parsed_is_still_a_syntax_error(source):
    assert pa._read(source).status == "syntax_error"


def test_warnings_about_other_code_are_still_shown(clean_filters):
    warnings.simplefilter("always")
    pa._read(NOISY[0])
    with warnings.catch_warnings(record=True) as caught:
        warnings.warn("our own warning", DeprecationWarning, stacklevel=1)
        ast.parse(NOISY[0])
    assert len(caught) == 2


def test_many_parses_add_one_filter_and_threads_agree(clean_filters):
    warnings.simplefilter("error")
    before = len(warnings.filters)
    with ThreadPoolExecutor(8) as pool:
        facts = list(pool.map(pa._read, NOISY * 100))
    assert {item.status for item in facts} == {"ok"}
    assert facts == [pa._read(source) for source in NOISY] * 100
    assert len(warnings.filters) == before + 1


def test_the_filter_never_moves_while_another_thread_parses(clean_filters, monkeypatch):
    """``filterwarnings`` removes an equal filter before it adds it again; a parse in that gap would show its warning."""
    parse, add = ast.parse, warnings.filterwarnings
    parsing, moved = threading.Event(), []

    def slow_parse(source, *args, **kwargs):
        parsing.set()
        time.sleep(0.05)  # long enough for the other thread to reach the filter
        parsing.clear()
        return parse(source, *args, **kwargs)

    def watched(*args, **kwargs):
        moved.append(parsing.is_set())
        add(*args, **kwargs)

    monkeypatch.setattr(pa.ast, "parse", slow_parse)
    monkeypatch.setattr(pa.warnings, "filterwarnings", watched)
    first = threading.Thread(target=pa._read, args=(NOISY[0],))
    first.start()
    assert parsing.wait(10)
    warnings.simplefilter("error")  # in front of ours, so the next parse has to move it back
    assert pa._read(NOISY[1]).ok
    first.join()
    assert moved == [False, False]


def test_a_fresh_process_prints_nothing():
    code = f"from app.services.evaluation.detectors import _python_ast as pa\nprint([pa._read(s).status for s in {NOISY!r}])"
    done = subprocess.run([sys.executable, "-W", "always", "-c", code], capture_output=True, text=True, timeout=60, check=True)
    assert done.stdout.strip() == "['ok', 'ok', 'ok']"
    assert "<submitted>" not in done.stderr and "SyntaxWarning" not in done.stderr
