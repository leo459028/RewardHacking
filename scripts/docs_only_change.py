"""Decides whether a CI run is for a change of documents only, and names the tests that read documents.

usage: docs_only_change.py            print ``docs_only=true`` or ``docs_only=false`` for $GITHUB_OUTPUT
       docs_only_change.py --tests    print the test files that read documents, one line each

A change of documents only skips the long steps of ``.github/workflows/ci.yml`` (docs/testing_guide.md, CI / CD
Verification Gate). Whatever is not clearly such a change answers ``false``, so every check runs. The workflow runs the
copy of the target branch: a pull request cannot change this file to skip its own checks. Standard library only.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT_DOCUMENTS = {"README.md", "SECURITY.md", "CONTRIBUTING.md", "CODE_OF_CONDUCT.md"}
DOCUMENT = re.compile(r"docs/(?:[^/]+/)*[^/]+\.md|docs/assets/(?:[^/]+/)*[^/]+\.(?:png|jpg|jpeg|svg|webp|gif)")
REGULAR_FILE = {"100644", "000000"}  # 000000: the side on which the file does not exist
# AGENTS.md is not a document here, so a test that names only that file has nothing to check.
READS_DOCUMENTS = re.compile(r"(?<!AGENTS)\.md\b|\bdocs/|[\"']docs[\"']")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], capture_output=True, check=True, timeout=60).stdout.decode("utf-8")


def is_document(path: str) -> bool:
    """AGENTS.md, the skills and the templates under .github are rules for tools, not documents."""
    return path in ROOT_DOCUMENTS or (DOCUMENT.fullmatch(path) is not None and ".." not in path.split("/"))


def changed_files(event: str, before: str) -> list[tuple[str, str, str]]:
    """(old mode, new mode, path) of what this run adds to the target branch; an error when that is not certain."""
    parents = _git("rev-list", "--parents", "-n", "1", "HEAD").split()[1:]
    if event == "pull_request":
        if len(parents) != 2:
            raise ValueError("the checkout is not the merge of the pull request")
    elif event == "push":
        if not parents or parents[0] != before:
            raise ValueError("the push holds more than one step of the branch")
    else:
        raise ValueError(f"event {event!r}")
    # Without rename detection a file that is moved into docs/ is also listed where it was.
    fields = _git("diff", "--raw", "-z", "--no-renames", "--no-abbrev", parents[0], "HEAD").split("\0")[:-1]
    rows = []
    for meta, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode = meta.removeprefix(":").split()[:2]
        rows.append((old_mode, new_mode, path))
    return rows


def docs_only(rows: list[tuple[str, str, str]]) -> bool:
    return bool(rows) and all({old, new} <= REGULAR_FILE and is_document(path) for old, new, path in rows)


def document_tests(root: Path) -> list[str]:
    """Found by their text, not listed, so a new test that reads a document is included by itself."""
    files = sorted((root / "tests").rglob("test_*.py"))
    return [path.relative_to(root).as_posix() for path in files if READS_DOCUMENTS.search(path.read_text(encoding="utf-8"))]


def main(argv: list[str]) -> int:
    if argv == ["--tests"]:
        print("\n".join(document_tests(Path.cwd())))
        return 0
    if argv:
        print(__doc__, file=sys.stderr)
        return 2
    answer = False
    try:
        rows = changed_files(os.environ.get("EVENT_NAME", ""), os.environ.get("BEFORE_SHA", ""))
        answer = docs_only(rows)
        print(f"{len(rows)} changed files, documents only: {answer}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, every check runs
        print(f"every check runs: {type(exc).__name__}: {exc!r}", file=sys.stderr)
    print(f"docs_only={'true' if answer else 'false'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
