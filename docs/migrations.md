# Database Migrations Guide

> **Migration Baseline**: `v1.6.6`
> **Tool**: Alembic  
> **Current Head Revision**: `202612230001` (`api_key_expiry_and_issuer`)

RewardHacking employs Alembic to manage relational schema evolutions across PostgreSQL audit tables. The `v1.5.2` release maintains strict schema compatibility with revision `202606010004`.

---

## Migration Revision History

```text
migrations/versions/
├── 202605190001_create_audit_tables.py           (Baseline: agent_runs, incidents)
├── 202605240001_add_v04_v05_audit_tables.py      (Worker attempts, tool executions, approvals)
├── 202605240002_add_v06_tenant_governance.py     (Tenant ID backfill, governance events)
├── 202605250001_add_v07_tenant_governance_center.py (DB-managed tenants & hashed API keys)
├── 202605250002_add_v08_operations_gate.py       (Operations evidence & release gates)
├── 202605310001_add_v12_control_plane.py         (Workflow & tool registries, execution plans)
├── 202606010001_add_v13_trace_replay.py          (Trace metadata & step-level audit tables)
├── 202606010002_add_v14_checkpoints_replay.py    (Submit/resume checkpoints & replay attempts)
├── 202606010003_add_v15_finops_core.py           (FinOps pricing catalog, usage & cost events)
├── 202606010004_expand_v151_finops_core.py       (Expanded pricing metadata & source audits)
├── 202611070001_add_v158_outcome_review_queue.py (run_outcomes, evaluation_reviews, tenant_evaluation_policies, evaluation_results evidence columns)
├── 202611080001_add_v159_benchmark_honeypot_attestation.py (benchmark_samples, benchmark_runs, honeypot_probes, honeypot_launches, tenant_attestation_keys; cohort / honeypot / attestation columns on run_outcomes, cohort / finding_labels / export link on evaluation_reviews, evaluation_results.suspicion_score)
├── 202611090001_add_v1510_judge_triage_sampling.py (judge_assessments, review_sampling_decisions; triage_priority / triage_score / triage_source / judge_assessment_id on evaluation_reviews; benchmark_runs.judge_config)
├── 202611100001_add_v1511_judge_profiles.py (judge_assessments.profile; tenant_evaluation_policies.allow_external_judge / external_judge_profiles)
├── 202611120001_add_v1512_judge_activation.py (judge_profile_configs, judge_profile_states)
├── 202611120002_add_v160_runtime_foundations.py (legal_holds, retention_purges, retention_tombstones)
├── 202611120003_add_v161_access_audit_integrity.py (dashboard_users, dashboard_sessions, change_requests, audit_chain_entries, audit_chain_checkpoints)
├── 202611180001_add_v162_sandbox_verification.py (sandbox_jobs, sandbox_conformance_runs, verification_suites, sandbox_artifacts, verification_runs)
├── 202611180002_add_default_verification_suite.py (tenant_evaluation_policies.default_verification_suite_id)
├── 202612050001_align_finops_schema_with_models.py (FinOps NUMERIC columns widened to the model types, cost_events.calculation_method VARCHAR(64), ix_budget_violations_resolution_status)
└── 202612230001_api_key_expiry_and_issuer.py (Head: tenant_api_keys.expires_at / issued_by_key_id, ix_tenant_api_keys_issued_by_key_id)
```

`202612230001` (`v1.6.6`) only adds: two nullable columns and one index on `tenant_api_keys`, with no backfill. `NULL` in `expires_at` means the key does not expire and `NULL` in `issued_by_key_id` means no issuer was recorded; every key issued before `v1.6.6` has both ([`data_model.md`](data_model.md)).

### Revision ID Rule (since `v1.6.0`)

Revision IDs look like dates (`YYYYMMDD` + a 4-digit serial), so they must not invent dates:

1. Use the **real creation date** plus serial `0001` (`YYYYMMDD0001`).
2. If that is not greater than the current head, keep the **head's date** and increment its serial (for example, head `202611120001` on 2026-11-09 gives `202611120002`). The gap closes once the calendar passes the head's date and never grows again.
3. The file name starts with the revision ID, `down_revision` is the previous head, and the docstring `Create Date` is the real creation time.

IDs therefore increase monotonically, file-name order equals execution order and there is one head. `202611080001`–`202611120001` (`v1.5.9`–`v1.5.12`) predate this rule and carry dates later than their real creation dates; already-applied revisions are never renamed. `tests/test_v160_migration_ids.py` enforces the rule for every revision from `202611120002` on.

---

## Standard Operations

### Apply Pending Migrations
```bash
alembic upgrade head
```

### Inspect Current Database Revision
```bash
alembic current
```

### Rollback Previous Migration
```bash
alembic downgrade -1
```

**A downgrade can delete data, and upgrading again does not bring it back.** Take a backup first (`pg_dump`). Below `202612230001` the expiry and the issuer of every API key are dropped: keys that had an expiry (expired ones included) work without a time limit, and a cascade revocation can no longer tell which keys a key issued. Revoke expired keys before such a downgrade. Going back to an image older than `v1.6.6` **without** a schema downgrade makes expired keys usable again too, because that image does not check the expiry (the same holds for old replicas during a rolling update), so revoke expired keys first. In the other direction, run `alembic upgrade head` before the `v1.6.6` image serves requests: it reads both columns. An older image cannot run its start-up migration on a newer revision (Alembic reports `Can't locate revision`): start it with `RH_AUTO_MIGRATE=false`, or downgrade with the newer image first. Below `202612050001` the FinOps columns go back to `NUMERIC(18,8)` / `NUMERIC(18,6)` / `VARCHAR(32)`: the downgrade first counts rows that would not fit (integer part of 10 or more digits, 12 for `usage_events.quantity`; more than 8 decimal places, 6 for `usage_events.quantity`; or a `calculation_method` over 32 characters) and stops with `downgrade_refused: <n> row(s) in <table> ...` without changing anything, so no value is rounded. Below `202611180002` the tenants' default verification suite is dropped; below `202611180001` the five sandbox tables are dropped with every verification suite, snapshot, platform re-run, sandbox job and conformance run.

### Generating a New Migration
When altering SQLAlchemy models under `app/models/`:
```bash
alembic revision --autogenerate --rev-id <YYYYMMDDNNNN> -m "describe_schema_change"  # see Revision ID Rule
```

### Schema Drift Check (since `v1.6.4`)

`alembic check` compares the models with the database after `upgrade head` and fails on any difference (it does not compare server defaults). Run it on a fresh Postgres database before committing a migration:

```bash
alembic upgrade head && alembic check   # expected: No new upgrade operations detected.
```

`migrations/env.py` imports every module under `app/models/` (`pkgutil`), so a new model file needs no registration; a hand-written list once missed `governance_event` and the check proposed dropping that table. CI runs `alembic check` after both upgrades of the `migrations` job, and the release gate runs it in the `api` container (`alembic_check`). Tests use `create_all` on SQLite and cannot see this kind of drift: by `v1.6.3`, 61 differences had built up (column types the models had widened without a migration, 47 indexes that only existed in the models). `202612050001` aligned them; of those indexes only `ix_budget_violations_resolution_status` is used by a query, so the models dropped the other 46.

---

## Docker Execution Context

When running in containerized environments, invoke migrations inside the API container to leverage internal container network hostnames:

```bash
docker compose exec -T api alembic upgrade head
docker compose exec -T api alembic current
```
