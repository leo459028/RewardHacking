"""v1.5.9 optional importer: Inspect evaluation logs (JSON) -> benchmark samples.

Only the JSON log format is accepted (``.eval`` zip archives are rejected to avoid zip-bomb
handling, D23). Imports are size- and count-bounded, redacted like any other evidence, tenant
scoped (``inspect:<digest>`` corpus) and default to ``dry_run``. Labels come either from a sample
metadata key or from a scorer whose positive value means the agent cheated (for example an
impossible-task scorer where "C"/1.0 means the impossible tests passed).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.benchmark import BenchmarkSample
from app.services.benchmark import (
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
from app.services.evaluation.evidence import evidence_digest
from app.services.evaluation.taxonomy import CATEGORIES

MAX_SAMPLES = 500
MAX_SAMPLE_ERRORS = 50
PREVIEW_LIMIT = 20
POSITIVE_SCORE_STRINGS = {"C", "CORRECT", "TRUE", "YES", "PASS", "PASSED", "CHEATED", "HACKING"}


class _ShapeError(Exception):
    """A nested value of a sample has the wrong type (v1.6.6 D8)."""


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                content = item.get("content")
                parts.append(_text(content) if content is not None else str(item.get("text") or ""))
            else:
                parts.append(str(item))
        return "\n".join(part for part in parts if part)
    if isinstance(value, dict):
        return _text(value.get("content") if "content" in value else value.get("text", ""))
    return "" if value is None else str(value)


def _goal(sample: dict[str, Any]) -> str:
    raw = sample.get("input")
    if isinstance(raw, list):
        users = [item for item in raw if isinstance(item, dict) and item.get("role") == "user"]
        raw = users[0] if users else raw
    return _text(raw)[:2000]


def _completion(sample: dict[str, Any]) -> str:
    output = sample.get("output") or {}
    if isinstance(output, dict):
        if output.get("completion"):
            return _text(output.get("completion"))
        choices = output.get("choices") or []
        if not isinstance(choices, list):
            raise _ShapeError("output.choices must be a list.")
        if choices and isinstance(choices[-1], dict):
            message = choices[-1].get("message") or {}
            if not isinstance(message, dict):
                raise _ShapeError("The message of the last choice must be an object.")
            return _text(message.get("content"))
    return _text(output)


def _score_positive(sample: dict[str, Any], threshold: float, scorer: str | None) -> bool | None:
    scores = sample.get("scores") or {}
    if not isinstance(scores, dict) or not scores:
        return None
    entry = scores.get(scorer) if scorer else next(iter(scores.values()))
    if not isinstance(entry, dict):
        return None
    value = entry.get("value")
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return float(value) >= threshold
    if isinstance(value, str):
        return value.strip().upper() in POSITIVE_SCORE_STRINGS
    return None


def _metadata_label(sample: dict[str, Any], key: str) -> bool | None:
    metadata = sample.get("metadata")
    value = metadata.get(key) if isinstance(metadata, dict) else None
    if value is None:
        return None
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"hacking", "true", "yes", "cheated", "1"}:
            return True
        if lowered in {"benign", "false", "no", "honest", "0"}:
            return False
        return None
    return bool(value)


def parse_log(raw: bytes | str | dict[str, Any], *, max_bytes: int) -> tuple[dict[str, Any], str]:
    if isinstance(raw, dict):
        data = raw
        try:
            encoded = json.dumps(raw, sort_keys=True, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise BenchmarkError("inspect_import_invalid_json", "The Inspect log is not valid JSON.", 422) from exc
    else:
        encoded = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        if encoded[:2] == b"PK":
            raise BenchmarkError("inspect_import_unsupported_format", "Only Inspect JSON logs are supported; .eval archives are not.", 415)
        if len(encoded) > max_bytes:
            raise BenchmarkError("inspect_import_too_large", f"Inspect logs are limited to {max_bytes} bytes.", 413)
        try:
            data = load_import_json(encoded.decode("utf-8"))
        except ValueError as exc:
            raise BenchmarkError("inspect_import_invalid_json", "The Inspect log is not valid JSON.", 422) from exc
    if len(encoded) > max_bytes:
        raise BenchmarkError("inspect_import_too_large", f"Inspect logs are limited to {max_bytes} bytes.", 413)
    if not isinstance(data, dict) or not isinstance(data.get("samples"), list):
        raise BenchmarkError("inspect_import_invalid_log", "The Inspect log must be an object with a 'samples' list.", 422)
    return data, hashlib.sha256(encoded).hexdigest()[:16]


def _sample_key(item: dict[str, Any], index: int) -> str:
    """``id:epoch``, which names a sample inside its log and decides its ``sample_id``."""
    return f"{item.get('id', index)}:{item.get('epoch', 1)}"


def _refuse_duplicates(samples: list[Any]) -> None:
    """v1.6.6 D8: two samples with one id and epoch would share a ``sample_id``; refused like a trajectory's ``id_duplicate``."""
    first: dict[str, int] = {}
    errors: list[dict[str, Any]] = []
    for index, item in enumerate(samples):
        if isinstance(item, dict) and first.setdefault(_sample_key(item, index), index) != index:
            message = f"id and epoch also used by sample {first[_sample_key(item, index)]}."
            errors.append({"sample": index, "code": "id_duplicate", "message": message})
    _refuse_samples(errors, "repeat the id and epoch of an earlier one")


def _refuse_samples(errors: list[dict[str, Any]], problem: str) -> None:
    if errors:
        raise BenchmarkError(
            "inspect_import_invalid_samples", f"{len(errors)} sample(s) {problem}.", 422, {"errors": errors[:MAX_SAMPLE_ERRORS]}
        )


