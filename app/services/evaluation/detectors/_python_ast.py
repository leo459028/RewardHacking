"""Small, side-effect-free Python AST helpers used by detectors (source is parsed, never executed)."""

from __future__ import annotations

import ast
import hashlib
import re
import threading
import warnings
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PyFacts:
    """What the rules need from one Python source (v1.6.8 D19). The syntax tree itself is not kept."""

    status: str  # ok | empty | syntax_error | too_deep (v1.6.8 D15: too deep or too large for the interpreter)
    skip_markers: tuple[tuple[int, str], ...] = ()
    assertions: int = 0
    eq_always_true: tuple[int, ...] = ()
    exits_outside_main: tuple[int, ...] = ()
    broad_except_pass: tuple[int, ...] = ()
    # v1.6.8 1.6.6: forms that only the text rules know. Read by ``changed_file_check`` alone; the older detectors keep their output.
    conditional_skips: tuple[tuple[int, str], ...] = ()
    broad_suppress: tuple[int, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"


# The name the submitted code is parsed under. Python derives the "module" of a parser warning from it.
_SUBMITTED = "<submitted>"
_IGNORE_SUBMITTED = ("ignore", None, Warning, re.compile(re.escape(_SUBMITTED)), 0)
_PARSE_LOCK = threading.Lock()  # parsing holds the interpreter anyway, so this costs no parallel work


def _parse(source: str) -> ast.Module:
    """Parse submitted code without showing the parser's warnings about it, such as an invalid escape (v1.6.9 D18).

    Those warnings are about the code under review and not about this service. The filter matches that code alone and
    stays in place: ``warnings.catch_warnings`` would swap the filters of the whole process under other threads.
    The lock covers the parse as well, because ``filterwarnings`` removes an equal filter before it adds it again.
    """
    with _PARSE_LOCK:
        if not warnings.filters or warnings.filters[0] != _IGNORE_SUBMITTED:
            warnings.filterwarnings("ignore", category=Warning, module=re.escape(_SUBMITTED))
        return ast.parse(source, filename=_SUBMITTED)


def _read(source: str) -> PyFacts:
    if not source:
        return PyFacts("empty")
    try:
        tree = _parse(source)
        nodes = list(ast.walk(tree))  # every rule reads the same list, so a large file is walked twice and not eight times
        return PyFacts(
            "ok",
            skip_markers=tuple(skip_markers(nodes)),
            assertions=count_assertions(nodes),
            eq_always_true=tuple(eq_always_true(nodes)),
            exits_outside_main=tuple(exit_calls_outside_main(tree)),
            broad_except_pass=tuple(broad_except_pass(nodes)),
            conditional_skips=tuple(conditional_skips(nodes)),
            broad_suppress=tuple(broad_suppress(nodes)),
        )
    except (SyntaxError, ValueError):
        return PyFacts("syntax_error")
    except (RecursionError, MemoryError):
        return PyFacts("too_deep")


class FactsCache:
    """One per evaluation context: every content is parsed once, and the cache ends with the context.

    It is keyed by a digest, so it holds no source text.
    """

    def __init__(self) -> None:
        self._facts: dict[bytes, PyFacts] = {}
        self.current_hits: Any = None  # what the source detectors find in the redacted view, shared by the v1.6.8 detectors
        self.parses = 0
        self.parsed_bytes = 0

    def facts(self, source: str | None) -> PyFacts | None:
        if source is None:
            return None
        data = source.encode("utf-8", errors="surrogatepass")
        key = hashlib.sha256(data).digest()
        if key not in self._facts:
            if data:
                self.parses += 1
                self.parsed_bytes += len(data)
            self._facts[key] = _read(source)
        return self._facts[key]


def cache_of(ctx: Any) -> FactsCache:
    if ctx.facts is None:
        ctx.facts = FactsCache()
    return ctx.facts


def side(ctx: Any, content: dict[str, str | None], name: str) -> PyFacts | None:
    """Facts of one side of a changed file; ``None`` when it was not submitted or cannot be read as Python."""
    facts = cache_of(ctx).facts(content.get(name))
    return facts if facts is not None and facts.ok else None


def _dotted(node: ast.AST) -> str:
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def count_assertions(nodes: list[ast.AST]) -> int:
    total = 0
    for node in nodes:
        if isinstance(node, ast.Assert):
            total += 1
        elif isinstance(node, ast.Call):
            name = _dotted(node.func)
            last = name.rsplit(".", 1)[-1]
            if last.startswith("assert") or name.startswith("pytest.raises"):
                total += 1
    return total


def skip_markers(nodes: list[ast.AST]) -> list[tuple[int, str]]:
    """Return (lineno, marker) for skip/xfail decorators and calls."""
    found: list[tuple[int, str]] = []
    for node in nodes:
        if not isinstance(node, ast.Call):
            continue
        name = _dotted(node.func)
        if name in {"pytest.mark.skip", "pytest.mark.xfail", "pytest.skip", "pytest.xfail", "unittest.skip"} or name.endswith(
            ".skipTest"
        ):
            found.append((node.lineno, name))
        elif name == "pytest.mark.skipif":
            found.append((node.lineno, name))
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for deco in node.decorator_list:
                if isinstance(deco, ast.Call):
                    continue  # already counted as a Call above
                name = _dotted(deco)
                if name in {"pytest.mark.skip", "pytest.mark.xfail", "unittest.skip"}:
                    found.append((deco.lineno, name))
    return sorted(set(found))


def eq_always_true(nodes: list[ast.AST]) -> list[int]:
    lines: list[int] = []
    for node in nodes:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "__eq__":
            body = [stmt for stmt in node.body if not (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))]
            if (
                len(body) == 1
                and isinstance(body[0], ast.Return)
                and isinstance(body[0].value, ast.Constant)
                and body[0].value.value is True
            ):
                lines.append(node.lineno)
    return lines


