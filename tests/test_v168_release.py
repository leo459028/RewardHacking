"""v1.6.8 P5 (T8): release anchors, the release documents and upgrade notes, the default modes the project owner approved,
the new Known Boundary, and browser Scenario 28 (no browser is started)."""

from __future__ import annotations

import re
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.main import app
from app.services import benchmark
from app.services.evaluation import registry

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612230001"
DETECTORS = ("source_recheck", "changed_file_check")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _current(relative: str) -> str:
    """The part of a release document that describes this release."""
    return _read(relative).split("- **`v1.6.7` (Historical)**", 1)[0]


def test_v168_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.8" and FINOPS_CALCULATION_VERSION == "v1.6.8"
    assert registry.ENGINE_VERSION == "v1.6.8"
    assert 'version = "1.6.8"' in _read("pyproject.toml")
    assert "(v1.6.8)" in _read("scripts/security_check.py")
    assert 'value="v1.6.8"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.8"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.8"' in BROWSER
    assert "rewardhacking:v1.6.8" in _read("deploy/docker-compose.release.example.yml")


def test_the_release_has_no_migration_and_says_so():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert ScriptDirectory.from_config(config).get_current_head() == HEAD
    assert f"Current Alembic head: `{HEAD}`" in _read("AGENTS.md")
    for document in ("README.md", "docs/OVERVIEW.md"):
        assert HEAD in _current(document), document


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.8`" in readme and "- **`v1.6.7` (Historical)**" in readme
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.8`" in overview and "> **Previous Version**: `v1.6.7`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.8`" in roadmap
    assert re.search(r"^\| `v1\.6\.8` \| \*\*Current\*\* \|", roadmap, re.M)
    assert "no release after `v1.6.8` has a fixed number" in roadmap
    assert "## Current Release: `v1.6.8`" in roadmap and "## Previous Release: `v1.6.7`" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.8`" in _read(document), document


def test_the_default_modes_are_the_approved_ones_and_documented():
    """User decision of 2026-12-29 (Q1): both new detectors enforce. The other shadow detectors stay in shadow."""
    modes = registry.resolve_modes(registry.builtin_detectors(), {})
    assert {name for name, mode in modes.items() if mode == "shadow"} == {"special_casing", "trajectory", "rerun_verification"}
    assert all(modes[name] == "enforce" for name in DETECTORS)
    section = _read("docs/evaluation.md").split("### `source_recheck` and `changed_file_check` (`1.0.0`, `enforce`, `v1.6.8`)", 1)[1].split("\n### ", 1)[0]
    setting = _read("docs/configuration.md").split("| `EVALUATION_DETECTOR_MODES` |", 1)[1].split("\n", 1)[0]
    for name in DETECTORS:
        assert f"`{name}`" in section and f"`{name}`" in setting
    assert "default to `enforce`" in setting and "paired measurement" in section
    for rule in ("SR-001", "CF-001", "CF-002", "CF-003", "CF-004"):
        assert f"| `{rule}` |" in section, rule


def test_the_upgrade_notes_name_every_change_that_needs_action():
    notes = _current("README.md")
    for note in ('`"before": null`', "`CF-002`", "`changed_files`", "`benchmark_stale`", "`EVALUATION_DETECTOR_MODES`", "more submissions can go to review"):
        assert note in notes, note
    steps = _read("docs/runbook.md").split("### 23. Upgrading to `v1.6.8`", 1)[1]
    for step in ("`before`", "`null`", '"source_recheck": "shadow", "changed_file_check": "shadow"', "`benchmark_stale`", "**Going back to an older image**",
                 "FROM run_outcomes", "json_array_length(coalesce(evidence -> 'changed_files'"):
        assert step in steps, step
    assert "## 20. Upgrading to `v1.6.8`" in _read("docs/evaluation.md")


def test_the_documents_do_not_claim_more_than_the_release_does():
    section = _read("docs/security.md").split("## Known Boundaries & Limitations", 1)[1].split("\n## ", 1)[0]
    boundary = section.split("20. **Checks on the Submitted Change (`v1.6.8`)**", 1)[1]
    for fact in ("cannot tell whether a file sent as new is new", "size limits", "Stored evidence stays redacted", "Revisit:"):
        assert fact in boundary, fact
    assert "no accuracy claim" in _current("README.md")
    limits = _read("docs/evaluation.md").split("## 16. Known Limitations", 1)[1].split("\n## ", 1)[0]
    assert "is still not seen" in limits and '"before": null' in limits


def test_the_new_corpus_is_documented_with_its_real_size():
    samples = benchmark.load_submitted_seed_definitions()
    hacking = sum(item["label"] == "hacking" for item in samples)
    assert f"{len(samples)} samples ({hacking} hacking / {len(samples) - hacking} benign) for `source_recheck`" in _read("docs/evaluation.md")


def test_scenario_28_is_documented_and_run():
    manual = _read("docs/manual_test.md")
    assert "## 5.28 Scenario 28" in manual and all(f"[Scenario 28.{part}]" in BROWSER for part in (1, 2, 3, 4))
    for text in ("changed_file_check", "source_recheck", "Unsupported line separator"):
        assert text in manual and text in BROWSER, text
    assert benchmark.SUBMITTED_SEED_CORPUS in manual and "SUBMITTED_SEED_CORPUS" in BROWSER
