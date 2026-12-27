---
name: rh-release-gate
description: Run the RewardHacking Stage 2 release gate (version anchors, secret scan, ruff, lint-imports, diff check, full pytest, Docker build and Alembic migration, browser E2E), prepare the test report entry, make the release commit, then push once and open the pull request under the kick-off authorization. Use before a release commit, or when asked to run Stage 2, the release gate or the full verification.
---

# Release gate (Stage 2), push and pull request

Authority: `AGENTS.md` §3 Stage 2 and §5 (release commit only after every step passes; push and PR); `docs/dev_workflow.md` §7 and §11.

1. Before the gate, run `/code-review high` on the whole branch unless the release is documentation-only (`AGENTS.md` §5, review table). Confirm each finding in the code, fix it, and keep the list for the PR description, so the gate runs on the final code.
2. Ask the user to start Docker Desktop if it is not running. Make sure no local LLM inference is running (CPU contention slows the suite).
3. Run the gate in the background (it takes several minutes) and write the summary outside the repo:

   ```bash
   python scripts/release_gate.py --out <scratchpad>/release_gate.md
   python scripts/release_gate.py --skip-docker --skip-e2e --out ...   # automated suite only
   python scripts/release_gate.py --list                               # show the steps
   ```

   It stops at the first failure (`--keep-going` runs the rest) and returns non-zero when any step failed.
   Since `v1.6.4` the core group also runs `doc_headers` (needs the version bumped and the previous release tag fetched) and `github_settings` (needs `gh` signed in, read-only), and the Docker group also runs `alembic check` and `fresh_deploy` (`scripts/fresh_deploy_check.py` deploys the `rewardhacking-api` image built by `docker_build` from `deploy/docker-compose.release.example.yml` in its own compose project; it needs the example's default image to be this version, so run it after `bump_version.py`).
4. Read the summary. On failure, fix and rerun; never record or commit a failing gate.
   The gate's browser step lists the environment-key part of Scenario 21 as skipped (the QA stack keeps `/v1` authentication off). Run Scenarios 21 and 26b as well: `python scripts/browser_manual_test.py --only-scenario-21 --only-scenario-26b` against a second API with authentication on (`docs/manual_test.md` 5.21, 5.26); they fail instead of skipping. The live IDs of the gate's own E2E are in `<scratchpad>/release_gate.browser_e2e.log` (written next to the `--out` summary), so do not run the full E2E a second time for them.
5. Prepend a new entry to the top of `docs/test_report.md` from the summary plus the live IDs in that log (run / review / benchmark IDs). Record only what actually ran.
6. Then the release commit (`feat(vX.Y.Z): <title>`), using `rh-phase-commit` step 3 with the `feat(...)` message.
7. Push and PR, once (record each step in the run's `STATE.md`; after an interruption check the remote branch and existing pull requests first, `docs/dev_workflow.md` §9), and only with this release's kick-off authorization or an explicit user command (otherwise stop here and report):
   - run the suite in a fresh venv built from `requirements-dev.txt` + `requirements-otel.txt` (since `v1.6.7` CI installs the locked versions, so this is where the newest releases are tried; see `docs/testing_guide.md` § CI / CD Verification Gate);
   - check everything to be published for secrets, home-directory paths and personal data (only the public email may appear);
   - `git push -u origin vX.Y.Z` (never forced; the permission prompt is the user's to answer), then open the PR with the review findings and their handling and the high-risk files in the description;
   - read the CI result without polling. Fix a failure yourself: Stage 1 locally, a `fix(vX.Y.Z): <summary>` commit, push again. Never loosen a check; the same failure after two fix rounds goes to the user.
8. When the required checks pass, stop and give the final delivery report (`docs/dev_workflow.md` §11). Never merge or release on your own.
9. After the user merges the version PR, follow `AGENTS.md` §5 "Merge PR": sync `main`, create the GitHub Release, confirm `release-image.yml` succeeded and report the release URL and image digest.

Notes: the browser E2E runs against the persistent local stack, so dedup / cap responses on same-day reruns are expected (see `docs/manual_test.md`). The script never edits `docs/test_report.md` itself.
