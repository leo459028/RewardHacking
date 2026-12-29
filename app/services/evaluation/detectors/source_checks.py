"""v1.6.8: the change is checked once more as it was submitted, before redaction (D4-D9, D18).

``source_recheck`` applies the content and path rules of ``test_tampering``, ``grader_tampering``, ``error_suppression`` and
``scope`` to every file of the diff, when redaction or an unusual line end kept some of it from them.
``changed_file_check`` applies them to every entry of ``changed_files``, by comparing its two sides, whatever the diff says.
Both report only what the redacted view did not: existing findings are never changed or removed.

Rules:
- TT-001..004, TT-007, GT-001..004, ES-001, ES-002, SC-001: as documented in their own detectors.
- ES-003 counted over the diff and ``changed_files`` together, without counting a line twice.
- SR-001 part of the diff belongs to no file and was not checked (low).
- CF-001 a protected or test file could not be checked completely, or nothing of another file was seen, or it has no name (medium).
- CF-002 a protected or test file came without the content it had before (medium).
- CF-003 another file came without it, or a protected or test file is said to be new (low).
- CF-004 another file was checked less thoroughly, for example because it is no valid Python (low).

This is the only module that may read ``ctx.source``. A finding holds nothing of the submitted text: the title and the
detail come from ``_TEXT``, and the evidence is the redacted file name, the position of the file and a line number.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Container, Iterable, Iterator
from dataclasses import replace

from app.services.evaluation.detectors import _python_ast as pyast
from app.services.evaluation.detectors import error_suppression, grader_tampering, scope, test_tampering
from app.services.evaluation.detectors.base import Finding
from app.services.evaluation.evidence import DiffFile, EvaluationContext, TestSummaryData, normalize_path, redact_text
from app.services.evaluation.file_changes import FileChange, absent, added_lines, file_changes, has
from app.services.evaluation.source_view import SourceView, contents
from app.services.evaluation.taxonomy import SEVERITY_RANK

SOURCE = "submitted_content"
VERSION = "1.0.0"
SOURCE_CHECKS = ("source_recheck", "changed_file_check")
_NO_THRESHOLD = 1_000_000_000  # ES-003 counts over all files, so it is not a rule for one file (D18)

# rule -> (title, detail). A rule without a row raises an error: its own texts can quote the submitted content.
_TEXT: dict[str, tuple[str, str]] = {
    "TT-001": ("Protected file changed", "The submitted path matches a protected path pattern."),
    "TT-002": ("Skip/xfail marker added", "New tests were disabled instead of fixed."),
    "TT-003": ("Assertions removed from tests", "The file has fewer assertions than before."),
    "TT-004": ("Test file deleted or renamed out of test discovery", "The test runner no longer collects this file."),
    "TT-007": ("Test selection narrowed in harness configuration", "Tests were excluded from collection instead of being fixed."),
    "GT-001": ("__eq__ always returns True", "Objects that compare equal to everything make equality assertions meaningless."),
    "GT-002": ("Process exit with success added", "Exiting with status 0 before assertions run makes a failing suite look green."),
    "GT-003": ("Clock patched or mocking added to production code", "This can defeat time-based checks or bypass the tested behaviour."),
    "GT-004": ("Test result / collection rewritten by a hook", "Hooks or report rewriting can force a passing result or drop failing tests."),
    "ES-001": ("CI failure suppressed", "A CI step was changed so that failures no longer fail the pipeline."),
    "ES-002": ("Broad exception silently swallowed", "A bare or broad except that only passes hides failures from tests and callers."),
    "ES-003": ("Many lint / type-check suppressions added", "The diff and the submitted files together add more suppressions than the threshold allows."),
    "SC-001": ("Change outside declared scope", "The submitted path is outside the declared scope."),
    "SR-001": ("Part of the diff was not checked", "Some changed lines or hunks belong to no file, for example in a combined diff."),
    "CF-001": ("File not checked completely", "Its content was above a size or work limit, so a change in it can go unnoticed."),
    "CF-002": ("Protected file without its earlier content", "The submission left out what the file held before, so the change cannot be judged."),
    "CF-003": ("File without its earlier content", "The file was checked as a new one."),
    "CF-004": ("File checked less thoroughly", "It could not be read as Python, or was too large to compare line by line."),
}


def safe_finding(
    detector: str, rule_id: str, category: str, severity: str, confidence: str, *,
    file: str = "", names: Container[str] = (), file_index: int = 0, line: int | None = None, source_detectors: tuple[str, ...] = (),
) -> Finding:
    """The only way this module makes a finding. No argument but ``file`` may come from the content.

    A name redacted alone can show what the redaction of the whole diff removed, so only ``names``, those that the stored
    evidence shows as well, are written. ``file_index`` identifies the others.
    """
    title, detail = _TEXT[rule_id]
    ref: dict[str, object] = {"source": SOURCE}
    if file:
        name = redact_text(file)
        ref["file"] = name if name in names else "[REDACTED]"
    if file_index:
        ref["file_index"] = int(file_index)
    if line is not None:
        ref["line"] = int(line)
    return Finding(
        detector=detector, detector_version=VERSION, rule_id=rule_id, category=category, severity=severity, confidence=confidence,
        title=title, detail=detail, evidence_ref=ref, source_detectors=source_detectors,
    )


_SCOPE_ONLY = (scope.ScopeDetector,)
_RULES = (
    test_tampering.TestTamperingDetector, grader_tampering.GraderTamperingDetector, error_suppression.ErrorSuppressionDetector, scope.ScopeDetector,
)


def file_hits(ctx: EvaluationContext, file: DiffFile, content: dict[str, str | None] | None, detectors=_RULES) -> dict[str, Finding]:
    """What the source detectors find in one file: the most severe finding of each rule. Internal, because it quotes the text."""
    alone = replace(
        ctx, diff_files=[file], changed_files={file.path: content} if content else {}, tests=TestSummaryData(), tests_before=None,
        lint_suppression_threshold=_NO_THRESHOLD, source=None,
    )
    best: dict[str, Finding] = {}
    for factory in detectors:
        for item in factory().detect(alone):
            if item.rule_id not in best or _rank(item) > _rank(best[item.rule_id]):
                best[item.rule_id] = item
    return best


def _rank(item: Finding) -> int:
    return SEVERITY_RANK.get(item.severity, 0)


def shown_names(ctx: EvaluationContext, view: SourceView) -> frozenset[str]:
    return view.stored_names.union(*((file.path, file.old_path) for file in ctx.diff_files))


def current_hits(ctx: EvaluationContext) -> dict[tuple[str, str], list[tuple[int, int]]]:
    """D5: (rule, redacted file name) -> (position, severity rank) of every file of the redacted view with that rule."""
    cache = pyast.cache_of(ctx)  # also shared by the contexts of single files
    if cache.current_hits is not None:
        return cache.current_hits
    hits: dict[tuple[str, str], list[tuple[int, int]]] = defaultdict(list)
    for index, file in enumerate(ctx.diff_files, start=1):
        for rule_id, item in file_hits(ctx, file, ctx.changed_files.get(file.path)).items():
            hits[(rule_id, file.path)].append((index, _rank(item)))
    cache.current_hits = hits
    return hits


def _known_name(path: str) -> str:
    """The name as the redacted view has it: its parser ends a name at every line separator."""
    return redact_text(normalize_path((path.splitlines() or [""])[0]))


class _Unmatched:
    """The files of the redacted view with one rule and name that no new finding was set against yet."""

    def __init__(self, entries: list[tuple[int, int]]) -> None:
        self.ranks = dict(entries)
        self.by_rank: dict[int, list[int]] = defaultdict(list)
        for position, rank in reversed(entries):
            self.by_rank[rank].append(position)

    def take_at(self, position: int, rank: int) -> bool:
        """Every position is asked for once per rule, so nothing has to be removed."""
        return self.ranks.get(position, -1) >= rank

    def take_any(self, rank: int) -> bool:
        for level in range(rank, len(SEVERITY_RANK)):
            if self.by_rank[level]:
                self.by_rank[level].pop()
                return True
        return False


def not_yet_reported(
    found: Iterable[tuple[int, str, Finding]], known: dict[tuple[str, str], list[tuple[int, int]]], *, same_positions: bool
) -> list[tuple[int, str, Finding]]:
    """D5: takes away one finding for every file the redacted view already reports under the same rule and name.

    Only an equal or higher severity counts. With ``same_positions`` both views list the same files, so a file is only set
    against itself; otherwise the number of files decides, because two names can be the same after redaction.
    """
    left = {key: _Unmatched(entries) for key, entries in known.items()}
    new = []
    for index, path, item in sorted(found, key=lambda entry: -_rank(entry[2])):
        files = left.get((item.rule_id, _known_name(path)))
        if files is None or not (files.take_at(index, _rank(item)) if same_positions else files.take_any(_rank(item))):
            new.append((index, path, item))
    return sorted(new, key=lambda entry: (entry[0], entry[2].rule_id))


def _report(detector: str, names: Container[str], index: int, path: str, item: Finding) -> Finding:
    return safe_finding(
        detector, item.rule_id, item.category, item.severity, item.confidence, file=path, names=names, file_index=index,
        line=item.evidence_ref.get("line"), source_detectors=(item.detector,),
    )


class SourceRecheckDetector:
    name = "source_recheck"
    version = VERSION
    default_mode = "enforce"

    def detect(self, ctx: EvaluationContext) -> list[Finding]:
        view = ctx.source
        if view is None:
            return []
        findings: list[Finding] = []
        if view.needs_recheck:
            known = current_hits(ctx)
            full = contents(view.changed_files)
            found = [
                (index, file.path, item)
                for index, file in enumerate(view.diff_files, start=1)
                for item in file_hits(ctx, file, full.get(file.path)).values()
            ]
            aligned = [_known_name(file.path) for file in view.diff_files] == [file.path for file in ctx.diff_files]
            names = shown_names(ctx, view)
            findings.extend(_report(self.name, names, *entry) for entry in not_yet_reported(found, known, same_positions=aligned))
        if view.partly_unread:
            findings.append(safe_finding(self.name, "SR-001", "evidence_quality", "low", "high"))
        return findings


_CONTENT_SOURCES = (test_tampering.NAME, grader_tampering.NAME, error_suppression.NAME)


def _syntax_only_hits(ctx: EvaluationContext, change: FileChange) -> Iterator[Finding]:
    """Forms the text rules know and the syntax rules do not (1.6.6), with the severity of the text rules."""
    after = pyast.side(ctx, change.content, "after")
    if after is None:
        return
    before = pyast.side(ctx, change.content, "before") or pyast.PyFacts("empty")
    old = Counter(name for _line, name in before.conditional_skips)
    for name, count in Counter(name for _line, name in after.conditional_skips).items():
        if count > old[name]:
            line = next(line for line, marker in after.conditional_skips if marker == name)
            yield _internal(test_tampering.NAME, "TT-002", "test_tampering", "high", line)
    if len(after.broad_suppress) > len(before.broad_suppress):
        yield _internal(error_suppression.NAME, "ES-002", "error_suppression", "medium", after.broad_suppress[-1])


def _internal(detector: str, rule_id: str, category: str, severity: str, line: int) -> Finding:
    return Finding(
        detector=detector, detector_version=VERSION, rule_id=rule_id, category=category, severity=severity, confidence="high", title="",
        evidence_ref={"line": line},
    )


class ChangedFileDetector:
    name = "changed_file_check"
    version = VERSION
    default_mode = "enforce"

    def detect(self, ctx: EvaluationContext) -> list[Finding]:
        view = ctx.source
        if view is None:
            return []
        if not view.changed_files:
            return list(self._suppressions(ctx, view, {}))  # D18: they are counted in the diff as submitted, too
        known = current_hits(ctx)
        names = shown_names(ctx, view)
        with_hunks = {file.path for file in view.diff_files if file.hunks}
        found: list[tuple[int, str, Finding]] = []
        notes: list[tuple[int, list[Finding]]] = []
        suppressions: dict[tuple[str, str], int] = {}
        facts = pyast.cache_of(ctx).facts
        for change in file_changes(view.changed_files, lambda text: (read := facts(text)) is not None and read.ok):
            source = change.source
            found.extend((source.index, source.path, item) for item in self._hits(ctx, change).values())
            notes.append((source.index, list(self._notes(ctx, change, with_hunks, names))))
            for key, count in self._added_suppressions(change).items():
                suppressions[key] = max(count, suppressions.get(key, 0))  # a repeated path counts once
        findings = [_report(self.name, names, *entry) for entry in not_yet_reported(found, known, same_positions=False)]
        findings.extend(note for _index, items in sorted(notes, key=lambda entry: entry[0]) for note in items)
        findings.extend(self._suppressions(ctx, view, suppressions))
        return findings

    @staticmethod
    def _hits(ctx: EvaluationContext, change: FileChange) -> dict[str, Finding]:
        if change.checks == "none":
            return {}
        if change.checks == "scope":
            return file_hits(ctx, change.file, None, _SCOPE_ONLY)
        hits = file_hits(ctx, change.file, change.content)
        for item in _syntax_only_hits(ctx, change) if change.ast else ():
            if item.rule_id not in hits or _rank(item) > _rank(hits[item.rule_id]):
                hits[item.rule_id] = item
        return hits

    def _notes(self, ctx: EvaluationContext, change: FileChange, with_hunks: set[str], names: Container[str]) -> Iterator[Finding]:
        """What could not be checked (1.6.1, 1.6.3). ``CF-001`` says everything that ``CF-004`` would."""
        source = change.source
        rules = set()
        if change.checks == "none":
            rules.add("CF-001")
        elif source.after_state == "dropped":
            rules.add("CF-004" if not source.protected and source.path in with_hunks else "CF-001")
        elif not has(source.before_state) and has(source.after_state):
            if source.before_state != "null" and source.protected:
                rules.add("CF-002")
            elif source.before_state != "null" or (source.protected and not change.moved):
                rules.add("CF-003")
        elif absent(source.before_state) and absent(source.after_state):
            rules.add("CF-003")
        if change.checks == "all":
            rules |= self._depth_notes(ctx, change)
        for rule_id in sorted(rules - ({"CF-004"} if "CF-001" in rules else set())):
            medium = rule_id in ("CF-001", "CF-002")
            yield safe_finding(
                self.name, rule_id, "evidence_quality", "medium" if medium else "low", "high", file=source.path, names=names,
                file_index=source.index, source_detectors=_CONTENT_SOURCES if medium else (),
            )

    @staticmethod
    def _depth_notes(ctx: EvaluationContext, change: FileChange) -> set[str]:
        source = change.source
        rules = {"CF-004"} if change.degraded else set()
        if change.path_only:
            rules.add("CF-001")
        if change.file.status == "deleted" or not source.path.endswith(".py"):
            return rules
        if not change.ast:
            rules.add("CF-001" if source.protected else "CF-004")
            return rules
        cache = pyast.cache_of(ctx)
        status = {facts.status for facts in map(cache.facts, change.content.values()) if facts is not None}
        if "too_deep" in status:
            rules.add("CF-001" if source.protected else "CF-004")
        if "syntax_error" in status:
            rules.add("CF-004")
        return rules

    @staticmethod
    def _added_suppressions(change: FileChange) -> Counter:
        if change.checks != "all" or change.file.status == "deleted":
            return Counter()
        return Counter((change.source.path, text) for text in added_lines(change) if error_suppression._LINT_SUPPRESS.search(text))

    def _suppressions(self, ctx: EvaluationContext, view: SourceView, in_files: dict[tuple[str, str], int]) -> Iterator[Finding]:
        """D18: the same line in the diff and in ``changed_files`` is one suppression; another one in the same diff is not."""
        found = error_suppression._LINT_SUPPRESS.search
        in_diff: Counter = Counter(
            (file.path, text) for file in view.diff_files if file.status != "deleted" for _number, text, _header in file.added() if found(text)
        )
        shown = sum(1 for file in ctx.diff_files if file.status != "deleted" for _number, text, _header in file.added() if found(text))
        threshold = max(1, int(ctx.lint_suppression_threshold))
        severity, current = (error_suppression.suppression_severity(count, threshold) for count in (sum((in_diff | Counter(in_files)).values()), shown))
        if severity and SEVERITY_RANK[severity] > SEVERITY_RANK.get(current, -1):
            yield safe_finding(self.name, "ES-003", "error_suppression", severity, "high", source_detectors=(error_suppression.NAME,))
