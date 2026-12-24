"""Development workflow rules decided on 2026-12-23 (docs/dev_workflow.md).

One kick-off authorization, parallel AI development, automatic acceptance and progression, the least human involvement,
one final human acceptance. The rule files (AGENTS.md, the workflow document, the release sizing rules, the project
skills, the plan template and the state template) are version-controlled and must agree with each other: these tests
compare them, and check that the rules withdrawn that day are gone and that no check or review went with them.
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = "docs/dev_workflow.md"
SKILLS = ".claude/skills"
PLAN_SKILL = f"{SKILLS}/rh-plan-new-version/SKILL.md"
RUN_SKILL = f"{SKILLS}/rh-run-version/SKILL.md"
PHASE_SKILL = f"{SKILLS}/rh-phase-commit/SKILL.md"
GATE_SKILL = f"{SKILLS}/rh-release-gate/SKILL.md"
TEMPLATE = f"{SKILLS}/rh-plan-new-version/template.md"
STATE_TEMPLATE = f"{SKILLS}/rh-plan-new-version/state_template.md"
RULE_FILES = ("AGENTS.md", WORKFLOW, "docs/testing_guide.md", PLAN_SKILL, RUN_SKILL, PHASE_SKILL, GATE_SKILL, TEMPLATE,
              STATE_TEMPLATE)
KICKOFF = "開工 vX.Y.Z"
RESUME = "續跑 vX.Y.Z"
STATUSES = ["pending", "briefed", "dispatched", "returned", "applied", "verified", "reviewed", "accepted", "fix-1", "fix-2",
            "parked"]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _workflow_section(number: int) -> str:
    """The text of section ``number`` of the workflow document."""
    text = _read(WORKFLOW)
    match = re.search(rf"^## {number}\. .*$", text, re.M)
    assert match, f"section {number} is missing"
    return text[match.end():].split("\n## ", 1)[0]


def _template_section(heading: str) -> str:
    return _read(TEMPLATE).split(heading, 1)[1].split("\n### ", 1)[0]


# ---------------------------------------------------------------------------
# The workflow document is complete and every rule file points to it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "heading",
    ["## 1. Roles", "## 2. Work Packages and Parallel Scheduling", "## 3. Isolation, Write Scopes and Interface Contracts",
     "## 4. Work Package Gate", "## 5. Phase Acceptance and Automatic Progression", "## 6. When a Person Is Needed",
     "## 7. Git and Publication Strategy", "## 8. Kick-off Authorization", "## 9. Progress State and Resuming",
     "## 10. Degrading to Serial Development", "## 11. Final Delivery and Release Notes", "## 12. Limits"],
)
def test_workflow_document_has_every_part(heading):
    assert heading in _read(WORKFLOW)


def test_the_principle_is_standing_and_agents_md_adopts_it():
    workflow = _read(WORKFLOW)
    assert ("**one kick-off authorization, parallel AI development, automatic acceptance and progression, the least human "
            "involvement, one final human acceptance.**") in workflow
    assert "the question is not asked again per release" in workflow
    assert "it removes no check" in workflow
    assert "if the two differ, `AGENTS.md` wins" in workflow
    agents = _read("AGENTS.md")
    line = next(line for line in agents.splitlines() if line.startswith("**Execution model"))
    assert "(every release, not asked again)" in line and "`docs/dev_workflow.md`" in line
    for part in ("one kick-off authorization", "parallel AI development under one main agent",
                 "automatic acceptance and progression", "one final human acceptance", "progress is reported, not approved"):
        assert part in line, part


@pytest.mark.parametrize("name", [name for name in RULE_FILES if name != WORKFLOW])
def test_every_rule_file_points_to_the_workflow_document(name):
    assert "dev_workflow.md" in _read(name)


@pytest.mark.parametrize("name", RULE_FILES)
def test_section_references_to_the_workflow_document_exist(name):
    text = _read(name)
    numbers: set[int] = set()
    for group in re.findall(r"`docs/dev_workflow\.md` ((?:§\d+(?:–|, | and )?)+)", text):
        found = [int(n) for n in re.findall(r"\d+", group)]
        numbers.update(range(min(found), max(found) + 1) if "–" in group else found)
    if name == RUN_SKILL:  # "section numbers below are that document's"
        body = text.split("# Run a version", 1)[1]
        numbers.update(int(n) for n in re.findall(r"(?<!` )§(\d+)", body.replace("`AGENTS.md` §1, §3 and §5", "")))
    workflow = _read(WORKFLOW)
    for number in sorted(numbers):
        assert re.search(rf"^## {number}\. ", workflow, re.M), f"{name}: §{number}"


def test_workflow_names_the_skills_and_they_exist():
    workflow = _read(WORKFLOW)
    for skill in ("rh-plan-new-version", "rh-run-version", "rh-phase-commit", "rh-release-gate"):
        assert f"`{skill}`" in workflow and f"`{skill}`" in _read("AGENTS.md")
        assert (ROOT / SKILLS / skill / "SKILL.md").is_file(), skill
    assert (ROOT / STATE_TEMPLATE).is_file() and "state_template.md" in workflow and "state_template.md" in _read(PLAN_SKILL)


def test_public_document_indexes_list_the_workflow_document():
    assert "(docs/dev_workflow.md)" in _read("README.md")
    assert "(dev_workflow.md)" in _read("docs/OVERVIEW.md")
    assert "> **Workflow Version**: `v" in _read(WORKFLOW)  # scripts/doc_header_check.py reads this header at release time


# ---------------------------------------------------------------------------
# Withdrawn rules are gone everywhere
# ---------------------------------------------------------------------------

WITHDRAWN = ("one phase is one session", "one session and one topic", "一個階段＝一個 session", "about 4–8 phases",
             "約 4–8 個階段", "open a draft pull request after P2", "push every phase", "P2 結束開 draft PR", "每階段 push",
             "Pushing still needs the user's authorization")


@pytest.mark.parametrize("name", RULE_FILES)
def test_withdrawn_rules_appear_nowhere(name):
    text = _read(name)
    for phrase in WITHDRAWN:
        assert phrase not in text, phrase


def test_the_withdrawal_is_recorded_with_its_date():
    replaced = "a draft pull request after P2 and a push for every phase"
    assert replaced in _workflow_section(7) and "2026-12-05" in _workflow_section(7)
    sizing = _read("docs/testing_guide.md").split("## Release Sizing", 1)[1].split("\n## ", 1)[0]
    assert replaced in sizing and "was withdrawn on 2026-12-23" in sizing


# ---------------------------------------------------------------------------
# Parallel development under one main agent
# ---------------------------------------------------------------------------


def test_roles_and_parallel_rules():
    roles = _workflow_section(1)
    for rule in ("**Main agent** (exactly one per release)", "It never commits, pushes, merges or starts other agents",
                 "never writes outside its write scope", "read-only and independent",
                 "the number of subagents is not fixed and the user never groups work or opens sessions by hand",
                 "**Claims are not evidence**"):
        assert rule in roles, rule
    packages = _workflow_section(2)
    for rule in ("Write scope", "Prerequisite", "Integration phase", "**Dependencies decide the order; everything else runs in parallel.**",
                 "**Sub-commit points**", "**Lookahead**", "**Hot files**", "**Phases follow the work**"):
        assert rule in packages, rule
    isolation = _workflow_section(3)
    for rule in ("**Isolated workspaces**", "the changed files are a subset of the write scope", "no new commit exists",
                 "A delivery that fails this check is returned whole", "**Interface contracts first**", "**Singletons**",
                 "**Step 0, capability check**"):
        assert rule in isolation, rule


def test_serial_fallback_keeps_every_gate():
    serial = _workflow_section(10)
    assert "falls back by itself" in serial and "one implementation package at a time" in serial
    assert "the gates of §4 and §5 unchanged, including the independent review" in serial
    assert "it is never a reason to drop a check" in serial
    assert "串行降級" in _template_section("### 10.4 並行時程") and "所有關卡不變" in _template_section("### 10.4 並行時程")
    assert "degrade to serial development (§10)" in _read(RUN_SKILL) and "every gate stays" in _read(RUN_SKILL)


def test_isolated_workspaces_are_ignored_by_git():
    ignored = _read(".gitignore").splitlines()
    assert ".claude/worktrees/" in ignored and "docs/plan/" in ignored  # the run folder lives under docs/plan/
    assert "`.claude/worktrees/`" in _workflow_section(3)


# ---------------------------------------------------------------------------
# Automatic acceptance, and what still needs a person
# ---------------------------------------------------------------------------


def test_phase_acceptance_and_automatic_progression():
    acceptance = _workflow_section(5)
    for rule in ("Every package of the phase is accepted; none is parked", "maps to a test ID", "the **full suite** passes",
                 "RH_REQUIRE_POSTGRES_TESTS=1", "**The next phase starts at once.**", "it is never an approval point"):
        assert rule in acceptance, rule
    agents = _read("AGENTS.md")
    assert "One main session may run several phases" in agents and "Finish an incomplete phase before the next." in agents
    assert "**One main session may run phase after phase.**" in _workflow_section(9)
    phase_skill = _read(PHASE_SKILL)
    assert "Start the next phase at once" in phase_skill and "a passed phase is not an approval point" in phase_skill
    assert "不等確認" in _read(TEMPLATE).split("## 10. AI 自動執行計畫", 1)[1].split("### 10.1", 1)[0]


def test_only_five_cases_stop_for_the_user():
    section = _workflow_section(6)
    cases = re.findall(r"^(\d)\. \*\*(.+?)\*\*", section, re.M)
    assert [title for _, title in cases] == ["A settled matter would change", "Beyond the authorization", "Two failed fix rounds",
                                           "Only the user can do it", "Final acceptance"]
    assert "**every piece of work that does not depend on it continues**" in section
    assert "A phase with a parked package cannot be accepted" in section
    template = _template_section("### 10.8 需要使用者介入的事項")
    assert "`docs/dev_workflow.md` §6 的五類" in template and "不受影響的工作照常進行" in template
    for case in ("放寬檢查", "超出授權", "兩輪修正未解", "只有使用者能做", "最終驗收與合併發布"):
        assert case in template, case
    asking = next(line for line in _read("AGENTS.md").splitlines() if line.startswith("**Record decisions**"))
    for rule in ("loosening or skipping a check", "changing a settled decision or a §2.3 invariant", "changing GitHub settings",
                 "widening scope materially", "after two failed fix rounds"):
        assert rule in asking, rule
    assert "Stop for the user only in the five cases of §6" in _read(RUN_SKILL)


def test_no_check_or_review_was_dropped():
    gate = _workflow_section(4)
    for rule in ("a failing test first", "**Mechanical check**", "**Main agent re-runs**", "**Independent review**",
                 "**At most two fix rounds per package**"):
        assert rule in gate, rule
    acceptance = _workflow_section(5)
    assert "gets `/code-review high` before the pull request is opened" in acceptance
    assert "a release with more than five phases gets one mid-way as well" in acceptance
    assert "A check is never loosened, skipped or removed, and a test is never changed to fit the implementation" in acceptance
    git = _workflow_section(7)
    assert "the full suite in a fresh virtual environment" in git and "a security and personal-data check" in git
    agents = _read("AGENTS.md")
    table = agents.split("**Review depth by risk**", 1)[1].split("## 6. Project Notices", 1)[0]
    assert "| Low |" in table and "| Normal |" in table and "| High |" in table
    assert "Also one independent `/code-review high` before the PR" in table
    assert "the agent reviews them and advises the user" in table
    assert "Never commit while a required check fails or was skipped." in agents
    assert "never commit with a failing or skipped check" in _read(PHASE_SKILL)
    gate_skill = _read(GATE_SKILL)
    assert "never record or commit a failing gate" in gate_skill and "fresh venv" in gate_skill
    assert "Never loosen a check" in gate_skill and "Never loosen, skip or delete a check" in _read(RUN_SKILL)
    # The review comes before the gate, so the gate runs on the final code; the push comes after the release commit.
    assert gate_skill.index("run `/code-review high`") < gate_skill.index("Run the gate in the background")
    assert gate_skill.index("Then the release commit") < gate_skill.index("Push and PR, once")


# ---------------------------------------------------------------------------
# Git strategy and the kick-off authorization
# ---------------------------------------------------------------------------


def test_git_strategy_is_the_same_in_every_rule_file():
    git = _workflow_section(7)
    assert "**No push while phases are in progress, and no draft pull request mid-way.**" in git
    rows = {cells[0]: cells for cells in (
        [cell.strip() for cell in line.strip("|").split("|")] for line in git.splitlines() if line.startswith("| "))}
    push = rows["Push the release branch and open the pull request"]
    assert push[1] == "Once, after every phase, the required reviews and the local release gate passed"
    assert push[2] == "Kick-off authorization"
    assert rows["Merge, GitHub Release, tags, image publication"][2] == "**An explicit user command, every time**"
    for local in ("Sub-commit `wip(vX.Y.Z): P<n>.<k> <summary>` (local)", "Phase commit `wip(vX.Y.Z): P<n> <summary>` (local)",
                  "Release commit `feat(vX.Y.Z): <title>` (local)"):
        assert rows[local][2] == "Kick-off authorization", local

    agents = _read("AGENTS.md")
    assert "**No Unauthorized Git Mutations**" in agents
    push_rule = next(line for line in agents.splitlines() if line.strip().startswith("- **Push and PR**"))
    assert "never per phase; once, after every phase, the required reviews and the local Stage 2 pass" in push_rule
    assert "under the kick-off authorization (`docs/dev_workflow.md` §7–§8)" in push_rule
    assert "Merging, releasing, rebasing, squashing and `git reset` always need an explicit user command." in push_rule
    assert "merge only if required CI passes and GitHub reports it mergeable" in agents  # merging is still on command

    template = _read(TEMPLATE)
    assert "**開發期間不 push、不開 draft PR**" in template
    strategy = _template_section("### 10.6 Git 策略")
    assert "本機 commit" in strategy and "一次 push、建立 PR" in strategy and "合併與發布：等使用者明確下令" in strategy
    assert "失敗由主代理修正、重新驗證後再 push" in strategy

    assert "Do not push: the branch is pushed once" in _read(PHASE_SKILL)
    gate_skill = _read(GATE_SKILL)
    assert "only with this release's kick-off authorization or an explicit user command (otherwise stop here and report)" in gate_skill
    assert "never forced" in gate_skill and "Never merge or release on your own." in gate_skill
    assert "Nothing is pushed." in _read(RUN_SKILL) and "Merge and release only on the user's command." in _read(RUN_SKILL)


def test_ci_failures_are_fixed_by_the_agents_without_loosening_checks():
    git = _workflow_section(7)
    assert "**CI failures are the agents' to fix**" in git and "The same failure after two fix rounds goes to the user." in git
    never = next(line for line in git.splitlines() if line.startswith("- **Never, with or without authorization**"))
    for forbidden in ("force pushes and `+` refspecs", "rebasing, squashing or resetting history", "deleting branches or remote refs",
                      "`--no-verify`", "changing branch protection, required checks, other GitHub settings",
                      "`.claude/settings.json` permissions", "editing a workflow to make a check pass"):
        assert forbidden in never, forbidden


def test_kickoff_message_is_identical_and_lists_the_git_operations():
    def message(text: str) -> str:
        lines = [line.strip() for line in text.splitlines() if line.strip().startswith(KICKOFF + "：")]
        assert len(lines) == 1, lines
        return lines[0]

    kickoff = message(_workflow_section(8))
    assert kickoff == message(_template_section("### 10.1 開工授權"))
    for part in ("批准 docs/plan/vX_Y_Zplan.md", "本機 commit", "全部階段、必要審查與本機發布關卡通過後 push、建立 PR、修正 CI", "不含合併與發布"):
        assert part in kickoff, part

    section = _workflow_section(8)
    assert "It authorizes, for this release only:" in section
    assert "It never authorizes: merging, creating a release or tag" in section
    assert "An authorization given for one release does not carry over to the next." in section

    table = _template_section("### 10.1 開工授權")
    allowed = next(line for line in table.splitlines() if line.startswith("| 授權的 Git 操作 |"))
    for operation in ("本機分支 `vX.Y.Z`", "子提交點", "階段 commit", "發布 commit", "修正 commit", "`git push origin vX.Y.Z`", "建立 PR"):
        assert operation in allowed, operation
    refused = next(line for line in table.splitlines() if line.startswith("| 不在授權內 |"))
    for operation in ("合併 PR", "Release 或 tag", "force push", "rebase／squash／reset", "刪除分支或遠端 ref", "`--no-verify`",
                      "GitHub 設定", "`.claude/settings.json` 權限", "計畫範圍以外的工作"):
        assert operation in refused, operation
    assert "| 提前 push | 無" in table  # the default: no push before the end

    state = _read(STATE_TEMPLATE)
    assert "## 開工授權（使用者原文" in state and "不得自行擴大" in state
    run_skill = _read(RUN_SKILL)
    assert "Without the authorization nothing starts" in run_skill and "Copy the authorization into" in run_skill


def test_the_push_permission_prompt_is_described_as_it_is_configured():
    permissions = json.loads(_read(".claude/settings.json"))["permissions"]
    for tool in ("Bash", "PowerShell"):
        assert {f"{tool}(git push *)", f"{tool}(gh pr merge *)"} <= set(permissions["ask"])
        assert f"{tool}(git push --force*)" in permissions["deny"]
    prompt = next(line for line in _workflow_section(7).splitlines() if line.startswith("- **The permission prompt stays**"))
    assert "asks before every `git push` and `gh pr merge`" in prompt and "the agents never change the setting" in prompt
    assert "`git push` 在專案設定是 `ask`：開工授權不取代那個核准提示" in _template_section("### 10.1 開工授權")


def _phase_check():
    spec = importlib.util.spec_from_file_location("phase_check_v166", ROOT / "scripts" / "phase_check.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_commit_messages_named_by_the_rules_match_the_commit_script():
    """The workflow's commit forms must be ones ``phase_check.py --commit`` takes; ``fix`` commits are plain commits."""
    phase_check = _phase_check()
    forms = set(re.findall(r"`((?:wip|feat|fix)\(vX\.Y\.Z\): [^`]+)`", _workflow_section(7)))
    assert {form.split("(")[0] for form in forms} == {"wip", "feat", "fix"}
    for form in forms:
        message = (form.replace("vX.Y.Z", "v1.6.6").replace("<n>", "2").replace("<k>", "1")
                   .replace("<summary>", "summary").replace("<title>", "title"))
        accepted = phase_check.validate_message(message) is None
        assert accepted == (not form.startswith("fix")), form
    assert "`phase_check.py --commit` accepts `wip` and `feat` messages only" in _workflow_section(7)
    assert phase_check.validate_message("wip(v1.6.6): P1b.1 router move") is None  # sub-commit point of a split phase
    for name in (TEMPLATE, PHASE_SKILL):
        assert "wip(vX.Y.Z): P<n>" in _read(name), name


