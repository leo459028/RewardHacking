---
name: rh-phase-commit
description: Run RewardHacking Stage 1 checks and make a guarded phase commit on a release branch. Use when a release phase (P1, P2a, ...) or a sub-commit point inside one (P1b.1) is finished and its progress log entry is written, or when asked to run Stage 1 / "phase check" / commit a phase.
---

# Phase check and commit

Authority: `AGENTS.md` §3 (Stage 1) and §5 (phase commits); phase acceptance is `docs/dev_workflow.md` §5. This skill only shows how to run them.

1. Make sure the plan's Implementation Progress Log (`docs/plan/vX_Y_Zplan.md` §9) has this phase's files, Stage 1 result and next step. Never stage that file.
2. Run the checks (ruff, `lint-imports`, `git diff --check`, the secret scan `scripts/security_check.py` (since `v1.6.5`, about 10 seconds, no skip flag), the dependency lists `scripts/lock_requirements.py --check` (since `v1.6.7`, no skip flag), targeted pytest with `-W error::DeprecationWarning`):

   ```bash
   python scripts/phase_check.py tests/test_v16x_<feature>.py
   ```

   A phase is accepted only when the full suite passes as well: `--full` instead of test files (about 12 minutes; run it in the background and keep the log). A sub-commit point inside a phase (`P<n>.<k>`) needs its targeted tests only.
3. Commit only this batch after the checks pass. `git diff --cached --name-only` must hold nothing outside the `--paths` list (an applied three-way merge stages files; the script refuses forbidden files but not other staged ones), and `git diff --cached --check` must pass. Keep an entry you cannot attribute and stop that batch.

   ```bash
   python scripts/phase_check.py tests/test_v16x_<feature>.py \
     --commit "wip(vX.Y.Z): P<n> <phase summary>" \
     --paths <file> <file> ... \
     --trailer "<attribution line from the session's git instructions>"
   ```

   The script refuses `docs/plan/`, `docs/handoff.md` and `.env*` (except `.env.example`), refuses a malformed message, stops when `git add` fails and prints `git diff --cached --stat` before committing. It never pushes, resets or amends.
4. Update `docs/handoff.md` and the run's `STATE.md` (current commit, next phase). Do not stage them.
5. Do not push: the branch is pushed once, after the last phase and the release gate (`rh-release-gate`). Start the next phase at once and report the result in one line; a passed phase is not an approval point.

If a check fails, fix the cause and rerun; never commit with a failing or skipped check. The same failure after two fix rounds goes to the user.
