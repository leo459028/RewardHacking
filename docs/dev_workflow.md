# AI-Orchestrated Development Workflow

> **Workflow Version**: `v1.6.6`
> **Decided**: 2026-12-23, as the standing way to build every release from `v1.6.6` on
> **Authority**: [`AGENTS.md`](../AGENTS.md) is the project's top-level rule file. This document holds the detail it points to; if the two differ, `AGENTS.md` wins and this document is corrected.

Every release is built the same way, and the question is not asked again per release:

**one kick-off authorization, parallel AI development, automatic acceptance and progression, the least human involvement, one final human acceptance.**

The user approves the version plan and gives the kick-off authorization once (§8). A main agent then runs every phase to the end, and stops for the user only in the cases of §6. This workflow removes waiting; it removes no check. Nothing here permits loosening, skipping or deleting a required check to keep the automation moving.

The project skills follow this document: `rh-plan-new-version` (the plan and its execution section), `rh-run-version` (kick-off and resuming), `rh-phase-commit` (phase acceptance) and `rh-release-gate` (release gate, push and pull request).

---

## 1. Roles

- **Main agent** (exactly one per release): plans, dispatches, integrates, verifies and keeps the progress records. Only the main agent writes to the release branch's main working tree, commits, runs Stage 1, the full suite, Docker, the browser E2E and the release gate, edits the plan, the handoff file and the state file, and at the end pushes and opens the pull request.
- **Implementation subagent**: one per work package, in its own isolated workspace. It never commits, pushes, merges or starts other agents, and never writes outside its write scope. It delivers uncommitted changes and a report.
- **Review subagent**: read-only and independent. It receives the brief and the diff, never the implementer's conclusions.
- **How many**: the number of subagents is not fixed and the user never groups work or opens sessions by hand. At any moment it is the number of work packages whose prerequisites are met and whose write scopes do not overlap, up to a ceiling the plan sets from the machine's capacity (the main agent needs room for the full suite).
- **Claims are not evidence**: "done, tests pass" from a subagent counts for nothing until the main agent has applied the change and run the tests itself, and an independent review has passed (§4). Findings from any agent are checked against the code before anyone acts on them.

## 2. Work Packages and Parallel Scheduling

The plan's execution section (section 10 of the plan template) lists every work package before kick-off:

| Field | Meaning |
| :--- | :--- |
| ID and content | One topic that one subagent can finish and test |
| Write scope | The files it may add or change; nothing else |
| Prerequisite | A committed point, or "interface": it develops against a contract fixed in the plan (§3) |
| Integration phase | The phase whose acceptance it belongs to |
| Model | The main agent's model for high-risk or judgment work, a cheaper one for mechanical work |

- **Dependencies decide the order; everything else runs in parallel.** The plan gives a schedule of time slots: the packages in one slot run at the same time.
- **Sub-commit points**: a workspace sees committed content only. When a later package in the same phase needs an earlier one's code, the main agent commits the earlier batch as `wip(vX.Y.Z): P<n>.<k> <summary>` after Stage 1 on its targeted tests, and the later batch starts from that commit.
- **Lookahead**: a package may be developed before its integration phase only when its interface is fixed and none of its files are in use by the current phase. Its diff is stored and applied in its own phase with a three-way merge; a conflict or a failing test goes back to the implementer and counts as a fix round.
- **Hot files**: a file that several packages change has one writer at a time, in the order the plan lists; each writer starts from the previous writer's commit.
- **Phases follow the work**: the plan chooses the number of phases and gives the reason ([`testing_guide.md`](testing_guide.md) § Release Sizing). The main agent may split or regroup packages when a report shows one is too large or a scope too narrow, and records the change in the plan and the state file.

## 3. Isolation, Write Scopes and Interface Contracts