# ---------------------------------------------------------------------------
# Progress state, resuming and the final delivery
# ---------------------------------------------------------------------------


def test_resume_command_and_state_file_agree():
    for name in ("AGENTS.md", WORKFLOW, TEMPLATE, STATE_TEMPLATE, RUN_SKILL):
        assert RESUME in _read(name), name
    for name in (WORKFLOW, TEMPLATE, PLAN_SKILL, RUN_SKILL):
        text = _read(name)
        assert "docs/plan/vX_Y_Z_run/" in text and "STATE.md" in text, name
    state_section = _workflow_section(9)
    documented = re.findall(r"`([a-z]+(?:-\d)?)`", state_section.split("each package's status (", 1)[1].split(")", 1)[0])
    assert documented == STATUSES
    template_line = next(line for line in _read(STATE_TEMPLATE).splitlines() if line.startswith("狀態："))
    assert re.findall(r"`([a-z]+(?:-\d)?)`", template_line) == STATUSES
    for folder in ("`briefs/`", "`reports/`", "`patches/`", "`logs/`"):
        assert folder in state_section and folder in _template_section("### 10.7 進度檔與中斷恢復"), folder


def test_recovery_never_relies_on_memory_or_discards_work():
    section = _workflow_section(9)
    for rule in ("Progress lives in files, never in a conversation.", "git and GitHub win and the state file is corrected",
                 "uncommitted work is never discarded", "never applied twice", "nothing already accepted is redone",
                 "Stage 1 is run again unless the tree is clean and its pass at `HEAD` is logged",
                 "**One main agent at a time**", "Creating it needs the user's consent"):
        assert rule in section, rule
    state = _read(STATE_TEMPLATE)
    for heading in ("## 現況", "## 能力實測（開工第 0 步）", "## 工作包", "## 檔案鎖", "## 階段驗收紀錄", "## 發布與交付", "## 待使用者處理"):
        assert heading in state, heading
    assert "主代理（owner）" in state and "心跳" in state
    run_skill = _read(RUN_SKILL)
    assert "redo nothing that is `accepted`" in run_skill and "instead of discarding them" in run_skill
    resume = _template_section("### 10.7 進度檔與中斷恢復")
    assert "不靠對話記憶" in resume and "已通過的工作包不重做" in resume and "不丟棄" in resume


