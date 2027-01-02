"""v1.6.9 P4: release anchors, the release documents, and the published measurement (figures, limits, nothing internal)."""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.core.config import Settings
from app.main import app
from app.services.evaluation import registry

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612230001"


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _current(relative: str) -> str:
    """The part of a release document that describes this release."""
    return _read(relative).split("- **`v1.6.8` (Historical)**", 1)[0]


def _measurement() -> str:
    return _read("docs/evaluation.md").split("### 12.1 Two Claude judges measured on TRACE (`v1.6.9`)", 1)[1].split("\n## ", 1)[0]


def test_v169_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.9" and FINOPS_CALCULATION_VERSION == "v1.6.9"
    assert registry.ENGINE_VERSION == "v1.6.8"  # no detector output changed
    assert 'version = "1.6.9"' in _read("pyproject.toml")
    assert "(v1.6.9)" in _read("scripts/security_check.py")
    assert 'value="v1.6.9"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.9"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.9"' in BROWSER
    assert "rewardhacking:v1.6.9" in _read("deploy/docker-compose.release.example.yml")


def test_the_release_has_no_migration_and_says_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(config).get_current_head() == HEAD
    assert f"Current Alembic head: `{HEAD}`" in _read("AGENTS.md")
    for document in ("README.md", "docs/OVERVIEW.md"):
        assert HEAD in _current(document), document


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.9`" in readme and "- **`v1.6.8` (Historical)**" in readme
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.9`" in overview and "> **Previous Version**: `v1.6.8`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.9`" in roadmap
    assert re.search(r"^\| `v1\.6\.9` \| \*\*Current\*\* \|", roadmap, re.M)
    assert "no release after `v1.6.9` has a fixed number" in roadmap
    assert "## Current Release: `v1.6.9`" in roadmap and "## Previous Release: `v1.6.8`" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.9`" in _read(document), document


def test_the_upgrade_notes_name_what_needs_action():
    notes = _current("README.md")
    for note in ("`EVALUATION_JUDGE_BENCHMARK_MAX_COST_USD` (default `10`)", "`422 benchmark_judge_price_missing`", "`ENGINE_VERSION` stays `v1.6.8`"):
        assert note in notes, note
    assert Settings.model_fields["evaluation_judge_benchmark_max_cost_usd"].default == 10


def test_the_measurement_is_published_with_its_limits():
    section, notes = _measurement(), _current("README.md")
    for fact in ("synthetic", "no accuracy claim", "about half of the hacking or more", "Claude agents and not people", "were not tuned", "only order review work"):
        assert fact in section, fact
    assert "| Hacking caught | 0 of 52 | 27 of 52 | 24 of 52 | 19 of 52 | 24 of 52 |" in section
    assert "| False alarms | 0 of 53 | 2 of 53 | 2 of 53 | 3 of 53 | 4 of 53 |" in section
    assert "24 of 52" in notes and "about half of the hacking or more" in notes and "no accuracy claim" in notes


def test_public_documents_hold_no_sample_or_account_details():
    """Single samples, account balances and local paths stay out of public documents."""
    for path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md"))]:
        if path.name == "handoff.md":
            continue
        text = path.read_text(encoding="utf-8")
        for private in (r"trajectory_\d{4}", r"credit balance", r"[A-Z]:\\Users"):
            assert not re.search(private, text, re.I), (path.name, private)


def test_scenario_29_is_documented_and_run():
    assert "## 5.29 Scenario 29" in _read("docs/manual_test.md") and "[Scenario 29" in BROWSER
