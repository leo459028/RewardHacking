---
name: rh-run-version
description: Start or resume the automatic build of a RewardHacking release as the main agent (dispatch implementation and review subagents in parallel, accept and commit each phase locally, continue without waiting for confirmation). Use when the user sends the kick-off message "開工 vX.Y.Z" for an approved plan or "續跑 vX.Y.Z" after an interruption, or asks to run, continue or orchestrate the phases of a version.
---

# Run a version (kick-off and resume)

Authority: `docs/dev_workflow.md` holds the whole procedure, under `AGENTS.md` §1, §3 and §5. This skill is the entry point and adds no rule; section numbers below are that document's.

## Kick-off: `開工 vX.Y.Z …`

1. Preconditions: `docs/plan/vX_Y_Zplan.md` exists with §10 filled and no open decision, and the user's message is the kick-off authorization of §8. A message that leaves out or changes an operation is followed as written. Without the authorization nothing starts: say what is missing.
2. Read the session-start files (`AGENTS.md`, Session Start). Create or switch to the local branch `vX.Y.Z`. Copy the authorization into `docs/plan/vX_Y_Z_run/STATE.md` as given and write yourself in as owner.
3. Step 0, the capability check (§3). If packages cannot run in parallel, degrade to serial development (§10) and record it; every gate stays.
4. Follow the plan's schedule. Per work package: brief, dispatch, mechanical check, apply the diff, re-run the tests yourself, independent review, at most two fix rounds, accept (§4). Update `STATE.md` after each step.
5. Per phase: acceptance (§5) and the local phase commit with `rh-phase-commit`; then start the next phase at once with a one-line progress note. Nothing is pushed.
6. After the last phase: `rh-release-gate` (Stage 2, test report, release commit, then the one push and the pull request, CI fixes).
7. When the required checks pass, stop and give the final delivery report (§11). Merge and release only on the user's command.

## Resume: `續跑 vX.Y.Z`

Follow the recovery procedure of §9: read `AGENTS.md`, `docs/handoff.md`, the plan's §9 and §10 and `STATE.md`; compare with `git status`, `git log --oneline -5`, `git branch --show-current` and `git worktree list` (git wins, correct the state file); save unexplained uncommitted changes as a patch instead of discarding them; redo nothing that is `accepted`; then continue at step 4 or 5 above. The authorization recorded in `STATE.md` still applies; a new one is not needed.

## Always

- Stop for the user only in the five cases of §6. Park that item, record it in `STATE.md`, and keep everything that does not depend on it moving.
- Never loosen, skip or delete a check, and never change a test to fit the implementation.
- Subagents never commit, push or start other agents; their "tests pass" is not evidence until you ran the tests.
- Never stage `docs/plan/`, the run folder or `docs/handoff.md`. Never merge, release, force-push, rebase or change GitHub or permission settings (§7).
