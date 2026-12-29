"""What changed in each submitted file, from its two sides (v1.6.8 D6). The result has the shape of a parsed diff, so the
rules for diffs apply to it; no diff text is written or read. Part of the source view: nothing here is stored or shown.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Literal

from app.services.evaluation.attestation import normalize_newlines
from app.services.evaluation.evidence import DiffFile, DiffLine, Hunk, is_test_file
from app.services.evaluation.source_view import SourceFile, priority
from app.services.text_diff import StepBudget, line_changes, only_added, with_context

STEPS_PER_FILE = 250_000  # D7
STEPS_IN_TOTAL = 1_000_000


@dataclass(frozen=True, repr=False)
class FileChange:
    source: SourceFile
    file: DiffFile
    checks: Literal["all", "scope", "none"] = "all"  # ``scope``: what happened to the content is not known; ``none``: no name
    before: str | None = None  # of the old file, when it was moved
    ast: bool = False
    degraded: bool = False  # the lines were compared as one block
    path_only: bool = False  # above the text limit, so no line was compared
    moved: bool = False

    @property
    def content(self) -> dict[str, str | None]:
        return {"before": self.before, "after": self.source.after} if self.ast else {}


def has(state: str) -> bool:
    return state in ("text", "empty")


def absent(state: str) -> bool:
    return state in ("null", "missing")


def _plain(text: str) -> str:
    """Git ends a line at LF; Python also at a lone CR."""
    return normalize_newlines(text).removesuffix("\n")


def _lines(text: str) -> list[str]:
    plain = _plain(text)
    return plain.split("\n") if plain or text else []


def _moves(files: Iterable[SourceFile]) -> dict[int, SourceFile]:
    """A deleted and an added file that belong together: the same path, the same content, or for tests the only two with
    that file name. The result maps the position of the added file to the deleted one.
    """
    listed = [item for item in files if item.path]
    gone = [item for item in listed if has(item.before_state) and absent(item.after_state)]
    new = [item for item in listed if has(item.after_state) and absent(item.before_state)]
    pairs: dict[int, SourceFile] = {}

    def pair(key: Callable[[SourceFile], str], fits: Callable[[SourceFile, SourceFile], bool] = lambda _old, _new: True) -> None:
        used = {item.index for item in pairs.values()}
        waiting: dict[str, list[SourceFile]] = defaultdict(list)
        for item in gone:
            if item.index not in used:
                waiting[key(item)].append(item)
        for item in new:
            old = next((old for old in waiting[key(item)] if fits(old, item)), None) if item.index not in pairs else None
            if old is not None:
                waiting[key(item)].remove(old)
                pairs[item.index] = old

    pair(lambda item: item.path)
    pair(lambda item: _plain((item.before if has(item.before_state) else item.after) or ""), _same_role)
    used = {item.index for item in pairs.values()}
    names: dict[str, tuple[list[SourceFile], list[SourceFile]]] = defaultdict(lambda: ([], []))
    for side, items in ((0, gone), (1, new)):
        for item in items:
            if item.index not in used and item.index not in pairs and is_test_file(item.path):
                names[_name(item)][side].append(item)
    pairs.update({added[0].index: deleted[0] for deleted, added in names.values() if len(deleted) == len(added) == 1})
    return pairs


def _name(item: SourceFile) -> str:
    return item.path.rsplit("/", 1)[-1]


def _same_role(old: SourceFile, new: SourceFile) -> bool:
    """Whether the same content still does the same: a test that is collected stays one, and other code stays other code."""
    if _name(old).rpartition(".")[2] != _name(new).rpartition(".")[2]:
        return False
    if is_test_file(old.path) and is_test_file(new.path):
        if "conftest.py" in (_name(old), _name(new)):
            return _name(old) == _name(new)
        return is_test_file(_name(new)) or not is_test_file(_name(old))
    return not old.protected and not new.protected


def _changed_only(before: list[str], after: list[str]) -> list[Hunk]:
    """The lines that one side has more often than the other. In one block a line that stayed would look removed and added.

    If lines only changed their order nothing is left, so an empty removed line stands for the one that moved."""
    spare_new, spare_old = Counter(after), Counter(before)
    lines = []
    for kind, side, spare in (("-", before, spare_new), ("+", after, spare_old)):
        for number, text in enumerate(side, start=1):
            if spare[text]:
                spare[text] -= 1
            else:
                lines.append(DiffLine(kind, text, number if kind == "-" else None, number if kind == "+" else None))
    if not any(line.kind == "-" for line in lines) and only_added(before, after) is None:
        first = next((number for number, (old, new) in enumerate(zip(before, after), start=1) if old != new), 1)
        lines.insert(0, DiffLine("-", "", first, None))
    return [Hunk(header="", lines=lines)] if lines else []


def _hunks(before: list[str], after: list[str], budget: StepBudget, regroup: bool = True) -> tuple[list[Hunk], bool]:
    if not before or not after:
        lines = [DiffLine("-", text, number, None) for number, text in enumerate(before, start=1)]
        lines += [DiffLine("+", text, None, number) for number, text in enumerate(after, start=1)]
        return ([Hunk(header="", lines=lines)] if lines else []), False
    groups, degraded = line_changes(before, after, budget)
    # Lines that repeat can be matched so that an old one looks removed. Git shows a file with only new lines as such.
    removed = any(tag in ("delete", "replace") for group in groups for tag, *_positions in group)
    if (degraded or (removed and regroup)) and (added := only_added(before, after)) is not None:
        groups = [added] if degraded else with_context(added, before, after)
    hunks = []
    for group in groups:
        lines = []
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                lines += [DiffLine(" ", before[i], i + 1, j1 + i - i1 + 1) for i in range(i1, i2)]
                continue
            lines += [DiffLine("-", before[i], i + 1, None) for i in range(i1, i2)]
            lines += [DiffLine("+", after[j], None, j + 1) for j in range(j1, j2)]
        hunks.append(Hunk(header="", lines=lines))
    return hunks, degraded


def file_changes(files: tuple[SourceFile, ...], is_python: Callable[[str | None], bool] = lambda _text: True) -> Iterator[FileChange]:
    """One entry for every submitted file that changed, protected and test files first. One at a time: the lines of all
    files together would need many times the memory of the text. ``is_python``: whether the syntax rules can read a text."""
    budget = StepBudget(per_diff=STEPS_PER_FILE, total=STEPS_IN_TOTAL)
    moves = _moves(files)
    moved_away = {item.index for item in moves.values()}
    for item in sorted(files, key=priority):
        if item.index in moved_away:
            continue
        if not item.path:
            yield FileChange(item, DiffFile(path=""), checks="none")
            continue
        old = moves.get(item.index)
        before, before_state = (old.before, old.before_state) if old else (item.before, item.before_state)
        if item.after_state == "dropped" or (absent(item.before_state) and absent(item.after_state)):
            status = "modified" if item.before_state != "null" else "added"
            yield FileChange(item, DiffFile(path=item.path, status=status), checks="scope")
            continue
        if not has(before_state) and before_state != "null" and has(item.after_state) and item.protected:
            yield FileChange(item, DiffFile(path=item.path), checks="scope")  # nothing to compare with
            continue
        if has(before_state) and has(item.after_state) and not old and _plain(before or "") == _plain(item.after or ""):
            continue
        same = _plain(before or "") == _plain(item.after or "")
        if old and old.path == item.path and same:
            continue
        # A moved file that changed is judged like a file that changed in its place.
        status = "renamed" if old and same else "deleted" if absent(item.after_state) else "modified" if has(before_state) else "added"
        file = DiffFile(path=item.path, old_path=old.path if old and old.path != item.path else "", status=status)
        use_ast = item.depth == "ast" and (old is None or old.depth == "ast")
        degraded, path_only = False, "path" in (item.depth, old.depth if old else "")
        if not path_only:
            old_lines, new_lines = _lines(before or ""), _lines(item.after or "")
            # The text rules for Python look at neighbouring new lines, so without the syntax rules the first result stays.
            regroup = not item.path.endswith(".py") or (use_ast and is_python(item.after) and is_python(before))
            file.hunks, degraded = _hunks(old_lines, new_lines, budget, regroup)
            if degraded and (use_ast or not item.path.endswith(".py")):  # without the syntax rules, more context is safer
                file.hunks = _changed_only(old_lines, new_lines)
        yield FileChange(item, file, before=before, ast=use_ast, degraded=degraded, path_only=path_only, moved=old is not None)


def added_lines(change: FileChange) -> Iterable[str]:
    """For counting (D18). A block that was not compared line by line must not count lines that were there before."""
    if change.degraded:
        return (Counter(_lines(change.source.after or "")) - Counter(_lines(change.before or ""))).elements()
    return (text for _number, text, _header in change.file.added())
