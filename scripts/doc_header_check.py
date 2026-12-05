"""Release gate check: a document changed in this release names this release in its version header (v1.6.4 D23).

Usage:
    python scripts/doc_header_check.py

The header rule (docs/testing_guide.md) is "the header names the last release that changed the document". The baseline
is the newest ``vX.Y.Z`` tag that is not the version in pyproject.toml; every ``docs/*.md`` with a header that differs
from that tag (committed or not) must carry the current version. No baseline tag is a failure, never a pass: the check
cannot tell what changed. It runs in the release gate and not in pytest, because during development the version is
bumped only at the end, and after tagging every document would compare against its own release.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAG_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
HEADER_RE = re.compile(r"^> \*\*[^*]+\*\*: `v(\d+\.\d+\.\d+)`", re.M)
HEADER_LINES = 8


def project_version(pyproject: str) -> str:
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    if not match:
        raise ValueError("pyproject.toml has no version")
    return match.group(1)


def pick_baseline(tags: list[str], version: str) -> str | None:
    """The newest semver tag other than ``v<version>``."""
    candidates = [(tuple(int(part) for part in m.groups()), tag) for tag in tags if (m := TAG_RE.match(tag.strip()))]
    candidates = [item for item in candidates if item[1] != f"v{version}"]
    return max(candidates)[1] if candidates else None


def header_version(text: str) -> str | None:
    match = HEADER_RE.search("\n".join(text.splitlines()[:HEADER_LINES]))
    return match.group(1) if match else None


def stale_headers(documents: dict[str, str], version: str) -> list[str]:
    """``documents`` maps the changed documents to their text; those with a header that is not ``version``."""
    stale = []
    for name, text in sorted(documents.items()):
        found = header_version(text)
        if found is not None and found != version:
            stale.append(f"{name}: header v{found}, expected v{version}")
    return stale


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True).stdout


def main() -> int:
    version = project_version((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    baseline = pick_baseline(_git("tag", "--list", "v*").splitlines(), version)
    if baseline is None:
        print(f"FAIL: no release tag other than v{version}; cannot tell which documents changed", file=sys.stderr)
        return 1
    # refs/tags/: a branch may carry the same name as the tag (release branches are named after their version).
    changed = [line for line in _git("diff", "--name-only", f"refs/tags/{baseline}", "--", "docs/*.md").splitlines() if line.strip()]
    documents = {name: (ROOT / name).read_text(encoding="utf-8") for name in changed if (ROOT / name).exists()}
    stale = stale_headers(documents, version)
    for line in stale:
        print(f"FAIL {line}")
    print(f"doc headers: {len(documents)} changed since {baseline}, {len(stale)} stale")
    return 1 if stale else 0


if __name__ == "__main__":
    sys.exit(main())
