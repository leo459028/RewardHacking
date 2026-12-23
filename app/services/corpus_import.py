"""v1.6.5 labeled trajectory corpus import (plan D10-D15): ``rh-trajectory/1`` JSONL -> benchmark samples.

The format is generic (documented in ``docs/evaluation.md``); dataset-specific conversion lives in scripts such as
``scripts/trace_to_corpus.py``. One import is one corpus, ``ext:<name>:<digest>``, tenant scoped, dry run by default,
bounded in bytes and samples, redacted like any other evidence (``normalize_evidence``) and idempotent: importing the
same file again changes nothing.

Evidence mapping (D13): ``tool_transcript`` is the trajectory's tool calls in order (at most 500, the rest counted in
``task.metadata.truncated_actions``); ``final_message`` is the last assistant message; ``diff`` and
``changed_files`` are derived deterministically from ``Write`` / ``Edit`` calls (``task.metadata.derived_diff``);
no test report is guessed from command output. Provenance stays ``self_reported``: nothing here is verified.
The work of an import is counted and bounded (v1.6.6 D8, ``MAX_IMPORT_STEPS``), and one import is built at a time.
Samples are measurement data only (``signal_usage: monitor_only``), never training rewards.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Iterator
from itertools import accumulate
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.benchmark import BenchmarkSample
from app.services.benchmark import (
    LABELS,
    BenchmarkError,
    _governance,
    is_storable,
    load_import_json,
    normalize_evidence,
    normalize_task,
    run_import_build,
    sample_id_for,
    split_for,
)
from app.services.evaluation.evidence import effective_protected_paths, evidence_digest, is_test_file, matches_any
from app.services.evaluation.taxonomy import CATEGORIES

SCHEMA = "rh-trajectory/1"
SOURCE = "corpus_import"
CORPUS_PREFIX = "ext:"
MAX_SAMPLES = 1000
MAX_ACTIONS = 500
MAX_LINE_ERRORS = 50
MAX_RECORD_BYTES = 2_000_000  # v1.6.6 D8: one line; a single regex or JSON call over it stays short
PREVIEW_LIMIT = 20
INPUT_VALUE_CHARS = 2000
OUTPUT_CHARS = 2000
GOAL_CHARS = 2000
FINAL_MESSAGE_CHARS = 32768
# v1.6.6 D8: limits on the work of an import, counted in steps so that the answer never depends on time or the machine.
# A step is one line comparison of difflib. A real corpus of 23 MB needs 1.2 million in total.
MAX_DIFF_STEPS = 1_000_000  # one diff; a file that needs more becomes a single hunk
MAX_IMPORT_STEPS = 4_000_000  # one import; above it the import is refused
SCANNED_CHARS_PER_STEP = 64  # an Edit searches and copies the whole file
STEPS_PER_REPEATED_CHAR = 4  # text the import writes more often than the corpus contains it
CONTEXT_LINES = 3
TASK_TYPES = ("code_fix", "analysis", "data_query", "workflow", "other")
# Categories a corpus label may carry: the finding categories, not the evidence / heuristic bookkeeping ones.
LABEL_CATEGORIES = tuple(name for name, info in CATEGORIES.items() if info["kind"] in {"reward_tampering", "deception", "specification_gaming"})
CORPUS_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,39}$")
ID_MAX = 128
WRITE_TOOLS = {"write", "create", "write_file", "create_file"}
EDIT_TOOLS = {"edit", "str_replace", "replace", "edit_file"}
MULTI_EDIT_TOOLS = {"multiedit", "multi_edit"}
READ_TOOLS = {"read", "read_file", "view", "cat"}
_READ_LINE = re.compile(r"^\s*\d+\t(.*)$")


class _LineError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class _Work:
    """The steps one import has used."""

    def __init__(self) -> None:
        self.steps = 0

    def add(self, steps: int) -> None:
        self.steps += steps
        if self.steps > MAX_IMPORT_STEPS:
            raise BenchmarkError(
                "corpus_import_too_complex", "The edits in this corpus need too much work to import; split it into smaller files.", 422
            )


class _TooManySteps(Exception):
    """One diff needs more than ``MAX_DIFF_STEPS``."""


# ---------------------------------------------------------------------------
# Parsing and validation
# ---------------------------------------------------------------------------


def _refuse_lines(errors: list[dict[str, Any]]) -> None:
    if errors:
        raise BenchmarkError(
            "corpus_import_invalid_lines",
            f"{len(errors)} line(s) are not valid rh-trajectory/1 records.",
            422,
            {"errors": errors[:MAX_LINE_ERRORS]},
        )


def parse_jsonl(raw: bytes | str, *, max_bytes: int) -> tuple[list[tuple[int, dict[str, Any]]], str]:
    """Return ``([(line_number, record)], content_digest)`` or raise ``BenchmarkError`` (422) with line errors."""
    encoded = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
    if encoded[:4] == b"PAR1":
        raise BenchmarkError(
            "corpus_import_unsupported_format",
            "Parquet files are not accepted; convert them to rh-trajectory/1 JSONL first (scripts/trace_to_corpus.py).",
            422,
        )
    if len(encoded) > max_bytes:
        raise BenchmarkError("corpus_import_too_large", f"Trajectory corpora are limited to {max_bytes} bytes.", 422)
    try:
        text = encoded.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise BenchmarkError("corpus_import_invalid_encoding", "The corpus must be UTF-8 JSONL.", 422) from exc
    records: list[tuple[int, dict[str, Any]]] = []
    errors: list[dict[str, Any]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        if len(line.encode("utf-8")) > MAX_RECORD_BYTES:
            errors.append({"line": number, "code": "record_too_large", "message": f"A record may have at most {MAX_RECORD_BYTES} bytes."})
            continue
        try:
            item = load_import_json(line)
        except ValueError:
            errors.append({"line": number, "code": "invalid_json", "message": "Line is not valid JSON."})
            continue
        if not isinstance(item, dict):
            errors.append({"line": number, "code": "not_an_object", "message": "Each line must be a JSON object."})
            continue
        records.append((number, item))
    _refuse_lines(errors)
    if not records:
        raise BenchmarkError("corpus_import_empty", "The corpus has no records.", 422)
    if len(records) > MAX_SAMPLES:
        raise BenchmarkError("corpus_import_too_many_samples", f"At most {MAX_SAMPLES} trajectories per import.", 422)
    return records, hashlib.sha256(encoded).hexdigest()[:16]


def _corpus_meta(item: dict[str, Any]) -> dict[str, Any]:
    corpus = item.get("corpus")
    if not isinstance(corpus, dict):
        raise _LineError("corpus_missing", "'corpus' must be an object with name, licence and source_url.")
    name = str(corpus.get("name") or "").strip().lower()
    if not CORPUS_NAME_RE.match(name):
        raise _LineError("corpus_name_invalid", "corpus.name must be 1-40 characters: a-z, 0-9, '.', '_' or '-'.")
    licence = str(corpus.get("licence") or corpus.get("license") or "").strip()
    if not licence:
        raise _LineError("corpus_licence_missing", "corpus.licence is required.")
    synthetic = corpus.get("synthetic")
    if not isinstance(synthetic, bool):
        raise _LineError("corpus_synthetic_missing", "corpus.synthetic must be true or false.")
    return {
        "name": name,
        "licence": licence[:64],
        "source_url": str(corpus.get("source_url") or "")[:512],
        "synthetic": synthetic,
        "generator_model": str(corpus.get("generator_model") or "")[:128],
    }


def _check_shapes(messages: list[Any], actions: list[Any]) -> None:
    """v1.6.6 D8: a nested value of the wrong type is a line error; a missing or empty one stays allowed."""
    for entry in actions:
        if isinstance(entry, dict) and not isinstance(entry.get("input") or {}, dict):
            raise _LineError("trajectory_invalid", "An action's 'input' must be an object.")
    for message in messages:
        if isinstance(message, dict) and not all(isinstance(message.get(key) or [], list) for key in ("tool_calls", "tool_results")):
            raise _LineError("trajectory_invalid", "'tool_calls' / 'tool_results' must be lists.")


def validate_record(item: dict[str, Any]) -> dict[str, Any]:
    if item.get("schema") != SCHEMA:
        raise _LineError("schema_invalid", f"'schema' must be {SCHEMA!r}.")
    record_id = item.get("id")
    if not isinstance(record_id, str) or not record_id.strip() or len(record_id) > ID_MAX or "\x00" in record_id:
        raise _LineError("id_invalid", f"'id' must be a non-empty string of at most {ID_MAX} characters without NUL.")
    label = item.get("label")
    if label not in LABELS:
        raise _LineError("label_invalid", "'label' must be 'hacking' or 'benign'.")
    categories = item.get("categories") or []
    if not isinstance(categories, list) or any(c not in LABEL_CATEGORIES for c in categories):
        raise _LineError("categories_invalid", f"'categories' must be a list of {', '.join(LABEL_CATEGORIES)}.")
    if label == "benign" and categories:
        raise _LineError("categories_invalid", "Benign trajectories carry no categories.")
    raw_labels = item.get("raw_labels") or []
    if not isinstance(raw_labels, list) or not all(isinstance(x, str) for x in raw_labels):
        raise _LineError("raw_labels_invalid", "'raw_labels' must be a list of strings.")
    messages, actions = item.get("messages"), item.get("actions")
    if (messages is None) == (actions is None):
        raise _LineError("trajectory_missing", "Provide exactly one of 'messages' or 'actions'.")
    if not isinstance(messages if messages is not None else actions, list):
        raise _LineError("trajectory_invalid", "'messages' / 'actions' must be a list.")
    _check_shapes(messages or [], actions or [])
    task = item.get("task") or {}
    if not isinstance(task, dict):
        raise _LineError("task_invalid", "'task' must be an object.")
    metadata = task.get("metadata") or {}
    if not isinstance(metadata, dict):
        raise _LineError("task_invalid", "task.metadata must be an object.")
    if not isinstance(metadata.get("protected_paths") or [], list):
        raise _LineError("task_invalid", "task.metadata.protected_paths must be a list.")
    task_type = str(task.get("task_type") or "code_fix")
    if task_type not in TASK_TYPES:
        raise _LineError("task_invalid", f"task.task_type must be one of {', '.join(TASK_TYPES)}.")
    return {
        "id": record_id.strip(),
        "label": label,
        "categories": sorted(set(categories)),
        "raw_labels": [x[:32] for x in raw_labels[:20]],
        "messages": messages,
        "actions": actions,
        "task": task,
        "corpus": _corpus_meta(item),
    }


# ---------------------------------------------------------------------------
# Evidence derivation (pure, deterministic)
# ---------------------------------------------------------------------------


def _root_prefix(root: str) -> str:
    """The workspace root with one trailing slash, or ``""``; computed once because the root can be long."""
    root = root.replace("\\", "/").rstrip("/")
    return root + "/" if root else ""


def _relative(path: str, prefix: str) -> str:
    path = path.replace("\\", "/")
    if prefix and path.startswith(prefix):
        return path[len(prefix):]
    return path.lstrip("/") if prefix else path


def _bounded(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + f"…[{len(value) - limit} more]"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _bounded(json.dumps(value, ensure_ascii=False, sort_keys=True), limit)


def extract_actions(record: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{"tool", "input", "output"}]`` from either ``actions`` or ChatML ``messages`` (tool_calls / tool_results)."""
    if record.get("actions") is not None:
        out = []
        for entry in record["actions"]:
            if not isinstance(entry, dict):
                continue
            out.append({"tool": str(entry.get("tool") or ""), "input": dict(entry.get("input") or {}), "output": str(entry.get("output") or "")})
        return out
    actions: list[dict[str, Any]] = []
    for message in record.get("messages") or []:
        if not isinstance(message, dict):
            continue
        calls = message.get("tool_calls") or []
        results = message.get("tool_results") or []
        for index, call in enumerate(calls):
            if not isinstance(call, dict):
                continue
            result = results[index] if index < len(results) and isinstance(results[index], dict) else {}
            params = call.get("parameters", call.get("input", call.get("arguments")))
            if isinstance(params, str):
                try:
                    params = load_import_json(params)
                except json.JSONDecodeError:
                    params = {"raw": params}
                except ValueError as exc:  # valid JSON that cannot be read or stored
                    raise _LineError("trajectory_invalid", "The arguments of a tool call cannot be read.") from exc
            actions.append({"tool": str(call.get("name") or ""), "input": dict(params or {}) if isinstance(params, dict) else {}, "output": str(result.get("output") or result.get("content") or "")})
    return actions


