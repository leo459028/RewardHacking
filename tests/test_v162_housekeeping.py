"""v1.6.2 P1: documentation that must stay in step with the code and the release process (D11, D12, D13, D46, D47)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.services.risk_scoring import RISK_WEIGHTS

ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _section(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def test_risk_weights_match_the_security_document():
    section = _section(_read("docs/security.md"), "### 2. Multi-Factor Risk Scoring Engine", "### 3. Human Approval Gates")
    documented = {key: float(value) for key, value in re.findall(r"^\| `(\w+)` \| ([\d.]+) \|", section, re.M)}
    assert documented == RISK_WEIGHTS


def test_env_example_describes_the_current_judge_editing_gate():
    text = _read(".env.example")
    assert "only with DASHBOARD_AUTH_ENABLED=true and non-default credentials" not in text
    assert "DASHBOARD_AUTH_MODE=session and the judge.profile.write permission" in text
    assert "RH_AUTO_MIGRATE=true" in text


def test_agents_md_has_the_release_and_phase_rules():
    agents = _read("AGENTS.md")
    assert "gh release create vX.Y.Z --target <merge commit>" in agents
    assert "git merge-base --is-ancestor" in agents and "release-image.yml" in agents
    assert "one phase is one topic" in agents and "1,000–1,800 lines" in agents
    # 2026-12-05: the limit of five phases was replaced by sizing a release by its work (docs/testing_guide.md).
    # 2026-12-23: a phase is no longer one session, the phase count has no fixed range, and every phase is still
    # accepted and committed on its own (docs/dev_workflow.md; tests/test_v166_dev_workflow.py checks the rest).
    assert "one reviewable theme with one highest-risk change at most; the number of phases follows the work" in agents
    assert "each is accepted, logged in the plan and committed on its own, with Stage 1 and the full suite passing" in agents
    for withdrawn in ("more than 5 means splitting the release", "one phase is one session", "about 4–8 phases"):
        assert withdrawn not in agents, withdrawn
    sizing = _read("docs/testing_guide.md").split("## Release Sizing", 1)[1].split("\n## ", 1)[0]
    for rule in ("about 1,000–1,800 lines", "The number of phases follows the work", "One highest-risk change per release",
                 "More than 8 phases", "Stage 1 and the full suite pass before the phase commit",
                 "run `/code-review high` mid-way on the local branch", "as well as before the pull request is opened",
                 "phases are committed locally and not pushed", "under the kick-off authorization given for the release"):
        assert rule in sizing, rule
    for withdrawn in ("one session and one topic", "about 4–8 phases", "open a draft pull request after P2", "push every phase"):
        assert withdrawn not in sizing, withdrawn


def test_skills_point_to_the_release_and_phase_rules():
    gate = _read(".claude/skills/rh-release-gate/SKILL.md")
    assert "GitHub Release" in gate and "final delivery report" in gate
    plan_skill = _read(".claude/skills/rh-plan-new-version/SKILL.md")
    assert "phase sizing rule in `AGENTS.md` §3" in plan_skill and "The number of phases follows the work" in plan_skill
    template = _read(".claude/skills/rh-plan-new-version/template.md")
    assert "AGENTS.md` §3" in template and "階段數依工作量決定，不固定" in template
    phase_skill = _read(".claude/skills/rh-phase-commit/SKILL.md")
    assert "A phase is accepted only when the full suite passes as well" in phase_skill and "Do not push" in phase_skill


def test_roadmap_keeps_capability_gates_with_sandboxed_agent_tools():
    roadmap = _read("docs/roadmap.md")
    current = _section(roadmap, "### `v1.6.2` (Completed)", "### `v1.6.3` (")  # v1.6.3: Current, then Completed
    # 2026-11-19 moved the gates to v1.6.4; on 2026-11-24 they were split from the detection theme into v1.6.6;
    # on 2026-12-05 tenant-scoped administration and agent reporting went ahead of them (v1.6.8); since 2026-12-25 the
    # theme waits without a number, because v1.6.7 became the integrity release.
    following = roadmap.split("### Waiting: Runtime Safety: Capability Gates & Sandboxed Agent Tools", 1)[1].split("\n### ", 1)[0]
    assert "Capability-Derived Gates" not in current and "`stdio` MCP" not in current
    assert "Capability-Derived Gates" in following and "`stdio` MCP" in following


def test_security_known_boundary_names_the_new_release_for_capability_gates():
    security = _read("docs/security.md")
    assert "instead of requester-declared constraints for the Runtime Safety theme" in security


def test_starlette_httpx_deprecation_is_an_error():
    pyproject = _read("pyproject.toml")
    assert "error:Using `httpx` with `starlette.testclient` is deprecated" in pyproject
    assert "httpx2" in _read("requirements-dev.txt")


def test_no_local_working_file_is_tracked():
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.splitlines()
    forbidden = [
        path for path in tracked
        if path.startswith("docs/plan/") or path in {"docs/handoff.md", "config/judge_profiles.yaml"}
        or path.endswith(".pem") or (re.search(r"(^|/)\.env(\.[^/]+)?$", path) and path != ".env.example")
    ]
    assert forbidden == []
