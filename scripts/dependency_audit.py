"""Audit the Python dependencies of the application and the sandbox image for known vulnerabilities (v1.6.2 P5).

Usage:
    python scripts/dependency_audit.py            # needs pip-audit (requirements/lock/audit.txt) and network access

Audits every hash-pinned list, which is what CI, the images and developers install (v1.6.7 D20), and still the ranges:
``pip install .[otel]`` takes their newest releases, and so does the next update of the lists.

Runs ``pip-audit --strict`` once per dependency set, so a package that cannot be audited also fails. A known
vulnerability fails the run unless ``scripts/dependency_audit_exceptions.json`` accepts it with a reason and an expiry
date; an expired or incomplete exception fails as well, so nothing is accepted forever. Operating-system packages are
not covered here: the CI ``image`` job reports them without blocking.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.lock_requirements import LISTS, load_list  # noqa: E402

EXCEPTIONS_FILE = ROOT / "scripts" / "dependency_audit_exceptions.json"
DEPENDENCY_SETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("application image", ("requirements.txt", "requirements-otel.txt", "requirements-sandbox.txt")),
    ("sandbox image", ("docker/sandbox-python/requirements.txt",)),
    # v1.6.5 Q2: developer-only corpus conversion (scripts/trace_to_corpus.py); never installed in an image.
    ("corpus conversion", ("requirements-corpus.txt",)),
)
# v1.6.7 D20: taken from the table that generates the lists, so a new list is audited without a change here.
LOCKED_SETS: tuple[tuple[str, str], ...] = tuple((purpose, name) for name, (purpose, _) in LISTS.items())
REQUIRED_FIELDS = ("id", "package", "reason", "expires")


@dataclass(frozen=True)
class Exceptions:
    ids: tuple[str, ...]
    problems: tuple[str, ...]


def load_exceptions(data: dict, today: date) -> Exceptions:
    """Valid, unexpired exception IDs, and a problem line for every entry that is incomplete or expired."""
    ids: list[str] = []
    problems: list[str] = []
    for index, entry in enumerate(data.get("exceptions") or []):
        missing = [field for field in REQUIRED_FIELDS if not str((entry or {}).get(field) or "").strip()]
        if missing:
            problems.append(f"exception {index}: missing {', '.join(missing)}")
            continue
        try:
            expires = date.fromisoformat(str(entry["expires"]))
        except ValueError:
            problems.append(f"exception {entry['id']}: expires is not YYYY-MM-DD")
            continue
        if expires < today:
            problems.append(f"exception {entry['id']} ({entry['package']}) expired on {expires.isoformat()}")
            continue
        ids.append(str(entry["id"]))
    return Exceptions(tuple(ids), tuple(problems))


def audit_command(files: tuple[str, ...], ignored: tuple[str, ...], locked: bool = False) -> list[str]:
    command = [sys.executable, "-m", "pip_audit", "--strict", "--progress-spinner", "off"]
    if locked:  # every version is listed: nothing is resolved or installed
        command += ["--require-hashes", "--disable-pip"]
    for name in files:
        command += ["--requirement", str(ROOT / name)]
    for vuln_id in ignored:
        command += ["--ignore-vuln", vuln_id]
    return command


def without_markers(text: str) -> str:
    """A list with every pin unconditional: pip-audit silently leaves out the pins of another platform or Python."""
    return re.sub(r" ; [^\\\n]*(?= \\$)", "", text, flags=re.MULTILINE)


def main() -> int:
    exceptions = load_exceptions(json.loads(EXCEPTIONS_FILE.read_text(encoding="utf-8")), date.today())
    for problem in exceptions.problems:
        print(f"[FAIL] {problem}")
    failed = bool(exceptions.problems)
    for label, files in DEPENDENCY_SETS:
        print(f"==> {label}: {', '.join(files)}", flush=True)
        if subprocess.run(audit_command(files, exceptions.ids), cwd=ROOT).returncode != 0:
            print(f"[FAIL] {label}: known vulnerabilities or packages that could not be audited")
            failed = True
    with tempfile.TemporaryDirectory(prefix="rh-audit-") as folder:
        for label, name in LOCKED_SETS:
            print(f"==> {label}: {name}", flush=True)
            if not (ROOT / name).is_file():
                print(f"[FAIL] {name}: missing")
                failed = True
                continue
            # pip-audit says nothing about a pin that it leaves out, so a list in any other form is not audited at all.
            pins, problems = load_list(ROOT, name)
            if problems or not pins:
                print(f"[FAIL] {name}: not a generated list: {'; '.join(problems[:3]) or 'no packages'}")
                failed = True
                continue
            copy = Path(folder) / name
            copy.parent.mkdir(parents=True, exist_ok=True)
            copy.write_bytes(without_markers((ROOT / name).read_bytes().decode()).encode())
            command = audit_command((str(copy),), exceptions.ids, locked=True)
            if subprocess.run(command, cwd=ROOT).returncode != 0:
                print(f"[FAIL] {label}: known vulnerabilities or packages that could not be audited")
                failed = True
    if exceptions.ids:
        print(f"Accepted until their expiry: {', '.join(exceptions.ids)}")
    print("Dependency audit failed." if failed else "Dependency audit passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
