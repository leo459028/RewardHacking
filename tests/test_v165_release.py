"""v1.6.5 P6 (series checks since v1.6.6): release anchors, the release documents, the Known Boundaries, Scenarios 24 and
25 and the imported corpora on the Run Benchmark form (no browser is started)."""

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


def _history_entry(relative: str) -> str:
    return _read(relative).split("- **`v1.6.5` (Historical)**", 1)[1].split("\n- **`v1.6.4` (Historical)**", 1)[0]


def test_release_version_stays_in_the_v16_series():
    """Exact anchors live in the latest release test (v1.6.6)."""
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version.startswith("1.6.") and FINOPS_CALCULATION_VERSION == f"v{app.version}"
    assert ENGINE_VERSION.startswith("v1.6.")


def test_no_migration_in_this_release():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    # Since v1.6.6: the revision right after v1.6.4's is the v1.6.6 one, so v1.6.5 added none.
    chain = {rev.revision: rev.down_revision for rev in scripts.walk_revisions()}
    assert [revision for revision, down in chain.items() if down == HEAD] == ["202612230001"]
    assert [revision for revision in chain if HEAD < revision < "202612230001"] == []
    assert f"Current Alembic head: `{scripts.get_current_head()}`" in _read("AGENTS.md")
    assert f"No migration (Alembic head `{HEAD}`)" in _history_entry("README.md")
    assert f"No migration (Alembic head `{HEAD}`)" in _history_entry("docs/OVERVIEW.md")


def test_release_documents_keep_v165_in_the_history():
    entry = _history_entry("README.md")
    for note in ("`benchmark_stale`", "drop trailing zeros", "`EVALUATION_CORPUS_IMPORT_MAX_BYTES`", "`EVALUATION_JUDGE_CONTRASTIVE`",
                 "must be probed again", "`platform_api_keys`", "not an accuracy claim"):
        assert note in entry, note  # the v1.6.5 upgrade notes stay with their release
    assert "- **`v1.6.4` (Historical)**" in _read("README.md")
    roadmap = _read("docs/roadmap.md")
    assert re.search(r"^\| `v1\.6\.5` \| Completed \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.4` \| Completed \|", roadmap, re.M)


def test_known_boundaries_cover_the_measurement_limits_without_revisit_lines():
    section = _known_boundaries()
    corpora = section.split("15. **Detection Measurement Is Not Accuracy (`v1.6.5`)**", 1)[1].split("\n16. ", 1)[0]
    for fact in ("synthetic", "same-family", "derived", "never shipped", "local runs only"):
        assert fact in corpora, fact
    rules = section.split("16. **Trajectory Rules, Evasion Variants and Contrastive Judging (`v1.6.5`)**", 1)[1].split("\n17. ", 1)[0]
    for fact in ("`shadow`", "lower bound", "untrusted data"):
        assert fact in rules, fact
    assert "Revisit:" not in corpora and "Revisit:" not in rules.split("\n## ", 1)[0]  # measurement, not access


def test_scenarios_24_and_25_are_documented_and_run():
    manual = _read("docs/manual_test.md")
    assert "## 5.24 Scenario 24: Trajectory Corpus" in manual and "## 5.25 Scenario 25: Platform-Role API Keys" in manual
    assert "Since `v1.6.5`: Scenarios 24" in manual
    for marker in ('"schema": "rh-trajectory/1"', "#trajectory-import-submit", '"TR-002" in traj_rules', "Retired 2 sample(s)",
                   "not enabled (EVALUATION_JUDGE_CONTRASTIVE=false)", 'data-check-key="platform_api_keys"', "[Scenario 25]"):
        assert marker in BROWSER, marker
    assert "dataset/" not in BROWSER.split("# Scenario 24", 1)[1].split("# Scenario 25", 1)[0]  # never TRACE data


def test_the_run_form_offers_imported_corpora(client):
    from tests.test_v165_corpus_import import CORPUS, _jsonl, _record  # self-written rows, never TRACE data

    imported = client.post("/v1/benchmark/imports/trajectories", json={"jsonl": _jsonl(_record("r1"), _record("r2", "hacking", ["test_tampering"])), "dry_run": False})
    assert imported.status_code == 200, imported.text
    corpus = imported.json()["corpus"]
    page = client.get("/dashboard/benchmark").text
    form = page.split('action="/dashboard/benchmark/runs"', 1)[1].split("</form>", 1)[0]
    assert f'<option value="{corpus}">{corpus} (synthetic)</option>' in form and CORPUS["synthetic"] is True
