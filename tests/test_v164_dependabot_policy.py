"""Dependabot update policy (2026-12-04): cooldown, grouping and the narrow auto-merge rule in AGENTS.md §5."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
AUTO_MERGE = ".github/workflows/dependabot-auto-merge.yml"


def _yaml(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def _updates() -> dict[str, dict]:
    return {item["package-ecosystem"]: item for item in _yaml(".github/dependabot.yml")["updates"]}


def _merge_step() -> dict:
    steps = _yaml(AUTO_MERGE)["jobs"]["auto-merge"]["steps"]
    return next(step for step in steps if "gh pr merge" in step.get("run", ""))


def test_every_ecosystem_waits_two_weeks_and_uses_default_labels():
    updates = _updates()
    assert set(updates) == {"pip", "github-actions", "docker"}
    for name, item in updates.items():
        assert item["cooldown"]["default-days"] >= 14, name
        assert "labels" not in item, name


def test_updates_are_grouped():
    updates = _updates()
    pip_groups = updates["pip"]["groups"]
    # OpenTelemetry packages pin each other, so their group comes first and keeps them together.
    assert list(pip_groups) == ["opentelemetry", "python-minor-patch"]
    assert pip_groups["python-minor-patch"]["update-types"] == ["minor", "patch"]
    # The sandbox runner's Docker SDK stays out of the auto-merged group.
    assert pip_groups["python-minor-patch"]["exclude-patterns"] == ["docker"]
    assert updates["github-actions"]["groups"]["github-actions"]["patterns"] == ["*"]
    assert updates["github-actions"]["schedule"]["interval"] == "monthly"


def test_base_images_of_both_dockerfiles_stay_on_the_same_python_minor():
    docker = _updates()["docker"]
    assert docker["directories"] == ["/", "/docker/sandbox-python"]
    assert docker["groups"]["base-images"]["patterns"] == ["*"]
    python = next(rule for rule in docker["ignore"] if rule["dependency-name"] == "python")
    assert set(python["update-types"]) == {"version-update:semver-major", "version-update:semver-minor"}


def test_auto_merge_runs_only_for_dependabot_with_a_read_only_default():
    workflow = _yaml(AUTO_MERGE)
    triggers = workflow[True]  # PyYAML reads the bare key `on` as True
    assert set(triggers) == {"pull_request"}
    assert workflow["permissions"] == {"contents": "read"}
    job = workflow["jobs"]["auto-merge"]
    assert "github.event.pull_request.user.login == 'dependabot[bot]'" in job["if"]
    assert "github.actor == 'dependabot[bot]'" in job["if"]
    assert job["permissions"] == {"contents": "write", "pull-requests": "write"}


def test_auto_merge_never_runs_pull_request_code_and_pins_its_action():
    steps = _yaml(AUTO_MERGE)["jobs"]["auto-merge"]["steps"]
    uses = [step["uses"] for step in steps if "uses" in step]
    assert uses and all(re.fullmatch(r"dependabot/fetch-metadata@[0-9a-f]{40}", item) for item in uses)
    assert not any("checkout" in item for item in uses)


def test_auto_merge_is_limited_to_python_minor_and_patch_updates():
    step = _merge_step()
    condition = step["if"]
    assert "package-ecosystem == 'pip'" in condition
    assert "maintainer-changes == 'false'" in condition
    assert "semver-major" not in condition
    assert "version-update:semver-minor" in condition and "version-update:semver-patch" in condition


def test_auto_merge_waits_for_checks_and_allows_only_application_requirement_files():
    run = _merge_step()["run"]
    assert "gh pr merge \"$PR_URL\" --auto --merge --match-head-commit \"$HEAD_SHA\"" in run
    allowed = re.search(r"allowed='\^\((.+)\)\$'", run).group(1).replace("\\.", ".").split("|")
    assert allowed == ["requirements.txt", "requirements-dev.txt", "requirements-otel.txt", "pyproject.toml"]
    # Anything outside the list (the sandbox runner's requirements, workflows) leaves the pull request for a person.
    assert "exit 0" in run.split("gh pr merge", 1)[0]


def test_agents_md_records_the_only_merge_without_a_user_command():
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    assert "This is the only merge without a user command." in agents
    assert "never loosen a check or add automatic retries" in agents