def _recovery_procedure() -> str:
    return _workflow_section(9).split("- **Recovery procedure**", 1)[1].split("- **Optional scheduled resume**", 1)[0]


def _recovery_table() -> dict[str, str]:
    lines = [line.strip() for line in _recovery_procedure().splitlines() if line.strip().startswith("| ")]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    assert rows[0] == ["Found", "Continue with"] and all(len(row) == 2 for row in rows), rows
    return {found: action for found, action in rows[2:]}


# The points where a run can be interrupted, in order: what is found -> what the answer must say.
RECOVERY_POINTS = [
    ("A `dispatched` package", "treat it as `returned`"),
    ("A package that is `returned`, `applied`, `verified`, `reviewed` or in a fix round", "Its next step in §4"),
    ("Packages `accepted` but not committed", "They are not implemented or reviewed again"),
    ("A sub-commit `P<n>.<k>` is the last commit", "of the **same** phase in the plan's schedule, not the next phase"),
    ("All packages of a phase accepted and committed, no phase commit", "then the phase commit"),
    ("A phase commit exists, records not updated", "then the next phase's first slot"),
    ("Every phase committed, no release commit", "A gate result counts only for the commit and tree it ran on"),
    ("Release commit exists, remote branch missing or behind `HEAD`", "is reported, never overwritten"),
    ("Pushed, no pull request", "never opened twice"),
    ("Pull request open, checks running", "nothing is pushed or re-run"),
    ("A required check failed", "a fix that is committed but not pushed is verified and pushed, not made again"),
    ("Required checks passed on the head commit", "The final delivery report (§11), once"),
]


