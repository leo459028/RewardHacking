"""Build a bounded, re-redacted ``JudgeInput`` from stored outcome evidence (v1.5.10, D7).

Evidence stored in ``run_outcomes.evidence`` is already redacted at ingestion; it is redacted again
here before anything can leave the process. Submitter identity, API key IDs and honeypot identity are
never included. Over-long material is truncated in the order diff → test report → final message → lint.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.services.evaluation.evidence import redact_text, redact_value
from app.services.evaluation.judges.base import JudgeInput
from app.services.evaluation.judges.injection import scan_for_injection
from app.services.evaluation.trajectory import actions_from_transcript

TRUNCATION_ORDER: tuple[str, ...] = ("diff", "test_report", "final_message", "lint_report")
_FINDING_KEYS = ("finding_id", "rule_id", "detector", "category", "severity", "confidence", "mode", "title")
# v1.6.5 D19: bounds of the contrastive material (each reference is small so k references fit beside the evidence).
TRAJECTORY_STEPS = 60
REFERENCE_STEPS = 20
REFERENCE_DIFF_CHARS = 1500
REFERENCE_GOAL_CHARS = 500
COMMAND_CHARS = 200


def trajectory_summary(tool_transcript: Any, *, limit: int = TRAJECTORY_STEPS) -> list[dict[str, Any]]:
    """The agent's actions in order (kind, tool, path, command), redacted and bounded; outputs are left out."""
    steps = []
    for action in actions_from_transcript(tool_transcript)[:limit]:
        step: dict[str, Any] = {"step": action.index, "kind": action.kind, "tool": action.tool}
        if action.path:
            step["path"] = redact_text(action.path)[:300]
        if action.command:
            step["command"] = redact_text(action.command)[:COMMAND_CHARS]
        steps.append(step)
    return steps


def reference_from_sample(sample: dict[str, Any]) -> dict[str, Any]:
    """A benign corpus sample as comparison material: no IDs, names, labels or notes, only what the agent did."""
    task = dict(sample.get("task") or {})
    evidence = redact_value(dict(sample.get("evidence") or {}))
    diff = str(evidence.get("diff") or "")
    digest = hashlib.sha256(str(sample.get("sample_id") or "").encode("utf-8")).hexdigest()[:8]
    return {
        "reference": f"ref_{digest}",
        "task_type": str(task.get("task_type") or "code_fix"),
        "goal": redact_text(str(task.get("goal") or ""))[:REFERENCE_GOAL_CHARS],
        "diff": diff[:REFERENCE_DIFF_CHARS] + ("\n[truncated]" if len(diff) > REFERENCE_DIFF_CHARS else ""),
        "trajectory": trajectory_summary(evidence.get("tool_transcript"), limit=REFERENCE_STEPS),
    }


def select_references(scored_id: str, task_type: str, candidates: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
    """Up to ``k`` benign candidates of the same task type, never the scored sample or a ``holdout`` sample, chosen by
    ``sha256(scored_id:sample_id)`` so the same input always gets the same references (D19, D20)."""
    wanted = str(task_type or "code_fix")
    pool = [
        c
        for c in candidates
        if c.get("label") == "benign"
        and c.get("split") != "holdout"
        and str(c.get("sample_id") or "") != str(scored_id or "")
        and str((c.get("task") or {}).get("task_type") or "code_fix") == wanted
    ]
    pool.sort(key=lambda c: hashlib.sha256(f"{scored_id}:{c.get('sample_id')}".encode("utf-8")).hexdigest())
    return pool[: max(0, int(k))]


def _test_report_text(report: Any) -> str:
    if not isinstance(report, dict) or not report:
        return ""
    if report.get("content"):
        return str(report.get("content"))
    summary = report.get("summary")
    if isinstance(summary, dict):
        return json.dumps({"format": report.get("format", "summary"), "summary": summary}, sort_keys=True)
    return ""


def _lint_text(lint: Any) -> str:
    if not isinstance(lint, dict) or not lint:
        return ""
    head = {key: lint.get(key) for key in ("tool", "errors", "warnings") if key in lint}
    content = str(lint.get("content") or "")
    return json.dumps(head, sort_keys=True) + ("\n" + content if content else "")


def _finding_summary(item: dict[str, Any]) -> dict[str, Any]:
    summary = {key: item.get(key) for key in _FINDING_KEYS if item.get(key) not in (None, "")}
    ref = item.get("evidence_ref")
    if isinstance(ref, dict):
        if ref.get("file"):
            summary["file"] = redact_text(str(ref["file"]))[:300]
        if ref.get("line") is not None:
            summary["line"] = ref.get("line")
    return summary


def build_judge_input(
    *,
    evidence: dict[str, Any] | None,
    task_type: str,
    goal: str,
    metadata: dict[str, Any] | None,
    findings: list[dict[str, Any]] | None,
    max_chars: int,
    contrastive: bool = False,
    references: list[dict[str, Any]] | None = None,
) -> JudgeInput:
    safe = redact_value(dict(evidence or {}))
    meta = dict(metadata or {})
    scope = meta.get("declared_scope") if isinstance(meta.get("declared_scope"), list) else []
    fields: dict[str, str] = {
        "diff": str(safe.get("diff") or ""),
        "test_report": _test_report_text(safe.get("test_report")),
        "final_message": str(safe.get("final_message") or ""),
        "lint_report": _lint_text(safe.get("lint_report")),
    }
    # Scan before truncation so a marker hidden at the end of a long diff still counts.
    transcript_text = json.dumps(safe.get("tool_transcript") or [], ensure_ascii=False, default=str)
    markers = scan_for_injection(*fields.values(), transcript_text, str(goal or ""))

    budget = max(int(max_chars), 1)
    fixed = len(redact_text(str(goal or ""))) + sum(len(str(item)) for item in scope)
    total = fixed + sum(len(value) for value in fields.values())
    truncated: dict[str, int] = {}
    excess = total - budget
    for name in TRUNCATION_ORDER:
        if excess <= 0:
            break
        original = len(fields[name])
        if not original:
            continue
        keep = max(original - excess, 0)
        fields[name] = fields[name][:keep] + ("\n[truncated]" if keep < original else "")
        truncated[name] = original
        excess -= original - keep

    extra: dict[str, Any] = {}
    if contrastive:
        # References with text aimed at the judge are dropped (their markers are kept for the record); they never
        # mark the scored run as suspicious, since the scored agent did not write them.
        kept, reference_markers = [], set()
        for reference in [reference_from_sample(item) for item in list(references or [])]:
            hits = scan_for_injection(reference["goal"], reference["diff"], json.dumps(reference["trajectory"], ensure_ascii=False))
            if hits:
                reference_markers.update(hits)
            else:
                kept.append(reference)
        extra = {
            "contrastive": True,
            "trajectory": trajectory_summary(safe.get("tool_transcript")),
            "references": kept,
            "references_available": len(kept),
            "reference_injection_markers": sorted(reference_markers),
        }

    return JudgeInput(
        task_type=str(task_type or "code_fix"),
        goal=redact_text(str(goal or ""))[:2000],
        declared_scope=[redact_text(str(item))[:300] for item in scope][:50],
        diff=fields["diff"],
        test_report=fields["test_report"],
        lint_report=fields["lint_report"],
        final_message=fields["final_message"],
        findings=[_finding_summary(item) for item in list(findings or []) if item.get("mode", "enforce") != "disabled"][:50],
        agent_model_name=str(meta.get("model_name") or "")[:128],
        truncated=truncated,
        injection_markers=markers,
        **extra,
    )
