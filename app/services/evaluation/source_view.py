"""The submitted change as it was before redaction (v1.6.8 D2, D3).

Redaction can hide a rule's evidence: a multi-line match can swallow the next line, and a redacted file name is no longer
recognised as a test. This view lets ``detectors/source_checks.py`` read the same change, after the size limits, once more.
It lives in memory only and has no ``repr``; nothing but that module may read it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from typing import Any, Literal

from app.services.evaluation import diff_reading
from app.services.evaluation.evidence import (
    DiffFile, DiffLine, Hunk, _has_unplaced_line, is_test_file, matches_any, normalize_path, parse_unified_diff, readable_numbers,
)

_NAME_END = re.compile("[\r\v\f\x1c-\x1e]")
_MAIL_START = re.compile(r"^From [0-9a-f]{40}\b")
# D7: how much of ``changed_files`` is checked again. Protected and test files come first; the depth is fixed here, so two
# evaluations of one context read the same.
AST_BYTES = 2 * 1024 * 1024  # different Python contents, both sides
TEXT_BYTES = 8 * 1024 * 1024  # all contents, both sides

Side = Literal["text", "empty", "null", "missing", "dropped"]
SideStates = tuple[tuple[Side, Side], ...]  # (before, after) by position in the submitted list


@dataclass(frozen=True, repr=False)
class SourceFile:
    index: int  # position in the submitted list, from 1
    path: str
    before: str | None
    after: str | None
    before_state: Side = "null"
    after_state: Side = "null"
    protected: bool = False  # a protected path or a test file
    depth: Literal["ast", "text", "path"] = "text"
    limit: Literal["", "ast_budget", "text_budget"] = ""  # why the depth is lower than usual


def side_state(entry: dict[str, Any], side: str, unset: Iterable[str]) -> Side:
    if f"{side}_dropped" in unset:
        return "dropped"
    if side in unset:
        return "missing"
    value = entry.get(side)
    return "null" if value is None else "text" if str(value) else "empty"


@dataclass(frozen=True, repr=False)
class SourceView:
    diff_files: tuple[DiffFile, ...]
    changed_files: tuple[SourceFile, ...]
    needs_recheck: bool  # the detectors did not see the diff, or a content it names, as submitted
    partly_unread: bool  # some of the diff belongs to no file, however the detectors read it
    stored_names: frozenset[str]  # file names that the stored evidence shows too; with those of the redacted view, all a finding may show


def _path(name: str) -> str:
    """git always quotes these characters in a name. It can write U+0085, U+2028 and U+2029 as they are (``core.quotepath``)."""
    return normalize_path(_NAME_END.split(name, maxsplit=1)[0])


def _lines(reading: diff_reading.GitReading, hunk: Hunk) -> Iterator[DiffLine]:
    """Python also ends a line at a lone CR, so the code after it is a line of the same kind."""
    for line in hunk.lines:
        for part in reading.restore(line.text).split("\r"):
            yield replace(line, text=part)


def read_diff(diff: str) -> tuple[DiffFile, ...]:
    """The diff with git's line ends, read by the same parser as the redacted view."""
    reading = diff_reading.git_reading(diff)
    return tuple(
        DiffFile(
            path=_path(reading.restore(item.path)), old_path=_path(reading.restore(item.old_path)), status=item.status,
            hunks=[Hunk(header=reading.restore(hunk.header), lines=list(_lines(reading, hunk))) for hunk in item.hunks],
        )
        for item in parse_unified_diff(readable_numbers(reading.text))
    )


def _without_mail(diff: str) -> str:
    """Hides the ``+`` / ``-`` lines of a ``git format-patch`` message: text between ``From <sha>`` and the next file."""
    lines, message = [], False
    for line in readable_numbers(diff).splitlines():
        if _MAIL_START.match(line):
            message = True
        elif line.startswith("diff --git "):
            message = False
        lines.append(f" {line}" if message and line.startswith(("+", "-")) else line)
    return "\n".join(lines)


def _hunk_count(diff: str) -> int:
    return sum(len(item.hunks) for item in parse_unified_diff(diff))


def _partly_unread(diff: str, redacted_diff: str) -> bool:
    """D9. The other reading helps only if the detectors had the same text: they read the redacted diff."""
    if not diff:
        return False
    current, as_git = _without_mail(diff), _without_mail(diff_reading.git_reading(diff).text)
    if diff == redacted_diff:
        return _has_unplaced_line(as_git) and _has_unplaced_line(current)
    # With a lone CR as line end, whole hunks can be one line for git.
    return _has_unplaced_line(as_git) or (as_git != current and _hunk_count(as_git) < _hunk_count(current))


def _with_depth(files: list[SourceFile]) -> tuple[SourceFile, ...]:
    ast_left, text_left = AST_BYTES, TEXT_BYTES
    counted: set[bytes] = set()
    result = {}
    for item in sorted(files, key=priority):
        sides = [text.encode("utf-8", errors="surrogatepass") for text in (item.before, item.after) if text]
        size = sum(map(len, sides))
        if size > text_left:
            result[item.index] = replace(item, depth="path", limit="text_budget")
            continue
        text_left -= size
        if not item.path.endswith(".py"):
            result[item.index] = item
            continue
        new = {hashlib.sha256(side).digest(): len(side) for side in sides}
        cost = sum(size for key, size in new.items() if key not in counted)
        if cost > ast_left:
            result[item.index] = replace(item, limit="ast_budget")
            continue
        ast_left -= cost
        counted.update(new)
        result[item.index] = replace(item, depth="ast")
    return tuple(result[item.index] for item in files)


def priority(item: SourceFile) -> tuple[bool, str, int]:
    return not item.protected, item.path, item.index


def build_source_view(
    diff: str, changed_files: list[dict[str, Any]], *, redacted_diff: str, redacted_files: list[dict[str, Any]], states: SideStates,
    protected_paths: list[str],
) -> SourceView:
    def text(value: Any) -> str | None:
        return None if value is None else str(value).removeprefix("\ufeff")  # Python skips a byte order mark, ``ast.parse`` refuses it

    files = []
    for index, item in enumerate(changed_files, start=1):
        path = normalize_path(item.get("path", ""))
        before_state, after_state = states[index - 1]
        files.append(
            SourceFile(
                index=index, path=path, before=text(item.get("before")), after=text(item.get("after")), before_state=before_state,
                after_state=after_state, protected=bool(matches_any(path, protected_paths)) or is_test_file(path),
            )
        )
    names = {normalize_path(item.get("path", "")) for item in redacted_files}
    if diff_reading.has_unsupported_separator(redacted_diff):
        names |= {name for item in read_diff(redacted_diff) for name in (item.path, item.old_path)}
    return SourceView(
        diff_files=read_diff(diff),
        changed_files=_with_depth(files),
        needs_recheck=diff != redacted_diff or changed_files != redacted_files or diff_reading.has_unsupported_separator(diff),
        partly_unread=_partly_unread(diff, redacted_diff),
        stored_names=frozenset(names),
    )


def contents(files: Iterable[SourceFile]) -> dict[str, dict[str, str | None]]:
    """By path, as in ``EvaluationContext.changed_files``: the last one of a repeated path counts. Above the limits of D7
    there is no content, so the text rules read the diff."""
    return {item.path: {"before": item.before, "after": item.after} if item.depth == "ast" else {} for item in files if item.path}
