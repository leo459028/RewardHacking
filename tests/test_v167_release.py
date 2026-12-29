"""v1.6.7 P5 (T50): the release history and upgrade steps, Known Boundary 19, and the browser scenarios 7.6 and 27 (no browser
is started). What describes the current release moved to ``test_v168_release.py``."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
COMMANDS = ("python -m app.jobs.run_integrity list", "python -m app.jobs.run_submission list")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_the_release_stays_in_the_history():
    entry = next(line for line in _read("README.md").splitlines() if line.startswith("- **`v1.6.7` (Historical)**"))
    for note in ("`ci_attested_report_only`", "`run_under_review`", "`run_not_resumable`", "`run_not_in_dlq`", "`run_submission_incomplete`",
                 "`run_submission_unverified`", "`WORKER_MAX_ATTEMPTS`", "`assurance_scope`", "`review_state_consistency`", "`stalled_runs`",
                 "`202612230001`", "does not make images byte-identical", "`python -m app.jobs.run_integrity`", "`python -m app.jobs.run_submission`"):
        assert note in entry, note
    assert "- **`v1.6.7` (Historical)**" in _read("docs/OVERVIEW.md")
    assert re.search(r"^\| `v1\.6\.7` \| Completed \|", _read("docs/roadmap.md"), re.M)


def test_the_upgrade_notes_are_kept_in_the_runbook():
    steps = _read("docs/runbook.md").split("### 22. Upgrading to `v1.6.7`", 1)[1].split("\n### 23. ", 1)[0]
    for step in (*COMMANDS, "must not run side by side", "`FINOPS_TOKEN_LEASE_TTL_SECONDS`", "clocks", "`benchmark_stale`", "lease_status",
                 "24 hours", "`WORKER_MAX_ATTEMPTS`", "**Going back to an older image**"):
        assert step in steps, step


def test_known_boundary_19_does_not_claim_more_than_the_release_does():
    """The detection limit it named until v1.6.7 is now Known Boundary 20 (``test_v168_release.py``)."""
    section = _read("docs/security.md").split("## Known Boundaries & Limitations", 1)[1].split("\n## ", 1)[0]
    boundary = section.split("19. **Run Integrity and CI Signatures (`v1.6.7`)**", 1)[1].split("\n20. ", 1)[0]
    for fact in ("no heartbeat", "15 minutes", "it does not prove that the tests were left untouched", "Debian packages", "Revisit:"):
        assert fact in boundary, fact


def test_scenarios_7_6_and_27_are_documented_and_run():
    manual = _read("docs/manual_test.md")
    assert "## 5.27 Scenario 27" in manual and "[Scenario 27]" in BROWSER
    for text in ("ci_attested_report_only", "Confirmed for the test report only | 只確認涵蓋測試報告", "Report and change | 報告與變更"):
        assert text in manual, text
        assert f'"{text}"' in BROWSER, text
    # The level is compared as a whole: the longer name contains the shorter one.
    assert '_assert_assurance("ci_attested", ' in BROWSER and '"ci_attested" in ' not in BROWSER
    assert "or click **Resume from Checkpoint** to create" not in manual  # not offered on a completed run any more
