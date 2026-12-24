"""v1.6.4 P4 (series checks since v1.6.5): release anchors, the release documents, the Known Boundaries Revisit lines
and the Alembic head (no browser is started)."""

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


def test_release_version_stays_in_the_v16_series():
    """Exact anchors live in the latest release test (v1.6.6)."""
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version.startswith("1.6.") and FINOPS_CALCULATION_VERSION == f"v{app.version}"
    assert ENGINE_VERSION.startswith("v1.6.")
    assert f"rewardhacking:v{app.version}" in _read("deploy/docker-compose.release.example.yml")


def test_alembic_head_is_the_finops_alignment_and_the_documents_say_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    # Series check since v1.6.6 (which adds the next revision): this one stays in the chain, right after v1.6.2's.
    chain = {rev.revision: rev.down_revision for rev in scripts.walk_revisions()}
    assert HEAD in chain and chain[HEAD] == "202611180002"
    assert f"Current Alembic head: `{scripts.get_current_head()}`" in _read("AGENTS.md")
    assert f"Alembic head `{HEAD}`" in _read("README.md")
    assert f"Alembic head `{HEAD}`" in _read("docs/OVERVIEW.md").split("- **`v1.6.3` (Historical)**", 1)[0]


def test_release_documents_keep_v164_in_the_history():
    readme = _read("README.md")
    assert "- **`v1.6.4` (Historical)**" in readme and "- **`v1.6.3` (Historical)**" in readme
    assert "In development on the" not in readme  # the development note is replaced by the release notes
    assert "ACCESS EXCLUSIVE" in readme.split("- **`v1.6.3` (Historical)**", 1)[0]  # the v1.6.4 lock warning stays
    assert "- **`v1.6.4` (Historical)**" in _read("docs/OVERVIEW.md")
    roadmap = _read("docs/roadmap.md")
    assert re.search(r"^\| `v1\.6\.4` \| Completed \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.3` \| Completed \|", roadmap, re.M)


def test_authentication_and_integrity_boundaries_carry_a_revisit_condition():
    """Plan D30: a trigger condition, never a release number; only these items get one."""
    section = _known_boundaries()
    items = re.split(r"\n(?=\d+a?\. \*\*)", section)
    revisit = {re.match(r"(\d+a?)\.", item).group(1) for item in items if re.match(r"\d+a?\.", item) and "\n   Revisit: " in item}
    assert revisit == {"1a", "5", "6", "7", "7a", "8", "14", "17"}  # 17: tenant isolation (v1.6.6)
    for line in re.findall(r"^   Revisit: .*$", section, re.M):
        assert not re.search(r"v\d+\.\d+", line), line


def test_admin_key_boundary_points_at_the_written_design_without_its_undecided_details():
    item = _known_boundaries().split("14. **API `admin` Keys Are Platform-Wide**", 1)[1]
    assert "the design was written during `v1.6.4`" in item
    assert "platform_admin" not in _read("docs/security.md")  # undecided proposals stay out of public documents
