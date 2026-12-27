"""v1.6.6 P5: release anchors, the migration, the release documents and upgrade notes, the new Known Boundary and
Scenario 26 (no browser is started)."""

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


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _current(relative: str) -> str:
    """The part of a release document that describes this release."""
    return _read(relative).split("- **`v1.6.5` (Historical)**", 1)[0]


def test_v166_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.6" and FINOPS_CALCULATION_VERSION == "v1.6.6"
    assert ENGINE_VERSION == "v1.6.7"  # v1.6.6 changed no detector or verdict rule; v1.6.7 D12 did
    assert 'version = "1.6.6"' in _read("pyproject.toml")
    assert "(v1.6.6)" in _read("scripts/security_check.py")
    assert 'value="v1.6.6"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.6"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.6"' in BROWSER
    assert "rewardhacking:v1.6.6" in _read("deploy/docker-compose.release.example.yml")


def test_the_migration_is_the_head_and_the_documents_say_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(config).get_current_head() == HEAD
    assert f"Current Alembic head: `{HEAD}`" in _read("AGENTS.md")
    for document in ("README.md", "docs/OVERVIEW.md"):
        assert HEAD in _current(document), document
    for document in ("docs/migrations.md", "docs/data_model.md", "docs/runbook.md"):
        assert HEAD in _read(document), document


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.6`" in readme and "- **`v1.6.5` (Historical)**" in readme
    notes = _current("README.md")
    for note in ("`202612230001`", "`RH_AUTO_MIGRATE=false`", "`GET /v1/metrics`", "`202` instead of `200`", "`benchmark_stale`",
                 "api_key_expired`", "`platform_api_keys`", "`/dashboard/change-requests`", "`PLATFORM_API_KEY_DEFAULT_TTL_DAYS`",
                 "`PLATFORM_API_KEY_MAX_TTL_DAYS`", "`API_KEY_MAX_TTL_DAYS`"):
        assert note in notes, note  # the upgrade notes
    assert "do not cover every secondary query" in notes  # what the cross-tenant tests prove, not more
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.6`" in overview and "> **Previous Version**: `v1.6.5`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.6`" in roadmap
    assert re.search(r"^\| `v1\.6\.6` \| \*\*Current\*\* \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.7` \| \*\*Next\*\* \|", roadmap, re.M)
    assert "only the next release (`v1.6.7`) has a fixed number" in roadmap
    assert "## Current Release: `v1.6.6`" in roadmap and "## Previous Release: `v1.6.5`" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.6`" in _read(document), document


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
