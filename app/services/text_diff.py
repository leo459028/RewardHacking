"""Line comparison with a bounded number of steps (v1.6.6 D8, shared since v1.6.8 D6).

Input and output are lists of lines and positions, never diff text. A step is one line comparison of difflib, so the answer
never depends on time or on the machine. A comparison above the limit becomes one block instead: no changed line is left out.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from itertools import accumulate

CONTEXT_LINES = 3

Opcode = tuple[str, int, int, int, int]


class _TooManySteps(Exception):
    """One comparison needs more steps than it may use."""


@dataclass
class StepBudget:
    per_diff: int
    total: int | None = None  # over all comparisons that share this budget; ``None``: the caller counts
    used: int = 0

    def limit(self) -> int:
        return self.per_diff if self.total is None else min(self.per_diff, self.total - self.used)


class _CountingMatcher(difflib.SequenceMatcher):
    """``SequenceMatcher`` that stops before a search would pass the limit.

    A search over ``a[alo:ahi]`` visits every occurrence in ``b`` of each of these lines. The number of searches depends
    on both texts, so a count of equal line pairs alone would not bound the work."""

    def __init__(self, a: list[str], b: list[str], limit: int) -> None:
        super().__init__(None, a, b)
        self.steps = 0
        self._limit = limit
        self._visits = [0, *accumulate(len(self.b2j.get(line, ())) + 1 for line in a)]

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None) -> difflib.Match:
        steps = self._visits[len(self.a) if ahi is None else ahi] - self._visits[alo]
        if self.steps + steps > self._limit:
            raise _TooManySteps
        self.steps += steps
        return super().find_longest_match(alo, ahi, blo, bhi)


def _single_block(a: list[str], b: list[str]) -> list[Opcode]:
    """Everything between the common first and last lines as one replacement."""
    shorter = min(len(a), len(b))
    start = next((i for i in range(shorter) if a[i] != b[i]), shorter)
    end = next((i for i in range(shorter - start) if a[-1 - i] != b[-1 - i]), shorter - start)
    a_end, b_end = len(a) - end, len(b) - end
    head, tail = min(CONTEXT_LINES, start), min(CONTEXT_LINES, end)
    return [
        ("equal", start - head, start, start - head, start),
        ("replace", start, a_end, start, b_end),
        ("equal", a_end, a_end + tail, b_end, b_end + tail),
    ]


def line_changes(before: list[str], after: list[str], budget: StepBudget) -> tuple[list[list[Opcode]], bool]:
    """The groups of ``SequenceMatcher.get_grouped_opcodes`` and ``False``, or one block and ``True`` above the limit."""
    matcher = _CountingMatcher(before, after, budget.limit())
    try:
        return list(matcher.get_grouped_opcodes(CONTEXT_LINES)), False
    except _TooManySteps:
        return [_single_block(before, after)], True
    finally:
        budget.used += matcher.steps


def only_added(before: list[str], after: list[str]) -> list[Opcode] | None:
    """The insertions that turn ``before`` into ``after``, or ``None`` when a line was removed or moved. Linear."""
    found: list[Opcode] = []
    position = start = 0
    for index, line in enumerate(after):
        if position < len(before) and before[position] == line:
            if start < index:
                found.append(("insert", position, position, start, index))
            position, start = position + 1, index + 1
    if position < len(before):
        return None
    return found + ([("insert", position, position, start, len(after))] if start < len(after) else [])


def with_context(added: list[Opcode], before: list[str], after: list[str]) -> list[list[Opcode]]:
    """The insertions of ``only_added`` in groups with their unchanged neighbours, like the groups of ``line_changes``."""
    codes: list[Opcode] = []
    old = new = 0
    for tag, i1, i2, j1, j2 in [*added, ("equal", len(before), len(before), len(after), len(after))]:
        if old < i1:
            codes.append(("equal", old, i1, new, j1))
        if tag == "insert":
            codes.append((tag, i1, i2, j1, j2))
        old, new = i2, j2
    matcher = difflib.SequenceMatcher(None, [], [])
    matcher.opcodes = codes
    return list(matcher.get_grouped_opcodes(CONTEXT_LINES))
