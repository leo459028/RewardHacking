---
name: rh-plan-new-version
description: Create the local version plan (docs/plan/vX_Y_Zplan.md, Traditional Chinese, git-ignored) for the next RewardHacking release from the bundled template, with every section AGENTS.md requires and the execution plan of docs/dev_workflow.md (work packages, dependencies, kick-off authorization, resuming). Use when the user asks to plan or write the plan for a new version (for example v1.6.1).
---

# New version plan

Authority: `AGENTS.md` §1 (mandatory sections) and §4.2 (language: plans in Traditional Chinese, never staged). How the plan is executed: `docs/dev_workflow.md`.

1. Read `docs/handoff.md`, then the target release in `docs/roadmap.md` and the previous plan's §1.3 (scope boundary) and §8 (known limits) only. Do not read the whole previous plan for its format: the format is `template.md` next to this file.
2. Verify the facts the plan relies on in the code (cite `file:line` in §1.2), so design decisions are grounded. Read-only subagents may check facts in parallel; confirm what they report in the code before writing it down.
3. Copy `template.md` to `docs/plan/vX_Y_Zplan.md` (digits follow the version: `v1_6_1plan.md`) and fill every section. Keep decisions numbered (`D1`...) and actionable; each phase in §9 must end in a consistent, testable state and follow the phase sizing rule in `AGENTS.md` §3. The number of phases follows the work: give the reason in §9.
4. Fill §10, the execution plan (`docs/dev_workflow.md` §2–§3): one row per work package with its write scope, prerequisite and integration phase; the interface contracts that parallel packages share; hot files and the order of their writers; the schedule of parallel slots; the phases that end with `/code-review high`; and §10.1, the kick-off authorization, with the Git operations this release needs. Two packages never write the same file in the same slot.
5. Copy `state_template.md` to `docs/plan/vX_Y_Z_run/STATE.md` (status: not started).
6. Discuss open decisions with the user before implementation; record their answers in §1.1 and the decision table. Plan approval and the kick-off message are the only approvals before the final acceptance, so every question the release needs is asked now.
7. Update `docs/handoff.md` (next step: wait for plan approval and the kick-off message of `docs/dev_workflow.md` §8). Never stage the plan, the run folder or the handoff. Implementation starts with `rh-run-version`, and only after that message.
