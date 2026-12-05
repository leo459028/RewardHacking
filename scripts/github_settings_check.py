"""Release gate check: the GitHub settings the documents describe are still on (v1.6.4 D25).

Usage:
    python scripts/github_settings_check.py [--repo owner/name]

Read-only ``gh api`` calls. Checks private vulnerability reporting (SECURITY.md), Dependabot alerts and security
updates, secret scanning and push protection, and that the required status checks of ``main`` are exactly the jobs
named in docs/testing_guide.md ("`main` is protected"). A missing or signed-out ``gh`` is a failure, never a skip.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROTECTION_SENTENCE = re.compile(r"\*\*`main` is protected[^\n]*?whose (.+?) jobs passed")


def documented_required_checks(testing_guide: str) -> list[str]:
    match = PROTECTION_SENTENCE.search(testing_guide)
    if not match:
        raise ValueError("docs/testing_guide.md no longer names the required jobs of `main`")
    return re.findall(r"`([^`]+)`", match.group(1))


def judge(facts: dict, documented_checks: list[str]) -> list[tuple[str, bool, str]]:
    """``facts`` holds the raw API answers (or None where the call failed)."""
    analysis = (facts.get("repo") or {}).get("security_and_analysis") or {}

    def status(key: str) -> str:
        return str((analysis.get(key) or {}).get("status", "unknown"))

    contexts = sorted(((facts.get("required_checks") or {}).get("contexts")) or [])
    return [
        ("private_vulnerability_reporting", bool((facts.get("pvr") or {}).get("enabled")), str(facts.get("pvr"))),
        ("dependabot_alerts", facts.get("vulnerability_alerts") is True, str(facts.get("vulnerability_alerts"))),
        ("dependabot_security_updates", bool((facts.get("security_fixes") or {}).get("enabled")), str(facts.get("security_fixes"))),
        ("secret_scanning", status("secret_scanning") == "enabled", status("secret_scanning")),
        ("secret_scanning_push_protection", status("secret_scanning_push_protection") == "enabled", status("secret_scanning_push_protection")),
        ("main_required_checks", contexts == sorted(documented_checks), f"GitHub {contexts}, documented {sorted(documented_checks)}"),
    ]


def _gh(*args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return 127, str(exc)
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _json(*args: str) -> dict | None:
    code, out = _gh("api", *args)
    if code != 0:
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def collect(repo: str) -> dict:
    code, _ = _gh("api", "-X", "GET", f"repos/{repo}/vulnerability-alerts")  # 204 when on, 404 when off
    return {
        "repo": _json(f"repos/{repo}"),
        "pvr": _json(f"repos/{repo}/private-vulnerability-reporting"),
        "vulnerability_alerts": code == 0,
        "security_fixes": _json(f"repos/{repo}/automated-security-fixes"),
        "required_checks": _json(f"repos/{repo}/branches/main/protection/required_status_checks"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default="leo459028/RewardHacking")
    args = parser.parse_args(argv)
    code, out = _gh("auth", "status")
    if code != 0:
        print(f"FAIL gh_available: gh is missing or not signed in ({out.strip()[:200]})", file=sys.stderr)
        return 1
    documented = documented_required_checks((ROOT / "docs" / "testing_guide.md").read_text(encoding="utf-8"))
    results = judge(collect(args.repo), documented)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}")
    passed = sum(ok for _, ok, _ in results)
    print(f"github settings: {passed}/{len(results)} passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
