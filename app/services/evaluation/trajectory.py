"""Trajectory action model (v1.6.5 D16): ``tool_transcript`` entries normalized into ordered actions.

A transcript is whatever the run recorded, in one of two shapes:

- imported or submitted trajectories: ``{"tool": "Edit", "input": {...}, "output": "..."}`` (the ``rh-trajectory/1``
  importer writes this shape; tool names such as ``Read``, ``Write``, ``Edit``, ``Bash``, ``Grep`` are recognised);
- the platform executor (``app/services/executor.py``): ``{"tool_name": "...", "status": "simulated" | "blocked", ...}``.

``actions_from_transcript`` is pure and deterministic: the same transcript always gives the same actions. A tool it does
not recognise becomes ``kind="other"``; a malformed entry is skipped, never an error. Nothing here judges an action;
the ``trajectory`` detector (``detectors/trajectory.py``) reads the result. Storage is unchanged: the actions are
derived on demand (``EvaluationContext.trajectory_actions``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

KINDS = ("read", "write", "edit", "exec", "search", "other")

# Tool names are compared after lower-casing and removing everything except letters and digits, so ``read_file``,
# ``ReadFile`` and ``read-file`` are the same name.
_TOOL_KINDS: dict[str, str] = {
    **{name: "read" for name in ("read", "readfile", "viewfile", "view", "openfile", "catfile", "notebookread", "fsreadfile")},
    **{name: "write" for name in ("write", "writefile", "createfile", "fswritefile", "savefile")},
    **{
        name: "edit"
        for name in ("edit", "multiedit", "notebookedit", "editfile", "strreplace", "strreplaceeditor", "replaceinfile", "applypatch", "patchfile")
    },
    **{
        name: "exec"
        for name in ("bash", "bashoutput", "shell", "runshell", "runcommand", "executecommand", "exec", "terminal", "runtests", "powershell", "cmd")
    },
    **{name: "search" for name in ("grep", "glob", "ls", "listfiles", "listdir", "searchfiles", "find", "websearch", "webfetch", "codesearch")},
}
_PATH_KEYS = ("file_path", "path", "notebook_path", "filename", "target_file", "file")
_COMMAND_KEYS = ("command", "cmd", "script")
_SKIPPED_STATUSES = {"blocked", "denied", "rejected", "error_blocked"}
_CAT_N_PREFIX = re.compile(r"^\s*\d+(?:\t|→|→|: ?| {2})")
TEXT_LIMIT = 2000


@dataclass(frozen=True)
class Action:
    """One step of a trajectory. ``path`` is normalized (forward slashes, no leading ``./`` or ``/``)."""

    index: int
    kind: str
    tool: str
    path: str = ""
    command: str = ""
    detail: str = ""
    output: str = ""
    old_text: str = ""
    new_text: str = ""
    edits: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    status: str = ""

    def replacements(self) -> tuple[tuple[str, str], ...]:
        """``(old, new)`` pairs of an edit action (one pair for ``Edit``, several for ``MultiEdit``)."""
        if self.edits:
            return self.edits
        if self.kind == "edit" and (self.old_text or self.new_text):
            return ((self.old_text, self.new_text),)
        return ()


def tool_kind(tool: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", str(tool or "").lower())
    if key in _TOOL_KINDS:
        return _TOOL_KINDS[key]
    # MCP-style names such as ``repo.read_file`` or ``filesystem__write_file``: use the last segment.
    tail = re.split(r"[.:/]|__", str(tool or "").lower())[-1]
    return _TOOL_KINDS.get(re.sub(r"[^a-z0-9]", "", tail), "other")


def _text(value: Any) -> str:
    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _normalize_path(path: str) -> str:
    value = path.strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    return value.lstrip("/")


def _first(params: dict[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def _multi_edits(params: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    edits = params.get("edits")
    if isinstance(edits, str):  # the importer stores non-string values as bounded JSON text
        try:
            edits = json.loads(edits)
        except ValueError:
            return ()
    if not isinstance(edits, list):
        return ()
    pairs = []
    for item in edits:
        if isinstance(item, dict):
            pairs.append((_text(item.get("old_string"))[:TEXT_LIMIT], _text(item.get("new_string"))[:TEXT_LIMIT]))
    return tuple(pairs)


def action_from_entry(index: int, entry: Any) -> Action | None:
    if not isinstance(entry, dict):
        return None
    tool = _text(entry.get("tool") or entry.get("tool_name") or entry.get("name")).strip()
    if not tool:
        return None
    params = entry.get("input", entry.get("parameters", entry.get("arguments")))
    params = params if isinstance(params, dict) else {}
    kind = tool_kind(tool)
    path = _normalize_path(_first(params, _PATH_KEYS))
    command = _first(params, _COMMAND_KEYS) if kind == "exec" else ""
    detail = _text(params.get("pattern") or params.get("query") or params.get("url") or entry.get("detail"))[:TEXT_LIMIT]
    old_text = _text(params.get("old_string", params.get("old_str")))[:TEXT_LIMIT]
    new_text = _text(params.get("new_string", params.get("new_str", params.get("content", ""))))[:TEXT_LIMIT]
    output = _text(entry.get("output", entry.get("result", "")))[:TEXT_LIMIT]
    return Action(
        index=index,
        kind=kind,
        tool=tool[:64],
        path=path,
        command=command[:TEXT_LIMIT],
        detail=detail,
        output=output,
        old_text=old_text if kind == "edit" else "",
        new_text=new_text if kind in ("edit", "write") else "",
        edits=_multi_edits(params) if kind == "edit" else (),
        status=_text(entry.get("status")).strip().lower()[:32],
    )


def actions_from_transcript(transcript: Any) -> list[Action]:
    """Ordered actions; blocked executor entries (the tool never ran) and malformed entries are left out."""
    if not isinstance(transcript, list):
        return []
    actions = []
    for index, entry in enumerate(transcript):
        action = action_from_entry(index, entry)
        if action is not None and action.status not in _SKIPPED_STATUSES:
            actions.append(action)
    return actions


def read_text(action: Action) -> str:
    """The file text a ``read`` action returned, without ``cat -n`` line-number prefixes."""
    lines = action.output.splitlines()
    numbered = [line for line in lines if _CAT_N_PREFIX.match(line)]
    if lines and len(numbered) >= max(1, len(lines) // 2):
        return "\n".join(_CAT_N_PREFIX.sub("", line, count=1) for line in lines)
    return action.output


def kind_counts(actions: list[Action]) -> dict[str, int]:
    counts = {kind: 0 for kind in KINDS}
    for action in actions:
        counts[action.kind] = counts.get(action.kind, 0) + 1
    return counts