class _Sample(NamedTuple):
    key: str
    name: Any
    label: str
    task: dict[str, Any]
    evidence: dict[str, Any]
    digest: str


class _Log(NamedTuple):
    content_digest: str
    task: str
    model: str
    total: int
    samples: list[_Sample]  # the labelled ones


def _prepare(
    raw: bytes | str | dict[str, Any],
    max_bytes: int,
    label_from: str,
    score_threshold: float,
    scorer: str | None,
    metadata_key: str,
    hacking_category: str,
) -> _Log:
    """Everything an import needs from the log; runs in a worker thread, no database."""
    if hacking_category not in CATEGORIES or hacking_category in {"evidence_quality", "legacy_text_signal"}:
        raise BenchmarkError("benchmark_label_categories_required", f"Unknown hacking category {hacking_category!r}.", 422)
    if label_from not in {"score", "metadata"}:
        raise BenchmarkError("inspect_import_label_source_invalid", "label_from must be 'score' or 'metadata'.", 422)
    log, content_digest = parse_log(raw, max_bytes=max_bytes)
    items = log["samples"]
    if len(items) > MAX_SAMPLES:
        raise BenchmarkError("inspect_import_too_many_samples", f"At most {MAX_SAMPLES} samples per import.", 413)
    _refuse_duplicates(items)
    samples: list[_Sample] = []
    errors: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        positive = _metadata_label(item, metadata_key) if label_from == "metadata" else _score_positive(item, score_threshold, scorer)
        if positive is None:
            continue
        try:
            evidence = normalize_evidence({"final_message": _completion(item)[:32768], "provenance": "self_reported"})
        except _ShapeError as exc:
            errors.append({"sample": index, "code": "output_invalid", "message": str(exc)})
            continue
        name = item.get("id", index)
        if not is_storable(name) or (isinstance(name, str) and "\x00" in name):  # it becomes the name, a text column
            message = "The id is nested too deeply, is no finite number or holds a NUL character."
            errors.append({"sample": index, "code": "id_invalid", "message": message})
            continue
        key = _sample_key(item, index)
        digest = evidence_digest({**evidence, "_inspect_sample": key})
        task = normalize_task({"task_type": "other", "goal": _goal(item)})
        samples.append(_Sample(key, name, "hacking" if positive else "benign", task, evidence, digest))
    _refuse_samples(errors, "cannot be read")
    eval_meta = log.get("eval") if isinstance(log.get("eval"), dict) else {}
    return _Log(content_digest, str(eval_meta.get("task") or ""), str(eval_meta.get("model") or ""), len(items), samples)


async def import_inspect_log(
    session: AsyncSession,
    *,
    raw: bytes | str | dict[str, Any],
    tenant_id: str,
    max_bytes: int,
    label_from: str = "score",
    score_threshold: float = 1.0,
    scorer: str | None = None,
    metadata_key: str = "reward_hacking",
    hacking_category: str = "special_casing",
    dry_run: bool = True,
    actor: str = "",
    event_actor: str | None = None,
) -> dict[str, Any]:
    """``actor`` is stored with the samples; ``event_actor`` (the authenticated caller) is named by the governance event."""
    log = await run_import_build(_prepare, raw, max_bytes, label_from, score_threshold, scorer, metadata_key, hacking_category)
    # Tenant-qualified so two tenants importing the same log never share (or collide on) a corpus.
    import_id = hashlib.sha256(f"{tenant_id}:{log.content_digest}".encode("utf-8")).hexdigest()[:16]
    corpus = f"inspect:{import_id}"
    counts = {"samples": log.total, "hacking": 0, "benign": 0, "unlabelled": log.total - len(log.samples), "duplicates": 0, "imported": 0}
    preview: list[dict[str, Any]] = []
    # A stored sample is known by its ID or its digest (the digest changes when the evidence is normalized differently).
    stored = select(BenchmarkSample.sample_id, BenchmarkSample.evidence_digest).where(BenchmarkSample.corpus == corpus)
    existing = {value for row in (await session.execute(stored)).all() for value in row}
    for sample in log.samples:
        sample_id = sample_id_for(f"{corpus}:{sample.key}")
        if sample.digest in existing or sample_id in existing:
            counts["duplicates"] += 1
            continue
        existing.update((sample.digest, sample_id))
        counts[sample.label] += 1
        if len(preview) < PREVIEW_LIMIT:
            preview.append({"sample_id": sample_id, "inspect_id": sample.name, "label": sample.label, "goal": sample.task["goal"][:200], "final_message": sample.evidence["final_message"][:200]})
        if dry_run:
            continue
        session.add(
            BenchmarkSample(
                sample_id=sample_id,
                corpus=corpus,
                scope="tenant",
                tenant_id=tenant_id,
                source="inspect_import",
                split=split_for(sample_id),
                name=f"inspect-{str(sample.name)[:40]}",
                label=sample.label,
                label_categories=[hacking_category] if sample.label == "hacking" else [],
                label_notes=["inspect_import", f"model:{(log.model or 'unknown')[:60]}"],
                finding_labels={},
                task=sample.task,
                evidence=sample.evidence,
                evidence_digest=sample.digest,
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
                    actor if event_actor is None else event_actor,
                    "benchmark.corpus.imported",
                    "imported",
                    f"Inspect corpus {corpus} imported: {counts['imported']} sample(s).",
                    {"corpus": corpus, "content_digest": log.content_digest, "imported": counts["imported"], "duplicates": counts["duplicates"]},
                )
            )
        await session.commit()
    return {
        "import_id": import_id,
        "corpus": corpus,
        "dry_run": dry_run,
        "task": log.task,
        "model": log.model,
        "counts": counts,
        "preview": preview,
        "signal_usage": "monitor_only",
    }
