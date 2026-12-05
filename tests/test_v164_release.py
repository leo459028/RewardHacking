"""v1.6.4 P4: release anchors, the release documents, the Known Boundaries Revisit lines and the Alembic head
(no browser is started)."""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.main import app
from app.services.evaluation.registry import ENGINE_VERSION

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612050001"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _known_boundaries() -> str:
    return _read("docs/security.md").split("## Known Boundaries & Limitations", 1)[1].split("\n## ", 1)[0]


def test_v164_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.4" and FINOPS_CALCULATION_VERSION == "v1.6.4"
    assert ENGINE_VERSION == "v1.6.5"  # v1.6.5 added the trajectory detector
    assert 'version = "1.6.4"' in _read("pyproject.toml")
    assert "(v1.6.4)" in _read("scripts/security_check.py")
    assert 'value="v1.6.4"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.4"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.4"' in BROWSER
    assert "rewardhacking:v1.6.4" in _read("deploy/docker-compose.release.example.yml")


def test_alembic_head_is_the_finops_alignment_and_the_documents_say_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(config).get_current_head() == HEAD
    assert f"Current Alembic head: `{HEAD}`" in _read("AGENTS.md")
    current = _read("README.md").split("### Release History", 1)[0]
    assert f"Alembic head `{HEAD}`" in current
    assert f"Alembic head `{HEAD}`" in _read("docs/OVERVIEW.md").split("- **`v1.6.3` (Historical)**", 1)[0]


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.4`" in readme and "- **`v1.6.3` (Historical)**" in readme
    assert "In development on the" not in readme  # the development note is replaced by the release notes
    current = readme.split("### Release History", 1)[0]
    for note in ("ACCESS EXCLUSIVE", "`end_user` keys now get `403", "`approver`", "`DASHBOARD_CSRF_SECRET`",
                 "`admin` / `admin` included", "checks the tenant before writing", "`key:<id>`"):
        assert note in current, note  # plan D29: the upgrade notes
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.4`" in overview and "> **Previous Version**: `v1.6.3`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.4`" in roadmap
    assert re.search(r"^\| `v1\.6\.4` \| \*\*Current\*\* \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.5` \| \*\*Next\*\* \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.3` \| Completed \|", roadmap, re.M)
    assert "only the next release (`v1.6.5`) has a fixed number" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.4`" in _read(document), document


def test_authentication_and_integrity_boundaries_carry_a_revisit_condition():
    """Plan D30: a trigger condition, never a release number; only these items get one."""
    section = _known_boundaries()
    items = re.split(r"\n(?=\d+a?\. \*\*)", section)
    revisit = {re.match(r"(\d+a?)\.", item).group(1) for item in items if re.match(r"\d+a?\.", item) and "\n   Revisit: " in item}
    assert revisit == {"1a", "5", "6", "7", "7a", "8", "14"}
    for line in re.findall(r"^   Revisit: .*$", section, re.M):
        assert not re.search(r"v\d+\.\d+", line), line


def test_admin_key_boundary_points_at_the_written_design_without_its_undecided_details():
    item = _known_boundaries().split("14. **API `admin` Keys Are Platform-Wide**", 1)[1]
    assert "the design was written during `v1.6.4`" in item
    assert "platform_admin" not in _read("docs/security.md")  # undecided proposals stay out of public documents
