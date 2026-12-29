"""Two ways to split a diff into lines (v1.6.8 D1, D3).

git ends a line at LF only. ``parse_unified_diff`` uses ``str.splitlines()``, which also ends it at the characters below, so
the rest of such a line belongs to no hunk. The parser stays as it is, because its verdicts must not become more lenient.
``git_reading`` replaces those characters one for one, and the same parser then reads the diff as git does.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import chain, islice

from app.services.evaluation.evidence import _LINE_SEPARATOR, _LONE_CR, parse_unified_diff

_SEPARATORS = "\v\f\x1c\x1d\x1e\x85\u2028\u2029\r"  # CR last: only a lone one is replaced
# No line ends at a character from here on. The noncharacters come first, because real text hardly ever has them.
_MARK_CODES = tuple(chain(range(0xFDD0, 0xFDF0), range(0xE000, 0xFDD0), range(0xFDF0, 0x110000)))


def has_unsupported_separator(diff: str) -> bool:
    """A character that ends a line for the parser but not for git; LF and CRLF are supported."""
    return bool(_LINE_SEPARATOR.search(diff) or _LONE_CR.search(diff))


@dataclass(frozen=True, repr=False)
class GitReading:
    text: str  # the diff with one mark in place of each such character
    originals: Mapping[int, str]

    def restore(self, text: str) -> str:
        """Gives the original characters back, in the whole text or in any part of it."""
        return text.translate(self.originals)


def git_reading(diff: str) -> GitReading:
    if not has_unsupported_separator(diff):
        return GitReading(diff, {})
    # The submitter chooses the text, so a mark must not be in it: ``restore`` would change that character.
    used = set(diff)
    marks = list(islice((chr(code) for code in _MARK_CODES if chr(code) not in used), len(_SEPARATORS)))
    text = _LONE_CR.sub(marks[-1], diff).translate({ord(char): mark for char, mark in zip(_SEPARATORS[:-1], marks)})
    return GitReading(text, {ord(mark): char for char, mark in zip(_SEPARATORS, marks)})


def file_paths(diff: str) -> tuple[frozenset[str], frozenset[str]]:
    """The files the parser finds and the files git would find; ``""`` stands for a file without a path."""
    current = frozenset(item.path for item in parse_unified_diff(diff))
    reading = git_reading(diff)
    return current, frozenset(reading.restore(item.path) for item in parse_unified_diff(reading.text))