- **Isolated workspaces**: each implementation subagent works in its own git worktree (currently the `Agent` tool's `isolation: "worktree"`, under the git-excluded `.claude/worktrees/`). The brief names the base commit; the subagent checks out that commit first and reports `git rev-parse HEAD`. A workspace holds tracked files only, so the brief must be complete without `docs/plan/` or `.env`.
- **Write scope and locks**: a file belongs to one in-progress package at a time. The main agent records the lock in the state file when it dispatches the package and releases it on acceptance.
- **Mechanical check of every delivery**: the workspace `HEAD` equals the base commit; no new commit exists; the changed files are a subset of the write scope; nothing under `docs/plan/`, `.env*`, `.claude/`, `scripts/git-hooks/` or `.github/` changed unless the write scope names it. A delivery that fails this check is returned whole.
- **Interface contracts first**: signatures, error codes and payload keys shared by parallel packages are fixed in the plan before those packages start. A package that needs a contract changed stops and reports; the main agent updates the contract and the affected briefs, and decides which accepted packages must be verified again.
- **Singletons**: the Docker stack, the browser E2E, `scripts/release_gate.py` and `scripts/phase_check.py --commit` run in the main working tree only, by the main agent, one at a time. Test runs, ruff and `lint-imports` are safe in parallel workspaces.
- **Step 0, capability check**: at kick-off, before any package, a throwaway subagent reports its workspace path, branch and `HEAD`, whether it could check out a named commit, whether `core.hooksPath` and the edit hook apply, whether it can write outside its workspace, and whether one named test file passes. The result goes into the state file. Anything that differs from this document changes the briefs or triggers §10.

## 4. Work Package Gate

Run by the main agent for every package:

1. **Brief**: goal, the plan decisions and acceptance criteria it covers (quoted), base commit, write scope, interfaces it relies on, tests to write and commands to run, prohibitions (no commit, no push, nothing outside the scope, no `.env*` or key files, no Docker stack, no loosened or skipped check), and the report format.
2. **Implementation** (subagent): a failing test first, then the code; the scope's tests and `python scripts/phase_check.py <tests>` without `--commit`. The report lists the files changed, the test for each acceptance criterion, the commands actually run with pass / fail / skip counts, the evidence that the tests failed before the code existed, and what is unfinished or uncertain.
3. **Mechanical check** (§3).
4. **Take the diff and apply it**: the diff (new files included) is stored under the run folder with its SHA-256 and applied to the main working tree with a three-way merge.
5. **Main agent re-runs** the package's tests and the contract tests it could affect, and records the result. For a high-risk package it also confirms that the new tests fail without the product change.
6. **Independent review** (review subagent, may run alongside step 5): does every acceptance criterion have an assertion that can really fail, does anything exceed the specification, and a list of defects by file and line. The main agent confirms each finding in the code before handling it.
7. **Fix rounds**: defects go back to the implementer. **At most two fix rounds per package**; if the problem remains, the package is parked and the user is asked (§6).
8. **Accepted**: recorded in the state file, lock released, workspace removed (the diff is already stored).

## 5. Phase Acceptance and Automatic Progression

A phase is accepted when all of the following hold, and only then committed:

1. Every package of the phase is accepted; none is parked.
2. Every acceptance criterion of the phase maps to a test ID (recorded in the state file). A criterion without a test is not done.
3. The main agent has read the diffs of high-risk files (`AGENTS.md` §5, review table) itself and noted the conclusion in the progress log.
4. `python scripts/phase_check.py <the phase's test files>` passes and the **full suite** passes (in the background, log kept). Phases that touch Postgres-only behaviour also run the Postgres tests with `RH_REQUIRE_POSTGRES_TESTS=1`.
5. The plan's progress log, `docs/handoff.md` and the state file are updated.
6. Phase commit on the release branch: `python scripts/phase_check.py <tests> --commit "wip(vX.Y.Z): P<n> <summary>" --paths <files> --trailer "<attribution>"`.
7. **The next phase starts at once.** The main agent leaves a one-line progress note and does not wait for a reply. Routine progress (a phase accepted, a commit, test numbers) is recorded and reported; it is never an approval point.

**Independent reviews are kept**: every release that is not documentation-only gets `/code-review high` before the pull request is opened, and a release with more than five phases gets one mid-way as well, on the local branch, together with the fresh-environment suite of [`testing_guide.md`](testing_guide.md) § CI / CD Verification Gate. Findings and how each was handled go into the pull request description.

**When a step fails**: diagnose and fix (the main agent, or the implementer). Ordinary technical problems, programming errors and integration conflicts are the agents' to solve. A check is never loosened, skipped or removed, and a test is never changed to fit the implementation. The same failure still unsolved after two fix rounds goes to the user.

## 6. When a Person Is Needed

Only these cases stop for the user:

1. **A settled matter would change**: a major architecture or security decision, a confirmed requirement or plan decision, an `AGENTS.md` §2.3 invariant, or a check that would have to be loosened or skipped.
2. **Beyond the authorization**: work that widens the plan's scope materially (small additions are made and reported), a Git operation the kick-off authorization does not list, GitHub settings, permission settings, deleting data.
3. **Two failed fix rounds** on the same problem.
4. **Only the user can do it**: the environment (starting Docker Desktop), a permission prompt, credentials, an operation on an outside service.
5. **Final acceptance** and the commands to merge and to release.

While something is blocked, the item is parked and written under "waiting for the user" in the state file, and **every piece of work that does not depend on it continues**. A phase with a parked package cannot be accepted. Questions are collected and asked together where that does not hold work back.

## 7. Git and Publication Strategy

| Operation | When | Covered by |
| :--- | :--- | :--- |
| Create or switch to the release branch `vX.Y.Z` | Kick-off | Kick-off authorization |
| Sub-commit `wip(vX.Y.Z): P<n>.<k> <summary>` (local) | A batch inside a phase passed Stage 1 | Kick-off authorization |
| Phase commit `wip(vX.Y.Z): P<n> <summary>` (local) | Phase accepted (§5) | Kick-off authorization |
| Release commit `feat(vX.Y.Z): <title>` (local) | Stage 2 passed and the results are in `docs/test_report.md` | Kick-off authorization |
| Push the release branch and open the pull request | Once, after every phase, the required reviews and the local release gate passed | Kick-off authorization |
| Fix commits and further pushes | Until the required CI checks pass | Kick-off authorization |
| Merge, GitHub Release, tags, image publication | After the final acceptance | **An explicit user command, every time** |

- **No push while phases are in progress, and no draft pull request mid-way.** This replaces the rule of 2026-12-05 (more than five phases: a draft pull request after P2 and a push for every phase). A plan may still ask for one earlier push when a check exists only in CI; it is then written into that release's kick-off authorization.
- **Before the push**: the full suite in a fresh virtual environment, and a security and personal-data check of everything to be published (secret scan, home-directory paths, personal data other than the public contact email).
- **After the push**: open the pull request with the review findings and the high-risk files in its description, bind it with the pull request tools and read the CI result; CI is not polled.
- **CI failures are the agents' to fix**: reproduce, fix, pass Stage 1 and the affected tests locally, commit (`fix(vX.Y.Z): <summary>` with a plain conditional `git add <files> && git commit`, since `phase_check.py --commit` accepts `wip` and `feat` messages only) and push again. An unrelated failure may be re-run once. The same failure after two fix rounds goes to the user.
- **Never, with or without authorization**: force pushes and `+` refspecs, rebasing, squashing or resetting history, deleting branches or remote refs, `--no-verify`, changing branch protection, required checks, other GitHub settings or `.claude/settings.json` permissions, and editing a workflow to make a check pass.
- **The permission prompt stays**: `.claude/settings.json` asks before every `git push` and `gh pr merge`. The kick-off authorization is the user's decision in the conversation; it does not replace that prompt, and the agents never change the setting. With one consolidated push the prompt appears once, plus once per CI fix.

## 8. Kick-off Authorization

The plan carries the authorization in its section 10.1, filled in for the release (which Git operations, any earlier push, the subagent ceiling). The user approves the plan and starts the release with one message:

```text
開工 vX.Y.Z：批准 docs/plan/vX_Y_Zplan.md，並依其 10.1 節授權自動執行（本機 commit；全部階段、必要審查與本機發布關卡通過後 push、建立 PR、修正 CI；不含合併與發布）。
```

The main agent copies the message into the state file as given; a message that changes the terms is followed as changed. It authorizes, for this release only:

- running every phase of the approved plan under this document, without further confirmation between phases;
- the local Git operations of §7 on the branch `vX.Y.Z`: sub-commits, phase commits, the release commit, and fix commits;
- after every phase, the required reviews and the local release gate passed: pushing `vX.Y.Z` to `origin`, opening the pull request, and pushing fixes until CI passes.

It never authorizes: merging, creating a release or tag, anything in the "never" list of §7, work outside the approved plan, or a change to a settled decision. An authorization given for one release does not carry over to the next.

## 9. Progress State and Resuming

Progress lives in files, never in a conversation.

- **Run folder** `docs/plan/vX_Y_Z_run/` (git-ignored like the plan, kept in the project folder): `STATE.md`, `briefs/`, `reports/`, `patches/`, `logs/`.
- **`STATE.md`** is created from `.claude/skills/rh-plan-new-version/state_template.md` and updated after every dispatch, report, applied diff, accepted package and commit. It holds: the kick-off authorization as given; the current phase and slot; each package's status (`pending`, `briefed`, `dispatched`, `returned`, `applied`, `verified`, `reviewed`, `accepted`, `fix-1`, `fix-2`, `parked`), base commit, subagent ID, workspace, diff file and hash, and the main agent's own test result; file locks; phase acceptance records; the last commit; what is waiting for the user; the capability check; the owner (which session is the main agent) and a heartbeat.
- **One main session may run phase after phase.** Implementation detail stays in the subagents' contexts. At the start of each phase the main agent reads that phase's decisions and acceptance criteria and the state file again, as a new session would. When the conversation is summarized, the state file and git are the truth.
- **One command resumes**: in any session the user types

  ```text
  續跑 vX.Y.Z
  ```

  and the main agent follows the recovery procedure. Nothing is explained or dispatched again by the user, and nothing already accepted is redone.
- **Recovery procedure**:
  1. Read `AGENTS.md`, `docs/handoff.md`, the plan's sections 9 and 10 and `STATE.md`; run `git status`, `git log --oneline -5`, `git branch --show-current` and `git worktree list`. Where git and the state file disagree, git wins and the state file is corrected.
  2. Clean tree and the state file says a phase is committed: start the next phase's first slot. Stage 1 is run again unless the tree is clean and its pass at `HEAD` is logged. An incomplete phase is finished before the next one starts.
  3. Uncommitted changes: compare them with the write scopes of the packages marked `applied` or `verified`. A subset is kept and those packages' tests are re-run. Anything else is first saved as `patches/recovery-<time>.patch`, then reported; uncommitted work is never discarded.
  4. Each `dispatched` package: a report exists, so treat it as `returned`; no report but the workspace has changes, so a new subagent takes over that workspace with the brief; an empty or missing workspace is dispatched again. Stored diffs are recognised by hash and never applied twice.
  5. A background suite or gate without a complete log is run again.
- **One main agent at a time**: a resuming session writes itself as the owner. A session that finds another owner with a fresh heartbeat stops and reports.
- **Optional scheduled resume**: a scheduled task that runs the resume command when the heartbeat is stale. Creating it needs the user's consent, and it is deleted when the release is published or on request.

## 10. Degrading to Serial Development

When the environment cannot run packages in parallel (isolated workspaces unavailable or behaving differently in step 0, background subagents unavailable, usage limits, too little machine capacity), the main agent falls back by itself and says so in the state file and the next report:

- one implementation package at a time, in a single workspace or in the main working tree;
- the gates of §4 and §5 unchanged, including the independent review (a review subagent, or `/code-review` when no subagent can run);
- the same state file, commits and resume command.

Serial development is slower; it is never a reason to drop a check.

## 11. Final Delivery and Release Notes

When the pull request's required checks pass, the main agent stops and reports **once**:

- phases, commits and the pull request link;
- the numbers that were really measured (suite counts, Stage 2 summary, E2E, live IDs), as recorded in `docs/test_report.md`;
- review findings and how each was handled; the high-risk files with the agent's own review and advice;
- deviations from the plan, checks that could not run and why, known limits;
- what remains for the user: the final acceptance and the commands to merge and release.

After the user's command, `AGENTS.md` §5 "Merge PR" applies. Release notes are in English with these parts: Highlights; Upgrade notes (migration head, new or changed settings, breaking changes); Verification (test counts, E2E, link to `docs/test_report.md`); Known limits (link to [`security.md`](security.md) Known Boundaries); and the pull request.

## 12. Limits

- These are instructions to agents, checked afterwards by the main agent; tooling does not enforce them. A subagent's write scope in particular is verified from its diff, not prevented.
- Checks that exist only in CI (the gVisor `runsc` sandbox job, the image job, the migration job on a clean Postgres) are first seen after the consolidated push. The local release gate, the Postgres tests and the fresh-environment suite reduce this; they do not remove it.
- Parallel subagents use more of the usage allowance, and when it runs out every agent stops until it resets; work continues from the state file.
- A scheduled resume needs the desktop application open and the machine awake.