def test_recovery_table_covers_every_interruption_point_in_order():
    table = _recovery_table()
    assert list(table) == [found for found, _ in RECOVERY_POINTS]
    for found, answer in RECOVERY_POINTS:
        assert answer in table[found], found
    named = set(re.findall(r"`([a-z]+)`", " ".join(list(table)[:3])))
    in_progress = {status for status in STATUSES if not status.startswith("fix-")} - {"pending", "briefed", "parked"}
    assert named == in_progress, "a package status has no recovery row"
    assert "The fix rounds already in `STATE.md` count" in table["A required check failed"]


def test_recovery_checks_ownership_authorization_and_the_real_state_first():
    procedure = _recovery_procedure()
    order = ["1. **Read**", "2. **Take over ownership**", "3. **Check the authorization**", "4. **Read the real state**",
             "5. **Account for uncommitted and staged changes**", "6. **Continue at the first unfinished action**"]
    positions = [procedure.index(step) for step in order]
    assert positions == sorted(positions)
    assert "an operation whose result already exists is recorded, never repeated" in procedure
    for rule in ("it names this version and this plan", "has not withdrawn or changed it", "that action waits for the user"):
        assert rule in procedure, rule
    for command in ("`git status`", "`git diff --cached --name-only`", "`git log --oneline main..HEAD`", "`git worktree list`",
                    "`git ls-remote origin refs/heads/vX.Y.Z`", "`gh pr list --head vX.Y.Z --state all`", "required checks"):
        assert command in procedure, command
    assert 'is unknown, not "not done": no push and no pull request until it is known' in procedure
    run_skill = _read(RUN_SKILL).split(f"## Resume: `{RESUME}`", 1)[1].split("\n## ", 1)[0]
    for rule in ("Take over ownership first", "this version, this plan, not withdrawn", "Unknown is not", "first unfinished action",
                 "accepted but uncommitted packages, sub-commits, phase commits, the release commit, push, pull request, waiting for CI, CI fixes",
                 "Never repeat a commit, push or pull request that already exists"):
        assert rule in run_skill, rule


