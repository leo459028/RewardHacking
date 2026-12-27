"""v1.6.6 P5: the migration, the release history and upgrade notes, the Known Boundary and Scenario 26 (no browser is
started). What describes the current release moved to ``test_v167_release.py``."""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612230001"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def test_the_migration_is_in_the_chain_and_the_documents_say_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    revisions = {script.revision for script in ScriptDirectory.from_config(config).walk_revisions()}
    assert HEAD in revisions
    for document in ("README.md", "docs/OVERVIEW.md", "docs/migrations.md", "docs/data_model.md", "docs/runbook.md"):
        assert HEAD in _read(document), document


def test_the_release_stays_in_the_history():
    entry = next(line for line in _read("README.md").splitlines() if line.startswith("- **`v1.6.6` (Historical)**"))
    for note in ("`202612230001`", "`GET /v1/metrics`", "`202` instead of `200`", "`/dashboard/change-requests`",
                 "`PLATFORM_API_KEY_DEFAULT_TTL_DAYS`", "`PLATFORM_API_KEY_MAX_TTL_DAYS`", "`API_KEY_MAX_TTL_DAYS`"):
        assert note in entry, note
    assert "do not cover every secondary query" in entry  # what the cross-tenant tests prove, not more
    assert "- **`v1.6.6` (Historical)**" in _read("docs/OVERVIEW.md")
    assert re.search(r"^\| `v1\.6\.6` \| Completed \|", _read("docs/roadmap.md"), re.M)


def test_the_upgrade_notes_are_kept_in_the_runbook():
    """The README keeps one paragraph per old release, so everything a client has to know moved here."""
    notes = _read("docs/runbook.md").split("### 21. Upgrading to `v1.6.6`", 1)[1].split("\n### 22. ", 1)[0]
    for note in ("`202612230001`", "`RH_AUTO_MIGRATE=false`", "`GET /v1/metrics`", "`benchmark_stale`", "api_key_expired`",
                 "`platform_api_keys`", "`403 tenant_mismatch`", "`429 corpus_import_busy`", "`cache_savings`"):
        assert note in notes, note


def test_known_boundaries_name_the_tenant_isolation_limits():
    section = _read("docs/security.md").split("## Known Boundaries & Limitations", 1)[1].split("\n## ", 1)[0]
    isolation = section.split("17. **Tenant Isolation Limits (`v1.6.6`)**", 1)[1].split("\n18. ", 1)[0]
    for fact in ("`finops_admin`", "`auditor`", "`global_read`", "`403`", "`404`", "Revisit:"):
        assert fact in isolation, fact
    admin = section.split("14. **API `admin` Keys Are Platform-Wide**", 1)[1].split("\n15. ", 1)[0]
    for fact in ("cascade", "the CLI creates platform keys without one", "no recorded issuer"):
        assert fact in admin, fact


def test_scenario_26_is_documented_and_run():
    manual = _read("docs/manual_test.md")
    assert "Scenario 26" in manual and "26a" in manual and "26b" in manual
    assert "[Scenario 26a]" in BROWSER and "[Scenario 26b]" in BROWSER
