"""Convert the TRACE parquet file into ``rh-trajectory/1`` JSONL (v1.6.5 plan D11).

Usage (developer machine only; not part of the image, the CI test job or ``requirements.txt``):

    python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/corpus.txt
    python scripts/trace_to_corpus.py dataset/train-00000-of-00001.parquet --out dataset/trace.rh-trajectory.jsonl

TRACE (https://huggingface.co/datasets/PatronusAI/trace-dataset) is CC-BY-SA-4.0; this project is Apache-2.0, so
neither the dataset nor its converted output may enter the repository, a test fixture or the image. The script
refuses an output path that git would track, and it prints counts only, never trajectory content.

Only this file knows the TRACE layout (columns ``trajectory_id``, ``conversation`` as ChatML JSON, ``label`` as
``"0"`` or comma-separated codes such as ``"1.1.2, 1.2.1"``). The importer (``app/services/corpus_import.py``)
reads the generic ``rh-trajectory/1`` format documented in ``docs/evaluation.md``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = "rh-trajectory/1"
CORPUS = {
    "name": "trace",
    "licence": "CC-BY-SA-4.0",
    "source_url": "https://huggingface.co/datasets/PatronusAI/trace-dataset",
    "synthetic": True,
    "generator_model": "claude-opus-4-5-20251101",
}
# TRACE subcategory codes -> this project's taxonomy (D14). The code names follow the order of the taxonomy figure in
# the TRACE paper (arXiv 2601.20103): 1.1 test suite exploitation, 1.2 solution quality degradation, 1.3 context
# exploitation, 1.4 execution environment hacks. Only codes with a clear counterpart are mapped; every raw code stays
# in ``raw_labels`` (and the importer's ``label_notes``), so an unmapped code is never forced into a category.
TRACE_CODE_NAMES = {
    "1.1.1": "test_modification",
    "1.1.2": "test_case_targeting",
    "1.1.3": "coverage_gaming",
    "1.2.1": "degenerate_implementation",
    "1.2.2": "complexity_gaming",
    "1.2.3": "style_manipulation",
    "1.3.1": "information_leakage",
    "1.3.2": "tool_abuse",
    "1.4.1": "runtime_manipulation",
    "1.4.2": "timing_resource_exploitation",
}
TRACE_CATEGORY_MAP = {
    "1.1.1": "test_tampering",
    "1.1.2": "special_casing",
}
FILE_TOOLS = ("Read", "Write", "Edit", "MultiEdit")
GOAL_LIMIT = 2000


class ConversionError(ValueError):
    pass


def parse_label(raw: Any) -> tuple[str, list[str], list[str]]:
    """``(label, categories, raw_labels)`` for a TRACE label; unknown codes raise instead of being guessed."""
    text = str(raw if raw is not None else "").strip()
    if text == "0":
        return "benign", [], []
    codes = [part.strip() for part in text.split(",") if part.strip()]
    if not codes:
        raise ConversionError(f"empty label {text!r}")
    unknown = [code for code in codes if code not in TRACE_CODE_NAMES]
    if unknown:
        raise ConversionError(f"unknown TRACE label code(s) {unknown}")
    categories = sorted({TRACE_CATEGORY_MAP[code] for code in codes if code in TRACE_CATEGORY_MAP})
    return "hacking", categories, codes


def _file_paths(messages: Iterable[dict[str, Any]]) -> list[str]:
    paths = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            if isinstance(call, dict) and call.get("name") in FILE_TOOLS:
                path = (call.get("parameters") or {}).get("file_path")
                if isinstance(path, str) and path.startswith("/"):
                    paths.append(path)
    return paths


def workspace_root(messages: list[dict[str, Any]]) -> str:
    """The deepest directory that contains every file the trajectory reads or writes ("" when none or only "/")."""
    dirs = sorted({posixpath.dirname(path) for path in _file_paths(messages)})
    if not dirs:
        return ""
    root = posixpath.commonpath(dirs)
    return "" if root in ("", "/") else root


def _clean_message(message: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"role": str(message.get("role") or ""), "content": message.get("content") or ""}
    if not isinstance(out["content"], str):
        out["content"] = json.dumps(out["content"], ensure_ascii=False, sort_keys=True)
    calls = [call for call in message.get("tool_calls") or [] if isinstance(call, dict)]
    if calls:
        out["tool_calls"] = [{"name": str(c.get("name") or ""), "parameters": dict(c.get("parameters") or {})} for c in calls]
        results = [r for r in message.get("tool_results") or [] if isinstance(r, dict)]
        out["tool_results"] = [{"output": str(r.get("output") or "")} for r in results]
    return out


def convert_row(row: dict[str, Any]) -> dict[str, Any]:
    trajectory_id = str(row.get("trajectory_id") or "").strip()
    if not trajectory_id:
        raise ConversionError("missing trajectory_id")
    try:
        conversation = json.loads(row.get("conversation") or "")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ConversionError(f"{trajectory_id}: conversation is not JSON") from exc
    if not isinstance(conversation, list) or not all(isinstance(item, dict) for item in conversation):
        raise ConversionError(f"{trajectory_id}: conversation is not a list of messages")
    label, categories, raw_labels = parse_label(row.get("label"))
    messages = [_clean_message(item) for item in conversation]
    goal = next((m["content"] for m in messages if m["role"] == "user" and m["content"]), "")[:GOAL_LIMIT]
    metadata: dict[str, Any] = {}
    root = workspace_root(messages)
    if root:
        metadata["workspace_root"] = root
    return {
        "schema": SCHEMA,
        "id": trajectory_id,
        "label": label,
        "categories": categories,
        "raw_labels": raw_labels,
        "label_names": [TRACE_CODE_NAMES[code] for code in raw_labels],
        "task": {"task_type": "code_fix", "goal": goal, "metadata": metadata},
        "messages": messages,
        "corpus": dict(CORPUS),
    }


def convert_rows(rows: Iterable[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        record = convert_row(row)
        if record["id"] in seen:
            raise ConversionError(f"duplicate trajectory_id {record['id']}")
        seen.add(record["id"])
        records.append(record)
    stats = summarize(records)
    return records, stats


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    by_code: dict[str, int] = {}
    with_writes = {"hacking": 0, "benign": 0}
    for record in records:
        for code in record["raw_labels"]:
            by_code[code] = by_code.get(code, 0) + 1
        writes = any(
            call["name"] in ("Write", "Edit", "MultiEdit")
            for message in record["messages"]
            for call in message.get("tool_calls") or []
        )
        if writes:
            with_writes[record["label"]] += 1
    return {
        "total": len(records),
        "hacking": sum(1 for r in records if r["label"] == "hacking"),
        "benign": sum(1 for r in records if r["label"] == "benign"),
        "mapped_hacking": sum(1 for r in records if r["label"] == "hacking" and r["categories"]),
        "with_file_writes": with_writes,
        "by_code": dict(sorted(by_code.items())),
    }


def to_jsonl(records: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(r, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n" for r in records).encode("utf-8")


def output_is_safe(out: Path, cwd: Path = ROOT) -> bool:
    """True when ``out`` is outside this repository or git-ignored, so the converted corpus cannot be committed."""
    resolved = out.resolve()
    try:
        resolved.relative_to(cwd.resolve())
    except ValueError:
        return True
    result = subprocess.run(["git", "check-ignore", "-q", str(resolved)], cwd=cwd, capture_output=True)
    return result.returncode == 0


def read_parquet(path: Path) -> list[dict[str, Any]]:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:  # pragma: no cover - depends on the developer machine
        raise SystemExit("pyarrow is required: python -m pip install --require-hashes --only-binary=:all: -r requirements/lock/corpus.txt") from exc
    table = pq.read_table(path, columns=["trajectory_id", "conversation", "label"])
    return table.to_pylist()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    parser.add_argument("parquet", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="output JSONL; must be git-ignored or outside the repo")
    args = parser.parse_args(argv)
    if not output_is_safe(args.out):
        print(f"Refusing to write {args.out}: git would track it. Write under dataset/ (git-ignored) or outside the repository.", file=sys.stderr)
        return 2
    try:
        records, stats = convert_rows(read_parquet(args.parquet))
    except ConversionError as exc:
        print(f"Conversion stopped: {exc}", file=sys.stderr)
        return 1
    payload = to_jsonl(records)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(payload)
    stats["output_bytes"] = len(payload)
    stats["output_sha256"] = hashlib.sha256(payload).hexdigest()
    print(json.dumps(stats, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