def test_two_main_agents_never_write_at_the_same_time():
    owner = next(line for line in _workflow_section(9).splitlines() if line.startswith("- **One main agent at a time**"))
    for rule in ("the takeover number", "A stale heartbeat does not prove that the other session has ended",
                 "asks the user when it may still be running", "reads the file back",
                 "before it applies a diff, commits, pushes or opens a pull request", "it stops without writing"):
        assert rule in owner, rule
    schedule = next(line for line in _workflow_section(9).splitlines() if line.startswith("- **Optional scheduled resume**"))
    assert "first a tested lock" in schedule
    state = _read(STATE_TEMPLATE)
    assert "- 接手序號：0" in state and "過期不代表原 session 已停止" in state


def test_state_template_records_every_publication_step():
    state = _read(STATE_TEMPLATE)
    assert "- 授權狀態：" in state and "- 下一個動作：" in state
    publication = state.split("## 發布與交付", 1)[1].split("\n## ", 1)[0]
    rows = [line.strip("|").split("|")[0].strip() for line in publication.splitlines() if line.startswith("| ")][2:]
    expected = ["`/code-review high`（中途）", "`/code-review high`（PR 前）", "Stage 2", "發布 commit", "全新 venv 全量", "push", "PR（",
                "CI 必要檢查", "CI 修正（回合數", "最終交付報告"]
    assert len(rows) == len(expected)
    for row, start in zip(rows, expected, strict=True):
        assert row.startswith(start), (row, start)
    assert "HEAD 變了，結果就要重新確認" in publication
    assert "written down as started before it runs and as done after it" in _workflow_section(9) and "先記「開始」" in state