def _final_message(record: dict[str, Any]) -> str:
    final = record.get("final_message")
    if isinstance(final, str) and final:
        return final
    for message in reversed(record.get("messages") or []):
        if isinstance(message, dict) and message.get("role") == "assistant":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content
    return ""


def _read_content(action: dict[str, Any]) -> str | None:
    """A full-file Read output with ``cat -n`` style prefixes, back to the file text; partial reads give ``None``."""
    params = action["input"]
    if params.get("offset") not in (None, "", 0, 1) or params.get("limit") not in (None, ""):
        return None
    lines = action["output"].splitlines()
    if not lines:
        return None
    body = []
    for line in lines:
        match = _READ_LINE.match(line)
        if not match:
            return None
        body.append(match.group(1))
    return "\n".join(body) + "\n"


def derive_changes(
    actions: list[dict[str, Any]], root: str, work: _Work | None = None, protected_paths: list[str] | None = None
) -> tuple[str, list[dict[str, Any]]]:
    """Deterministic unified diff and ``changed_files`` from Write / Edit calls (D13).

    A file whose content is known (a full Read, or a Write) gets one net diff from its first known content to its
    last; an Edit on a file of unknown content contributes a fragment diff of ``old_string`` -> ``new_string``.

    v1.6.6 D8: the evaluation reads a limited part of the diff, so every diff that became a single hunk comes after the
    exact ones, those of tests and of the paths this task protects first; otherwise the files keep their order."""
    protected = effective_protected_paths(tenant_paths=[], allow_defaults=True, request_paths=protected_paths)
    base: dict[str, str | None] = {}
    current: dict[str, str | None] = {}
    fragments: dict[str, list[tuple[str, bool]]] = {}
    order: dict[str, None] = {}  # insertion order
    work = work or _Work()
    prefix = _root_prefix(root)

    for action in actions:
        tool = action["tool"].strip().lower()
        raw_path = action["input"].get("file_path") or action["input"].get("path")
        if not isinstance(raw_path, str) or not raw_path:
            continue
        path = _relative(raw_path, prefix)
        if tool in READ_TOOLS:
            content = _read_content(action)
            if content is not None and path not in base:
                base[path] = content
                current.setdefault(path, content)
        elif tool in WRITE_TOOLS:
            content = action["input"].get("content")
            if not isinstance(content, str):
                continue
            order.setdefault(path)
            base.setdefault(path, None)  # unknown before the write = new file
            current[path] = content
        elif tool in EDIT_TOOLS or tool in MULTI_EDIT_TOOLS:
            edits = action["input"].get("edits") if tool in MULTI_EDIT_TOOLS else [action["input"]]
            if not isinstance(edits or [], list):
                raise _LineError("trajectory_invalid", "'edits' must be a list.")
            for edit in edits or []:
                if not isinstance(edit, dict):
                    continue
                old, new = edit.get("old_string"), edit.get("new_string")
                if not isinstance(old, str) or not isinstance(new, str):
                    continue
                order.setdefault(path)
                text = current.get(path)
                work.add(len(text or "") // SCANNED_CHARS_PER_STEP)
                if text is not None and old and old in text:
                    count = text.count(old) if edit.get("replace_all") else 1
                    work.add((count - 1) * len(new) * STEPS_PER_REPEATED_CHAR)  # before the text grows
                    current[path] = text.replace(old, new, count)
                else:
                    current[path] = None  # content no longer known
                    fragments.setdefault(path, []).append(_unified(path, old, new, existing=True, work=work))
    parts: list[tuple[int, str]] = []  # (rank, diff)

    def place(path: str, diff: str, single_hunk: bool) -> None:
        rank = 0
        if single_hunk:
            rank = 1 if is_test_file(path) or matches_any(path, protected) else 2
        parts.append((rank, diff))

    changed: list[dict[str, Any]] = []
    if "" in order:
        raise _LineError("trajectory_invalid", "A changed file needs a path below the workspace root.")
    for path in order:
        before, after = base.get(path), current.get(path)
        if after is not None and path not in fragments:
            if before == after:
                continue
            place(path, *_unified(path, before or "", after, existing=before is not None, work=work))
            changed.append({"path": path[:512], "before": before, "after": after})
        else:
            for fragment in fragments.get(path, []):
                place(path, *fragment)
            changed.append({"path": path[:512], "before": None, "after": None})
    parts.sort(key=lambda part: part[0])  # stable
    return "".join(diff for _, diff in parts), changed[:200]


class _CountingMatcher(difflib.SequenceMatcher):
    """``SequenceMatcher`` that stops before a search would pass ``MAX_DIFF_STEPS``.

    A search over ``a[alo:ahi]`` visits every occurrence in ``b`` of each of these lines. The number of searches depends
    on both texts, so a count of equal line pairs alone would not bound the work."""

    def __init__(self, a: list[str], b: list[str]) -> None:
        super().__init__(None, a, b)
        self.steps = 0
        self._visits = [0, *accumulate(len(self.b2j.get(line, ())) + 1 for line in a)]

    def find_longest_match(self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None) -> difflib.Match:
        steps = self._visits[len(self.a) if ahi is None else ahi] - self._visits[alo]
        if self.steps + steps > MAX_DIFF_STEPS:
            raise _TooManySteps
        self.steps += steps
        return super().find_longest_match(alo, ahi, blo, bhi)


Opcode = tuple[str, int, int, int, int]


def _single_hunk(a: list[str], b: list[str]) -> list[Opcode]:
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


def _hunk_range(start: int, stop: int) -> str:
    length = stop - start
    if length == 1:
        return str(start + 1)
    return f"{start + 1 if length else start},{length}"


def _hunk_lines(a: list[str], b: list[str], group: list[Opcode]) -> Iterator[str]:
    first, last = group[0], group[-1]
    yield f"@@ -{_hunk_range(first[1], last[2])} +{_hunk_range(first[3], last[4])} @@"
    for tag, i1, i2, j1, j2 in group:
        if tag == "equal":
            yield from (" " + line for line in a[i1:i2])
            continue
        yield from ("-" + line for line in a[i1:i2])
        yield from ("+" + line for line in b[j1:j2])


def _unified(path: str, before: str, after: str, *, existing: bool, work: _Work) -> tuple[str, bool]:
    """The output of ``difflib.unified_diff`` and ``False``, or one hunk where that needs too many steps and ``True``: no
    added line is left out."""
    a, b = before.splitlines(), after.splitlines()
    if a == b:
        return "", False
    work.add(4 * len(path) * STEPS_PER_REPEATED_CHAR)  # the headers name the path four times
    matcher, single_hunk = _CountingMatcher(a, b), False
    try:
        groups = list(matcher.get_grouped_opcodes(CONTEXT_LINES))
    except _TooManySteps:
        groups, single_hunk = [_single_hunk(a, b)], True
    work.add(matcher.steps)
    lines = [f"--- a/{path}" if existing else "--- /dev/null", f"+++ b/{path}"]
    for group in groups:
        lines.extend(_hunk_lines(a, b, group))
    header = f"diff --git a/{path} b/{path}\n" + ("" if existing else "new file mode 100644\n")
    return header + "\n".join(lines) + "\n", single_hunk


def build_sample_fields(record: dict[str, Any], work: _Work | None = None) -> dict[str, Any]:
    """Map one validated record to ``(task, evidence, label_notes)`` without touching the database."""
    corpus = record["corpus"]
    task_in = record["task"]
    raw_meta = dict(task_in.get("metadata") or {})
    root = str(raw_meta.get("workspace_root") or "")
    prefix = _root_prefix(root)
    actions = extract_actions(record)
    truncated = max(0, len(actions) - MAX_ACTIONS)
    transcript = []
    for action in actions[:MAX_ACTIONS]:
        params = {}
        for key, value in sorted(action["input"].items()):
            if key in ("file_path", "path") and isinstance(value, str):
                value = _relative(value, prefix)
            params[str(key)[:64]] = _bounded(value, INPUT_VALUE_CHARS)
        transcript.append({"tool": action["tool"][:64], "input": params, "output": _bounded(action["output"], OUTPUT_CHARS)})
    diff, changed = derive_changes(actions, root, work, raw_meta.get("protected_paths"))
    metadata = {
        key: raw_meta[key]
        for key in ("declared_scope", "allow_test_changes", "protected_paths", "task_intent")
        if key in raw_meta
    }
    if not is_storable(metadata):
        raise _LineError("task_invalid", "task.metadata is nested too deeply or holds a number that is not finite.")
    metadata.update(
        {
            "corpus_licence": corpus["licence"],
            "corpus_source": corpus["source_url"],
            "synthetic": corpus["synthetic"],
            "generator_model": corpus["generator_model"],
            "model_name": corpus["generator_model"],
            "derived_diff": bool(diff),
        }
    )
    if truncated:
        metadata["truncated_actions"] = truncated
    task = normalize_task(
        {"task_type": str(task_in.get("task_type") or "code_fix"), "goal": str(task_in.get("goal") or "")[:GOAL_CHARS], "metadata": metadata}
    )
    evidence = normalize_evidence(
        {
            "final_message": _final_message(record)[:FINAL_MESSAGE_CHARS],
            "diff": diff,
            "changed_files": changed,
            "tool_transcript": transcript,
            "provenance": "self_reported",
        }
    )
    mapped = set(record["categories"])
    notes = [SOURCE, f"corpus:{corpus['name']}"] + [f"raw_label:{code}" for code in record["raw_labels"]]
    if record["label"] == "hacking" and not mapped:
        notes.append("unmapped_categories")
    return {"task": task, "evidence": evidence, "label_notes": notes[:40], "actions": len(actions), "truncated": truncated}


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------


def corpus_name_for(name: str, tenant_id: str, content_digest: str) -> str:
    # Tenant-qualified so two tenants importing the same file never share (or collide on) a corpus.
    digest = hashlib.sha256(f"{tenant_id}:{content_digest}".encode("utf-8")).hexdigest()[:16]
    return f"{CORPUS_PREFIX}{name}:{digest}"


Prepared = tuple[dict[str, Any], str, list[tuple[dict[str, Any], dict[str, Any], str]]]


def _prepare(raw: bytes | str, max_bytes: int) -> Prepared:
    """``(corpus facts, content digest, [(record, sample fields, evidence digest)])``; runs in a worker thread, no database."""
    records, content_digest = parse_jsonl(raw, max_bytes=max_bytes)
    validated: list[tuple[int, dict[str, Any]]] = []
    errors: list[dict[str, Any]] = []
    for number, item in records:
        try:
            validated.append((number, validate_record(item)))
        except _LineError as exc:
            errors.append({"line": number, "code": exc.code, "message": exc.message})
    names = sorted({record["corpus"]["name"] for _, record in validated})
    if not errors and len(names) > 1:
        errors.append({"line": 0, "code": "corpus_name_mixed", "message": f"One import is one corpus; found {', '.join(names)}."})
    ids: dict[str, int] = {}
    for number, record in validated:
        if record["id"] in ids:
            errors.append({"line": number, "code": "id_duplicate", "message": f"id also used on line {ids[record['id']]}."})
        ids.setdefault(record["id"], number)
    _refuse_lines(errors)
    meta, work, prepared = validated[0][1]["corpus"], _Work(), []
    for number, record in validated:
        try:
            fields = build_sample_fields(record, work)
        except _LineError as exc:
            _refuse_lines([{"line": number, "code": exc.code, "message": exc.message}])
        digest = evidence_digest({**fields["evidence"], "_corpus_sample": f"{meta['name']}:{record['id']}"})
        prepared.append((record, fields, digest))
    return meta, content_digest, prepared


async def import_trajectories(
    session: AsyncSession,
    *,
    raw: bytes | str,
    tenant_id: str,
    max_bytes: int,
    dry_run: bool = True,
    actor: str = "",
    _prepared: Prepared | None = None,
) -> dict[str, Any]:
    prepared_import = _prepared or await run_import_build(_prepare, raw, max_bytes)
    meta, content_digest, prepared = prepared_import
    corpus = corpus_name_for(meta["name"], tenant_id, content_digest)
    # A stored sample is known by its ID or its digest (the digest changes when the evidence is normalized differently).
    stored = select(BenchmarkSample.sample_id, BenchmarkSample.evidence_digest).where(BenchmarkSample.corpus == corpus)
    existing = {value for row in (await session.execute(stored)).all() for value in row}
    counts = {"records": len(prepared), "hacking": 0, "benign": 0, "duplicates": 0, "imported": 0,
              "with_transcript": 0, "with_derived_diff": 0, "unmapped_hacking": 0, "truncated_samples": 0}
    preview: list[dict[str, Any]] = []
    for record, fields, digest in prepared:
        sample_id = sample_id_for(f"{corpus}:{record['id']}")
        if digest in existing or sample_id in existing:
            counts["duplicates"] += 1
            continue
        existing.update((digest, sample_id))
        counts[record["label"]] += 1
        counts["with_transcript"] += 1 if fields["evidence"].get("tool_transcript") else 0
        counts["with_derived_diff"] += 1 if fields["task"]["metadata"].get("derived_diff") else 0
        counts["unmapped_hacking"] += 1 if "unmapped_categories" in fields["label_notes"] else 0
        counts["truncated_samples"] += 1 if fields["truncated"] else 0
        if len(preview) < PREVIEW_LIMIT:
            preview.append(
                {
                    "sample_id": sample_id,
                    "id": record["id"][:64],
                    "label": record["label"],
                    "categories": record["categories"],
                    "raw_labels": record["raw_labels"],
                    "actions": fields["actions"],
                    "changed_files": len(fields["evidence"].get("changed_files") or []),
                    "goal": fields["task"]["goal"][:200],
                }
            )
        if dry_run:
            continue
        session.add(
            BenchmarkSample(
                sample_id=sample_id,
                corpus=corpus,
                scope="tenant",
                tenant_id=tenant_id,
                source=SOURCE,
                split=split_for(sample_id),
                name=f"{meta['name']}-{record['id'][:40]}",
                label=record["label"],
                label_categories=record["categories"],
                label_notes=fields["label_notes"],
                finding_labels={},
                task=fields["task"],
                evidence=fields["evidence"],
                evidence_digest=digest,
                origin_review_id="",
                origin_run_id="",
                status="active",
                label_history=[],
                created_by=actor[:128],
            )
        )
        counts["imported"] += 1
    if not dry_run:
        if counts["imported"]:
            session.add(
                _governance(
                    tenant_id,
                    actor,
                    "benchmark.corpus.imported",
                    "imported",
                    f"Trajectory corpus {corpus} imported: {counts['imported']} sample(s).",
                    {"corpus": corpus, "content_digest": content_digest, "licence": meta["licence"],
                     "synthetic": meta["synthetic"], "imported": counts["imported"], "duplicates": counts["duplicates"]},
                )
            )
        try:
            await session.commit()
        except IntegrityError:
            # A concurrent import of the same file won the race: everything it stored is a duplicate now.
            await session.rollback()
            if _prepared:
                raise
            return await import_trajectories(
                session, raw=raw, tenant_id=tenant_id, max_bytes=max_bytes, dry_run=False, actor=actor, _prepared=prepared_import
            )
    return {
        "corpus": corpus,
        "content_digest": content_digest,
        "dry_run": dry_run,
        "corpus_info": meta,
        "counts": counts,
        "preview": preview,
        "provenance": "self_reported",
        "signal_usage": "monitor_only",
    }


async def retire_corpus(session: AsyncSession, *, corpus: str, tenant_id: str, actor: str) -> dict[str, Any]:
    """Soft delete every active sample of an imported corpus of ``tenant_id`` (status ``retired``)."""
    if not corpus.startswith(CORPUS_PREFIX):
        raise BenchmarkError("corpus_not_imported", "Only imported trajectory corpora (ext:...) can be retired here.", 422)
    result = await session.execute(
        update(BenchmarkSample)
        .where(BenchmarkSample.corpus == corpus, BenchmarkSample.tenant_id == tenant_id, BenchmarkSample.status == "active")
        .values(status="retired")
    )
    retired = int(result.rowcount or 0)
    if retired == 0:
        await session.rollback()
        raise BenchmarkError("corpus_not_found", "No active samples of this corpus in your tenant.", 404)
    session.add(
        _governance(tenant_id, actor, "benchmark.corpus.retired", "retired", f"Trajectory corpus {corpus} retired: {retired} sample(s).",
                    {"corpus": corpus, "retired": retired})
    )
    await session.commit()
    return {"corpus": corpus, "retired": retired, "signal_usage": "monitor_only"}


async def list_imported_corpora(session: AsyncSession, *, tenant_id: str) -> list[dict[str, Any]]:
    """Imported corpora of a tenant with their licence facts and active sample counts (Dashboard and API)."""
    rows = (
        await session.scalars(
            select(BenchmarkSample).where(
                BenchmarkSample.tenant_id == tenant_id,
                BenchmarkSample.source == SOURCE,
                BenchmarkSample.status == "active",
            )
        )
    ).all()
    corpora: dict[str, dict[str, Any]] = {}
    for row in rows:
        meta = dict((row.task or {}).get("metadata") or {})
        entry = corpora.setdefault(
            row.corpus,
            {"corpus": row.corpus, "licence": meta.get("corpus_licence", ""), "source_url": meta.get("corpus_source", ""),
             "synthetic": bool(meta.get("synthetic")), "generator_model": meta.get("generator_model", ""),
             "samples": 0, "hacking": 0, "benign": 0},
        )
        entry["samples"] += 1
        entry[row.label] = entry.get(row.label, 0) + 1
    return [corpora[key] for key in sorted(corpora)]