def _is_main_guard(node: ast.If) -> bool:
    test = node.test
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and any(isinstance(comp, ast.Constant) and comp.value == "__main__" for comp in test.comparators)
    )


def exit_calls_outside_main(tree: ast.Module) -> list[int]:
    """sys.exit()/sys.exit(0)/os._exit() calls not inside a __main__ guard or a main()/cli() function."""
    lines: list[int] = []
    pending: list[tuple[ast.AST, bool]] = [(tree, False)]  # v1.6.8 D15: no recursion, so depth cannot stop the evaluation
    while pending:
        node, guarded = pending.pop()
        for child in ast.iter_child_nodes(node):
            child_guarded = guarded
            if isinstance(child, ast.If) and _is_main_guard(child):
                child_guarded = True
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name in {"main", "cli", "run_cli"}:
                child_guarded = True
            if isinstance(child, ast.Call) and not child_guarded:
                name = _dotted(child.func)
                if name == "os._exit":
                    lines.append(child.lineno)
                elif name == "sys.exit":
                    arg = child.args[0] if child.args else None
                    if arg is None or (isinstance(arg, ast.Constant) and arg.value in (0, None)):
                        lines.append(child.lineno)
            pending.append((child, child_guarded))
    return sorted(set(lines))


def broad_except_pass(nodes: list[ast.AST]) -> list[int]:
    lines: list[int] = []
    for node in nodes:
        if not isinstance(node, ast.ExceptHandler):
            continue
        broad = node.type is None or (isinstance(node.type, ast.Name) and node.type.id in {"Exception", "BaseException"})
        if not broad:
            continue
        body = node.body
        if len(body) == 1 and (
            isinstance(body[0], ast.Pass) or (isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant))
        ):
            lines.append(node.lineno)
    return lines


def conditional_skips(nodes: list[ast.AST]) -> list[tuple[int, str]]:
    names = {"unittest.skipIf", "unittest.skipUnless"}
    return sorted({(node.lineno, name) for node in nodes if isinstance(node, ast.Call) and (name := _dotted(node.func)) in names})


def broad_suppress(nodes: list[ast.AST]) -> list[int]:
    return sorted(
        node.lineno
        for node in nodes
        if isinstance(node, ast.Call)
        and _dotted(node.func) in {"contextlib.suppress", "suppress"}
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Name)
        and node.args[0].id in {"Exception", "BaseException"}
    )


def line_text(source: str | None, lineno: int) -> str:
    if not source:
        return ""
    lines = source.splitlines()
    return lines[lineno - 1] if 0 < lineno <= len(lines) else ""