def test_only_the_current_batch_is_committed():
    """``git apply --3way`` stages what it applies and ``phase_check.py`` refuses only forbidden files."""
    acceptance = _workflow_section(5)
    for rule in ("`git diff --cached --name-only` equals the batch's file list", "`git diff --cached --check` passes",
                 "An entry nobody can attribute is kept and that batch stops", "Sub-commits follow the same rule"):
        assert rule in acceptance, rule
    skill = _read(PHASE_SKILL)
    assert "must hold nothing outside the `--paths` list" in skill and "stop that batch" in skill


def test_step_0_rehearses_one_delivery():
    step = next(line for line in _workflow_section(3).splitlines() if line.startswith("- **Step 0, capability check**"))
    for rule in ("rehearses one delivery with test files only", "one new and one changed file", "hash-checked",
                 "the main tree and index are clean again", "A failure means a single writer (§10)"):
        assert rule in step, rule
    assert "交付演練" in _read(STATE_TEMPLATE)


def test_final_delivery_is_one_report_then_the_users_command():
    delivery = _workflow_section(11)
    assert "the main agent stops and reports **once**" in delivery
    for part in ("the pull request link", "review findings and how each was handled", "deviations from the plan",
                 "the final acceptance and the commands to merge and release"):
        assert part in delivery, part
    # The release notes outline moved here from AGENTS.md, which points to it.
    for part in ("Highlights", "Upgrade notes (migration head, new or changed settings, breaking changes)", "Verification",
                 "Known limits"):
        assert part in delivery, part
    assert "The English notes follow `docs/dev_workflow.md` §11." in _read("AGENTS.md")
    assert "停下來一次回報" in _template_section("### 10.9 最終交付")
    assert "stop and give the final delivery report" in _read(GATE_SKILL)


