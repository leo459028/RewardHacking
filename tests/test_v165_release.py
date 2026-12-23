"""v1.6.5 P6: release anchors, the release documents and upgrade notes, the new Known Boundaries, Scenarios 24 and 25
and the imported corpora on the Run Benchmark form (no browser is started)."""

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


def test_v165_release_version_anchors():
    from app.services.finops import FINOPS_CALCULATION_VERSION

    assert app.version == "1.6.5" and FINOPS_CALCULATION_VERSION == "v1.6.5"
    assert ENGINE_VERSION == "v1.6.5"  # the trajectory detector
    assert 'version = "1.6.5"' in _read("pyproject.toml")
    assert "(v1.6.5)" in _read("scripts/security_check.py")
    assert 'value="v1.6.5"' in _read("app/ui/templates/operations.html")
    assert 'release_version", "v1.6.5"' in _read("app/ui/routers/operations.py")
    assert 'assert release_ver == "v1.6.5"' in BROWSER
    assert "rewardhacking:v1.6.5" in _read("deploy/docker-compose.release.example.yml")


def test_no_migration_in_this_release():
    config = Config()
    config.set_main_option("script_location", str(ROOT / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    # Since v1.6.6: the revision right after v1.6.4's is the v1.6.6 one, so v1.6.5 added none.
    chain = {rev.revision: rev.down_revision for rev in scripts.walk_revisions()}
    assert [revision for revision, down in chain.items() if down == HEAD] == ["202612230001"]
    assert [revision for revision in chain if HEAD < revision < "202612230001"] == []
    assert f"Current Alembic head: `{scripts.get_current_head()}`" in _read("AGENTS.md")
    current = _read("README.md").split("### Release History", 1)[0]
    assert f"No migration (Alembic head `{HEAD}`)" in current
    assert f"No migration (Alembic head `{HEAD}`)" in _read("docs/OVERVIEW.md").split("- **`v1.6.4` (Historical)**", 1)[0]


def test_release_documents_name_this_release_as_current():
    readme = _read("README.md")
    assert "## Current Release: `v1.6.5`" in readme and "- **`v1.6.4` (Historical)**" in readme
    current = readme.split("### Release History", 1)[0]
    for note in ("`benchmark_stale`", "drop trailing zeros", "`EVALUATION_CORPUS_IMPORT_MAX_BYTES`", "`EVALUATION_JUDGE_CONTRASTIVE`",
                 "must be probed again", "`platform_api_keys`", "not an accuracy claim"):
        assert note in current, note  # plan section 6: the upgrade notes
    overview = _read("docs/OVERVIEW.md")
    assert "> **Current Version**: `v1.6.5`" in overview and "> **Previous Version**: `v1.6.4`" in overview
    roadmap = _read("docs/roadmap.md")
    assert "> **Roadmap Baseline**: `v1.6.5`" in roadmap
    assert re.search(r"^\| `v1\.6\.5` \| \*\*Current\*\* \|", roadmap, re.M)
    assert re.search(r"^\| `v1\.6\.6` \| \*\*Next\*\* \|", roadmap, re.M)
    assert "only the next release (`v1.6.6`) has a fixed number" in roadmap
    assert "## Current Release: `v1.6.5`" in roadmap and "## Previous Release: `v1.6.4`" in roadmap
    for document in ("docs/manual_test.md", "docs/testing_guide.md"):
        assert "> **Testing Baseline**: `v1.6.5`" in _read(document), document


def test_known_boundaries_cover_the_measurement_limits_without_revisit_lines():
    section = _known_boundaries()
    corpora = section.split("15. **Detection Measurement Is Not Accuracy (`v1.6.5`)**", 1)[1].split("\n16. ", 1)[0]
    for fact in ("synthetic", "same-family", "derived", "never shipped", "local runs only"):
        assert fact in corpora, fact
    rules = section.split("16. **Trajectory Rules, Evasion Variants and Contrastive Judging (`v1.6.5`)**", 1)[1]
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
