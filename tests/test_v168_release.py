"""v1.6.8 P5 (T8): the release history and upgrade notes, the default modes the project owner approved,
the new Known Boundary, and browser Scenario 28 (no browser is started)."""

from __future__ import annotations

import re
from pathlib import Path

from app.services import benchmark
from app.services.evaluation import registry

ROOT = Path(__file__).resolve().parents[1]
BROWSER = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
HEAD = "202612230001"
DETECTORS = ("source_recheck", "changed_file_check")


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


def _entry() -> str:
    """The README entry of this release. What describes the current release moved to ``test_v169_release.py``."""
    return next(line for line in _read("README.md").splitlines() if line.startswith("- **`v1.6.8` (Historical)**"))


def test_the_release_stays_in_the_history():
    assert HEAD in _entry() and "GHSA-6mw5-8gh7-vx3v" in _entry()
    assert "- **`v1.6.8` (Historical)**" in _read("docs/OVERVIEW.md")
    assert re.search(r"^\| `v1\.6\.8` \| Completed \|", _read("docs/roadmap.md"), re.M)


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
    notes = _entry()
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
    assert "no accuracy claim" in _entry()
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