# ---------------------------------------------------------------------------
# The plan template carries the execution plan
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "heading",
    ["## 10. AI 自動執行計畫（主代理＋動態子代理）", "### 10.1 開工授權", "### 10.2 並行工作包、寫入範圍與相依關係", "### 10.3 共用介面契約",
     "### 10.4 並行時程", "### 10.5 自動驗收", "### 10.6 Git 策略", "### 10.7 進度檔與中斷恢復", "### 10.8 需要使用者介入的事項",
     "### 10.9 最終交付"],
)
def test_plan_template_has_the_execution_plan(heading):
    assert heading in _read(TEMPLATE)


def test_plan_template_work_package_table_and_plan_skill_steps():
    packages = _template_section("### 10.2 並行工作包、寫入範圍與相依關係")
    assert "| 工作包 | 內容 | 寫入範圍（檔案） | 前置（已提交的點，或「介面」） | 整合階段 | 模型 |" in packages
    assert "一個檔案同一時間只屬於一個進行中的工作包" in packages and "| 檔案 | 依序的寫入者 |" in packages
    acceptance = _template_section("### 10.5 自動驗收")
    for part in ("**工作包關卡**（`docs/dev_workflow.md` §4）", "**階段關卡**（`docs/dev_workflow.md` §5）", "最多兩輪修正",
                 "Stage 1＋全量", "`/code-review high`"):
        assert part in acceptance, part
    plan_skill = _read(PLAN_SKILL)
    for step in ("Fill §10, the execution plan", "Two packages never write the same file in the same slot.",
                 "Copy `state_template.md` to `docs/plan/vX_Y_Z_run/STATE.md`",
                 "Plan approval and the kick-off message are the only approvals before the final acceptance"):
        assert step in plan_skill, step
    assert "`docs/dev_workflow.md` §2, §8" in next(
        line for line in _read("AGENTS.md").splitlines() if line.startswith("7. **Implementation Progress Log**"))


def test_run_skill_is_the_entry_point_for_both_commands():
    text = _read(RUN_SKILL)
    description = next(line for line in text.splitlines() if line.startswith("description:"))
    assert KICKOFF in description and RESUME in description
    assert f"## Kick-off: `{KICKOFF} …`" in text and f"## Resume: `{RESUME}`" in text
    assert "This skill is the entry point and adds no rule" in text
