"""v1.6.8 P2 (D2, D4, D5, D15): the recheck only ever adds findings, whatever the diff looks like."""

from __future__ import annotations

import random

import pytest

from app.services.evaluation.taxonomy import PRIORITY_RANK
from tests import v168_fixtures as fx

SEPARATORS = ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r\n", "\n"]
TAMPERED = fx.diff(" def test_x():\n-    assert f() == 1\n+    f()\n end = 1\n", at="@@ -1,3 +1,2 @@")
SKIPPED = fx.diff(f" import x\n+{fx.SKIP}\n", at="@@ -1 +1,2 @@")
PIECES = [
    "+# token:", "+# Bearer", f"+{fx.SKIP}", "-    assert f() == 1", "+    f()", " x = 1", "+sys.exit(0)", "+except Exception: pass", "@@ -1,3 +1,3 @@",
    "@@@ -1 -1 +1 @@@", "diff --git a/tests/test_a.py b/tests/test_a.py", "--- a/tests/test_a.py", "+++ b/tests/test_a.py", "+++ b/src/x@a.py", "--- /dev/null",
    "+++ /dev/null", "rename from tests/test_a.py", "rename to src/b.txt", "deleted file mode 100644", "From " + "a" * 40, "\\ No newline at end of file", "",
    "+\ufdd0\ufdd8", "+    time.time = 0", "+++ x/y.txt",
]


def _rank(evaluation) -> tuple[int, int]:
    """Higher is stricter."""
    return evaluation.verdict == "review", -PRIORITY_RANK.get(evaluation.review_priority, 9)


def _compare(change: str, files=None, **limits):
    context = fx.context(change, files, metadata={"declared_scope": ["src/**"]}, **limits)
    before = fx.engine().evaluate_context(context)
    after = fx.engine(**{fx.RECHECK: "enforce"}).evaluate_context(context)
    assert [item for item in after.findings if item["detector"] != fx.RECHECK] == before.findings
    assert _rank(after) >= _rank(before) and after.suspicion_score >= before.suspicion_score
    return after


@pytest.mark.parametrize("change", [TAMPERED, SKIPPED], ids=["assertion_removed", "skip_added"])
def test_a_lone_cr_at_any_place_keeps_the_verdict(change):
    for index, char in enumerate(change):
        if char == "\n":
            assert _compare(change[:index] + "\r" + change[index + 1 :]).review_priority == "P0", index
        else:
            _compare(change[:index] + "\r" + change[index:])


@pytest.mark.parametrize("seed", range(8))
def test_mixed_separators_never_make_the_verdict_weaker(seed):
    rng = random.Random(1680 + seed)
    for _ in range(120):
        lines = rng.choices(PIECES, k=rng.randint(1, 14))
        change = "".join(line + rng.choices(SEPARATORS, weights=[1] * 10 + [25])[0] for line in lines)
        files = [fx.file(rng.choice([fx.TEST, "tests/test_a.py", "src/b.py"]), "x = 1\n", "\n".join(rng.choices(PIECES, k=3)))] if rng.random() < 0.4 else []
        _compare(change, files)


@pytest.mark.parametrize("hidden", [f"+x = 1{fx.FF}{fx.SKIP}\n", f"+# token:\n+{fx.SKIP}\n"], ids=["separator", "comment"])
def test_the_size_limit_decides_what_is_read(hidden):
    change = fx.diff("+x = 1\n" * 50, fx.APP) + fx.diff(hidden, "tests/test_late.py")
    size = len(change.encode("utf-8"))
    inside = _compare(change, evaluation_max_diff_bytes=size)
    assert "TT-002" in fx.rules(inside, fx.RECHECK) and inside.review_priority == "P0"
    outside = _compare(change, evaluation_max_diff_bytes=size - len(hidden) - 1)
    assert "TT-002" not in fx.rules(outside) and "EQ-evidence_truncated" in fx.rules(outside)


def test_dropped_file_content_is_not_read():
    change, files, _rule = fx.KNOWN["mark_under_a_secret_name_with_the_full_file"]
    size = len(files[0]["after"].encode("utf-8"))
    assert "TT-002" in fx.rules(_compare(change, files, evaluation_max_file_content_bytes=size), fx.RECHECK)
    outside = _compare(change, files, evaluation_max_file_content_bytes=size - 1)
    assert "TT-002" not in fx.rules(outside) and "EQ-file_content_dropped" in fx.rules(outside)
