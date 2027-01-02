#!/usr/bin/env python3
"""Security and secret leakage scanning script.

Scans git commit history and working tree files for exposed API keys,
passwords, private keys, and cloud credentials. A finding names the place and the
rule only: the output goes to terminals and public CI logs (v1.6.9 D2).
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

# High-confidence patterns for sensitive credentials
SECRET_PATTERNS = [
    (r"sk-[a-zA-Z0-9]{20,}", "OpenAI API Key"),
    (r"sk-ant-[A-Za-z0-9_-]{20,}", "Anthropic API Key"),
    (r"ghp_[a-zA-Z0-9]{36,}", "GitHub Personal Access Token"),
    (r"github_pat_[a-zA-Z0-9]{22}_[a-zA-Z0-9]{59}", "GitHub Fine-Grained Token"),
    (r"AIza[0-9A-Za-z\-_]{35}", "Google API Key"),
    (r"AKIA[0-9A-Z]{16}", "AWS Access Key ID"),
    (r"-----BEGIN (RSA|EC|OPENSSH|DSA|PGP) PRIVATE KEY-----", "Private Key"),
    (r"(?i)(password|secret|passwd)\s*[:=]\s*['\"][^'\"]{8,}['\"]", "Hardcoded Password/Secret"),
]

PASSWORD_RULE = "Hardcoded Password/Secret"

# Substrings of benign mock data. They only excuse the password rule, which is the one that guesses: a line with a
# real token or private key is reported even when it also says "mock".
ALLOWLIST_PATTERNS = [
    r"demo-key",
    r"admin-key",
    r"key-a",
    r"operator-key",
    r"viewer-key",
    r"super-key",
    r"secret_rotation",
    r"DASHBOARD_PASSWORD",
    r"operator:secret",
    r"admin:admin",
    r"app:app@localhost",
    r"dummy",
    r"mock",
    # v1.5.7 MCP redaction test fixture (fake, non-functional value asserted to be redacted)
    r"sk-secret1234567890",
    # v1.5.8 outcome-evidence redaction test fixture (fake, non-functional value asserted to be redacted)
    r"sk-abcdefghijklmnop1234",
    # v1.5.12 Dashboard editing-gate test fixture (fake, non-default Basic Auth credentials)
    r"s3cret-pass",
]


# Fake credentials reviewed line by line: sha256 of the whole stripped line. Git history cannot be rewritten, so lines
# that only exist in old commits stay listed. Changing such a line needs a new review and a new digest.
KNOWN_FIXTURE_LINES = {
    "1ca668e96f1edf7fd3ff5b085559d88c472e9bd313959ad1132ea80211e803e4": "docs/test_report.md: names the fake redaction fixture",
    "85924b7c656125faf01563b8b1c365be0d6d141b985e9408419d79c1362bf264": "scripts/security_check.py (history): earlier allowlist entry for the header-only key fixture",
    "671670754679724e9b7cd8b1163b54d73b11f757ec57fe979c4e62506a82f956": "scripts/security_check.py: allowlist entry of the fake redaction fixture",
    "95d66fb862655c4f4774ba0688491b9e3c281ce7898ce7e1f7dc8236d14b6df4": "tests/test_v158_outcome_evidence_review_queue.py: asserts the fake key was redacted",
    "28691f4da4780b320174b9ccdbfc7b5b67d63fb0446ad80bf5880b94b944b5a3": "tests/test_v158_outcome_evidence_review_queue.py: fake key in a redaction diff",
    "366a9f569d2506d31652cda2a5ad3e102e233bd85d11e83841804e3c8068a756": "tests/test_v162_image_hardening.py (history): fake token and access key fixture",
    "b6eb6ee6d3acd9ba6dcf7397d15ccae4bab7f7c260c87d1159a1825460e44b1b": "tests/test_v162_image_hardening.py: header-only private key fixture",
    "71e9165d50122165e6a9e2241c0cfc601cff3b15543dad58002a19bc2aec7f41": "tests/test_v10_production_ready.py: fake CSRF secret for a full production environment",
    "255715e9d7c37f97182c2fb14af5f23ac848b632265386c62a09126dd1853eac": "tests/test_v164_actor_and_operations.py: fake sandbox sampling secret",
}


def line_findings(line: str) -> list[str]:
    """Names of the secret rules this line breaks."""
    text = line.replace("\0", "").strip()  # UTF-16 text read as UTF-8 has a NUL next to every ASCII character
    # "replace": a file name that is not valid UTF-8 must not end the check with an error.
    if hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest() in KNOWN_FIXTURE_LINES:
        return []
    excused = any(re.search(allow, text) for allow in ALLOWLIST_PATTERNS)
    return [name for pattern, name in SECRET_PATTERNS if re.search(pattern, text) and not (excused and name == PASSWORD_RULE)]


# The same patch text whatever the developer's git settings are.
PATCH_OPTIONS = ("--no-color", "--no-ext-diff", "--no-textconv", "--submodule=short", "--src-prefix=a/", "--dst-prefix=b/")
_HUNK_RE = re.compile(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class AddedLine(NamedTuple):
    commit: str
    path: str
    number: int
    text: str


class GitCommandError(RuntimeError):
    """Its message names the command and exit code only, so it may be printed."""


def git_output(*args: str) -> bytes:
    """Bytes, because text mode would turn a bare carriage return into a line of its own without the leading ``+``."""
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-c", "log.showRoot=true", *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise GitCommandError(f"git {args[0]} failed with exit code {result.returncode}")
    return result.stdout


def added_lines(patch: bytes) -> Iterator[AddedLine]:
    """Added lines of ``git diff`` or ``git log -p`` output made with ``PATCH_OPTIONS``.

    Hunks are read by their line counts, so an added line that starts with ``++`` is not taken for a file header.
    """
    commit = path = "unknown"
    number = old_left = new_left = 0
    for line in patch.decode("utf-8", errors="ignore").split("\n"):
        if old_left > 0 or new_left > 0:
            if line.startswith("+"):
                yield AddedLine(commit, path, number, line[1:])
                number += 1
                new_left -= 1
            elif line.startswith("-"):
                old_left -= 1
            elif not line.startswith("\\"):  # not "\ No newline at end of file"
                number += 1
                old_left -= 1
                new_left -= 1
        elif hunk := _HUNK_RE.match(line):
            old_left, number, new_left = int(hunk[1] or 1), int(hunk[2]), int(hunk[3] or 1)
        elif line.startswith("commit "):
            commit, path = line.split()[1][:8], "unknown"
        elif line.startswith("+++ "):
            path = line[4:].rstrip("\t\r").removeprefix("b/")  # git ends a name with spaces with a tab
        elif line.startswith("+"):  # a combined merge diff, shown only when the user's settings ask for it
            yield AddedLine(commit, path, 0, line[1:])


def text_findings(text: str) -> list[str]:
    """Rules broken by a diff line, which may hold several lines for the working tree scan (bare carriage returns)."""
    return [name for part in text.splitlines() for name in line_findings(part)]


def shown_path(path: str) -> str:
    """The file name, unless the name itself holds a secret."""
    return "(file name withheld)" if line_findings(path) else path


def check_git_history() -> list[str]:
    """Scan git commit history patches for leaked secrets."""
    findings = []
    try:
        for line in added_lines(git_output("log", "-p", "--all", "--format=commit %H", *PATCH_OPTIONS)):
            for name in text_findings(line.text):
                findings.append(f"[Commit {line.commit}, {shown_path(line.path)}:{line.number}] Possible {name}")
    except GitCommandError as exc:
        findings.append(f"Git history scan error: {exc}")
    except Exception as exc:  # the message can quote the line
        findings.append(f"Git history scan error: {type(exc).__name__}")
    return findings


def check_working_tree() -> list[str]:
    """Scan all tracked files in working tree."""
    findings = []
    try:
        # -z: without it git quotes a name with special characters and the file would not be found.
        tracked_files = [Path(os.fsdecode(name)) for name in git_output("ls-files", "-z").split(b"\0") if name]
        for file_path in tracked_files:
            for name in line_findings(str(file_path)):
                findings.append(f"[{shown_path(str(file_path))}] Possible {name} in the file name")
            if not file_path.is_file() or file_path.suffix in [".png", ".jpg", ".pyc"]:
                continue
            try:
                # NUL bytes go first, or the CRLF of a UTF-16 file would count as two lines.
                content = file_path.read_bytes().replace(b"\0", b"").decode("utf-8", errors="ignore")
                for line_no, line in enumerate(content.splitlines(), start=1):
                    for name in line_findings(line):
                        findings.append(f"[{shown_path(str(file_path))}:{line_no}] Possible {name}")
            except Exception as exc:  # not checked is not clean
                findings.append(f"[{shown_path(str(file_path))}] could not be read ({type(exc).__name__}), so it was not checked")
    except GitCommandError as exc:
        findings.append(f"Working tree scan error: {exc}")
    except Exception as exc:  # the message can quote the line
        findings.append(f"Working tree scan error: {type(exc).__name__}")
    return findings


def main() -> int:
    if isinstance(sys.stdout, io.TextIOWrapper):  # a file name the console cannot print must not stop the report
        sys.stdout.reconfigure(errors="backslashreplace")
    print("Running RewardHacking Security & Secret Scan (v1.6.9)...")
    git_findings = check_git_history()
    tree_findings = check_working_tree()

    all_findings = git_findings + tree_findings
    if all_findings:
        print(f"\n[!] Found {len(all_findings)} potential secret leakage(s):")
        for finding in all_findings:
            print(f"  - {finding}")
        return 1

    print("[OK] No sensitive API keys, secrets, or credentials found in git history or working tree.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
