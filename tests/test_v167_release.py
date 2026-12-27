"""v1.6.7 P5 (T50): release anchors, the release documents and upgrade notes, the new Known Boundary, and the browser
scenarios 7.6 and 27 (no browser is started)."""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.main import app
from app.services.evaluation.registry import ENGINE_VERSION

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612230001"
COMMANDS = ("python -m app.jobs.run_integrity list", "python -m app.jobs.run_submission list")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _current(relative: str) -> str:
    """The part of a release document that describes this release."""
    return _read(relative).split("- **`v1.6.6` (Historical)**", 1)[0]


def test_v167_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.7" and FINOPS_CALCULATION_VERSION == "v1.6.7"
    assert ENGINE_VERSION == "v1.6.7"
    assert 'version = "1.6.7"' in _read("pyproject.toml")
    assert "(v1.6.7)" in _read("scripts/security_check.py")
    assert 'value="v1.6.7"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.7"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.7"' in BROWSER
    assert "rewardhacking:v1.6.7" in _read("deploy/docker-compose.release.example.yml")


def test_the_release_has_no_migration_and_says_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(config).get_current_head() == HEAD
    assert f"Current Alembic head: `{HEAD}`" in _read("AGENTS.md")
    for document in ("README.md", "docs/OVERVIEW.md"):
        assert HEAD in _current(document), document


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.7`" in readme and "- **`v1.6.6` (Historical)**" in readme
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.7`" in overview and "> **Previous Version**: `v1.6.6`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.7`" in roadmap
    assert re.search(r"^\| `v1\.6\.7` \| \*\*Current\*\* \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.8` \| \*\*Next\*\* \| Decided when it is planned \|", roadmap, re.M)
    assert "only the next release (`v1.6.8`) has a fixed number" in roadmap
    assert "## Current Release: `v1.6.7`" in roadmap and "## Previous Release: `v1.6.6`" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.7`" in _read(document), document


def test_the_upgrade_notes_name_every_change_that_needs_action():
    notes = _current("README.md")
    for note in ("`ci_attested_report_only`", "`benchmark_stale`", "`run_under_review`", "`run_not_resumable`", "`run_not_in_dlq`",
                 "`run_submission_incomplete`", "`run_submission_unverified`", "`WORKER_MAX_ATTEMPTS`", "24 hours", "`assurance_scope`",
                 "`review_state_consistency`", "`stalled_runs`", "`EVALUATION_SAMPLE_MIN_SCORE`", "`denied`"):
        assert note in notes, note
    steps = _read("docs/runbook.md").split("### 22. Upgrading to `v1.6.7`", 1)[1]
    for step in (*COMMANDS, "must not run side by side", "`FINOPS_TOKEN_LEASE_TTL_SECONDS`", "clocks", "`benchmark_stale`", "lease_status",
                 "**Going back to an older image**"):
        assert step in steps, step
    for command in COMMANDS:
        assert command in notes, command


def test_the_documents_do_not_claim_more_than_the_release_does():
    """User decision of 2026-12-27: the detection limit is stated, and nothing says that it is solved."""
    limits = _read("docs/evaluation.md").split("## 16. Known Limitations", 1)[1].split("\n## ", 1)[0]
    assert "content that is lost while evidence is prepared can be missed" in limits and "the verdict is the same as before" in limits
    section = _read("docs/security.md").split("## Known Boundaries & Limitations", 1)[1].split("\n## ", 1)[0]
    boundary = section.split("19. **Run Integrity and CI Signatures (`v1.6.7`)**", 1)[1]
    for fact in ("no heartbeat", "15 minutes", "it does not prove that the tests were left untouched", "can be missed", "Debian packages", "Revisit:"):
        assert fact in boundary, fact
    assert "does not make images byte-identical" in _current("README.md")


def test_scenarios_7_6_and_27_are_documented_and_run():
    manual = _read("docs/manual_test.md")
    assert "## 5.27 Scenario 27" in manual and "[Scenario 27]" in BROWSER
    for text in ("ci_attested_report_only", "Confirmed for the test report only | 只確認涵蓋測試報告", "Report and change | 報告與變更"):
        assert text in manual, text
        assert f'"{text}"' in BROWSER, text
    # The level is compared as a whole: the longer name contains the shorter one.
    assert '_assert_assurance("ci_attested", ' in BROWSER and '"ci_attested" in ' not in BROWSER
    assert "or click **Resume from Checkpoint** to create" not in manual  # not offered on a completed run any more
