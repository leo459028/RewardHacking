---
name: rh-release-gate
description: Run the RewardHacking Stage 2 release gate (version anchors, secret scan, ruff, lint-imports, diff check, full pytest, Docker build and Alembic migration, browser E2E) and prepare the test report entry. Use before a release commit, or when asked to run Stage 2, the release gate or the full verification.
---

# Release gate (Stage 2)

Authority: `AGENTS.md` §3 Stage 2 and §5 (release commit only after every step passes).

1. Ask the user to start Docker Desktop if it is not running. Make sure no local LLM inference is running (CPU contention slows the suite).
2. Run the gate in the background (it takes several minutes) and write the summary outside the repo:

   ```bash
   python scripts/release_gate.py --out <scratchpad>/release_gate.md
   python scripts/release_gate.py --skip-docker --skip-e2e --out ...   # automated suite only
   python scripts/release_gate.py --list                               # show the steps
   ```

   It stops at the first failure (`--keep-going` runs the rest) and returns non-zero when any step failed.
   Since `v1.6.4` the core group also runs `doc_headers` (needs the version bumped and the previous release tag fetched) and `github_settings` (needs `gh` signed in, read-only), and the Docker group also runs `alembic check` and `fresh_deploy` (`scripts/fresh_deploy_check.py` deploys the `rewardhacking-api` image built by `docker_build` from `deploy/docker-compose.release.example.yml` in its own compose project; it needs the example's default image to be this version, so run it after `bump_version.py`).
3. Read the summary. On failure, fix and rerun; never record or commit a failing gate.
   The gate's browser step lists the environment-key part of Scenario 21 as skipped (the QA stack keeps `/v1` authentication off). Run Scenario 21 alone as well: `python scripts/browser_manual_test.py --only-scenario-21` against a second API with authentication on (`docs/manual_test.md` 5.21); it fails instead of skipping. The live IDs of the gate's own E2E are in `<scratchpad>/release_gate.browser_e2e.log` (written next to the `--out` summary), so do not run the full E2E a second time for them.
4. Prepend a new entry to the top of `docs/test_report.md` from the summary plus the live IDs in that log (run / review / benchmark IDs). Record only what actually ran.
5. Before pushing, run the suite once in a fresh venv built from `requirements-dev.txt` + `requirements-otel.txt` (CI resolves newer versions than the local environment; see `docs/testing_guide.md` § CI / CD Verification Gate).
6. Then the release commit (`feat(vX.Y.Z): <title>`), using `rh-phase-commit` step 3 with the `feat(...)` message.
7. After the user merges the version PR, follow `AGENTS.md` §5 "Merge PR": sync `main`, create the GitHub Release, confirm `release-image.yml` succeeded and report the release URL and image digest.

Notes: the browser E2E runs against the persistent local stack, so dedup / cap responses on same-day reruns are expected (see `docs/manual_test.md`). The script never edits `docs/test_report.md` itself.
