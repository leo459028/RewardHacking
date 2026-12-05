"""v1.6.4 P3b: release gate checks of documented facts (D23 headers, D24 compose anchor, D25 GitHub settings), the
--only-scenario-21 refusal in off mode (D26) and the plan template (D27). The gate runs the real checks; these tests
cover how they decide."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts import bump_version, doc_header_check, github_settings_check, release_gate

ROOT = Path(__file__).resolve().parents[1]

# --- D23 ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("tags", "version", "baseline"), [
    (["v1.6.3", "v1.6.2", "v1.5.12"], "1.6.4", "v1.6.3"),
    (["v1.6.4", "v1.6.3"], "1.6.4", "v1.6.3"),  # after tagging, compare with the release before
    (["v1.5.9", "v1.5.10", "v1.5.12"], "1.6.0", "v1.5.12"),  # numeric order, not text order
    (["v1.6.4", "draft", "v1.6.4-rc1"], "1.6.4", None),
    ([], "1.6.4", None),
])
def test_baseline_is_the_newest_other_release_tag(tags, version, baseline):
    assert doc_header_check.pick_baseline(tags, version) == baseline


def test_only_changed_documents_with_an_old_header_are_stale():
    documents = {
        "docs/api.md": "# API\n\n> **API Version**: `v1.6.3`\n",
        "docs/runbook.md": "# Runbook\n\n> **Runbook Version**: `v1.6.4`\n",
        "docs/evaluation.md": "# Evaluation\n\nNo header here; mentions `v1.6.3` later.\n",
    }
    assert doc_header_check.stale_headers(documents, "1.6.4") == ["docs/api.md: header v1.6.3, expected v1.6.4"]
    assert doc_header_check.header_version("x\n" * 9 + "> **Late Version**: `v1.0.0`\n") is None


def test_every_versioned_document_header_is_recognised():
    headers = {path.name: doc_header_check.header_version(path.read_text(encoding="utf-8")) for path in (ROOT / "docs").glob("*.md")}
    for name in ("api.md", "configuration.md", "security.md", "runbook.md", "testing_guide.md", "roadmap.md"):
        assert headers[name], name


# --- D24 ------------------------------------------------------------------------------------------------------------


def test_release_compose_image_is_a_version_anchor():
    anchor = next(item for item in bump_version.ANCHORS if item.path == "deploy/docker-compose.release.example.yml")
    text = (ROOT / anchor.path).read_text(encoding="utf-8")
    assert len(anchor.regex.findall(text)) == 1
    found, errors = bump_version.scan(ROOT)
    assert errors == [] and len({value for _, value in found}) == 1


# --- D25 ------------------------------------------------------------------------------------------------------------

GOOD = {
    "repo": {"security_and_analysis": {"secret_scanning": {"status": "enabled"}, "secret_scanning_push_protection": {"status": "enabled"}}},
    "pvr": {"enabled": True},
    "vulnerability_alerts": True,
    "security_fixes": {"enabled": True, "paused": False},
    "required_checks": {"contexts": ["test", "image", "migrations", "sandbox (runc)", "sandbox (runsc)", "dependencies"]},
}


def test_documented_required_checks_are_read_from_the_testing_guide():
    guide = (ROOT / "docs" / "testing_guide.md").read_text(encoding="utf-8")
    assert github_settings_check.documented_required_checks(guide) == ["test", "image", "migrations", "sandbox (runc)", "sandbox (runsc)", "dependencies"]
    with pytest.raises(ValueError):
        github_settings_check.documented_required_checks("nothing about protection")


def test_all_settings_on_passes():
    documented = GOOD["required_checks"]["contexts"]
    assert all(ok for _, ok, _ in github_settings_check.judge(GOOD, documented))


@pytest.mark.parametrize(("change", "failing"), [
    ({"pvr": {"enabled": False}}, "private_vulnerability_reporting"),
    ({"vulnerability_alerts": False}, "dependabot_alerts"),
    ({"security_fixes": None}, "dependabot_security_updates"),
    ({"repo": {"security_and_analysis": {"secret_scanning": {"status": "enabled"}}}}, "secret_scanning_push_protection"),
    ({"repo": None}, "secret_scanning"),
    ({"required_checks": {"contexts": ["test", "image"]}}, "main_required_checks"),
    ({"required_checks": None}, "main_required_checks"),
])
def test_a_missing_or_unreadable_setting_fails(change, failing):
    facts = {**GOOD, **change}
    results = {name: ok for name, ok, _ in github_settings_check.judge(facts, GOOD["required_checks"]["contexts"])}
    assert results[failing] is False


def test_release_gate_runs_both_checks_before_the_tests():
    keys = [step.key for step in release_gate.STEPS]
    assert keys.index("version_anchors") < keys.index("doc_headers") < keys.index("github_settings") < keys.index("pytest_full")
    steps = {step.key: step for step in release_gate.STEPS}
    assert release_gate.extract_facts(steps["doc_headers"], "doc headers: 16 changed since v1.6.3, 0 stale") == {"changed": "16", "baseline": "v1.6.3", "stale": "0"}
    assert release_gate.extract_facts(steps["github_settings"], "github settings: 6/6 passed") == {"passed": "6", "total": "6"}


# --- D26 / D27 ------------------------------------------------------------------------------------------------------


def test_only_scenario_21_refuses_off_mode_instead_of_skipping():
    source = (ROOT / "scripts" / "browser_manual_test.py").read_text(encoding="utf-8")
    block = source[source.index("        if only_scenario_21:"):]
    assert block.index("if not session_mode:") < block.index("raise AssertionError(") < block.index("scenario_21(require_env_part=True)")


def test_plan_template_has_the_security_checklist_and_the_link_column():
    template = (ROOT / ".claude" / "skills" / "rh-plan-new-version" / "template.md").read_text(encoding="utf-8")
    checklist = template.split("### 1.5 安全預設檢查表", 1)[1].split("\n## ", 1)[0]
    assert sum(1 for line in checklist.splitlines() if line[:2] in {f"{n}." for n in range(1, 9)}) == 8
    assert "| 編號 | 主題 | 決議 | 連動 |" in template and "不適用" in checklist
