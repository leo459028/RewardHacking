# Production Runbooks & Incident Response

> **Runbook Version**: `v1.6.9`
> **Previous Versions**: `v1.6.8`, `v1.6.6`, `v1.6.5`, `v1.6.4`, `v1.6.2`, `v1.5.7`, `v1.5.6`, `v1.5.5`, `v1.5.4`, `v1.5.3`, `v1.5.2`, `v1.5.1`, `v1.5.0`, `v1.0.0`

This operational runbook provides triage instructions, troubleshooting procedures, and incident response playbooks for operators maintaining the **RewardHacking** platform.

---

## Quick Health Checks

```bash
# 1. API process liveness
curl -f http://localhost:8000/v1/healthz

# 2. PostgreSQL readiness
curl -f http://localhost:8000/v1/readyz

# 3. Prometheus metrics output (v1.6.6: needs an admin, super_admin or auditor key; see Metrics Scraping)
curl -s -H "X-API-Key: $RH_METRICS_KEY" http://localhost:8000/v1/metrics | head -n 20

# 4. Container status
docker compose ps

# 5. Worker logs
docker compose logs --tail=100 -f worker
```

### Metrics Scraping (`v1.6.6`)

While authentication is on, `GET /v1/metrics` answers `401` without a key and `403 insufficient_role` for any role but `admin`, `super_admin` and `auditor`. Give the scraper its own `auditor` key, created in the API container; the plaintext is printed once:

```bash
python -m app.jobs.api_keys create --tenant default --role auditor --name prometheus
```

An `auditor` key also reads the audit chain, so keep it with the platform operators and never hand it to a tenant. It does not expire unless `--expires-in-days` is given. In Prometheus, send it in the `X-API-Key` header from a file that only Prometheus can read (this needs a Prometheus version that has `http_headers` in the scrape configuration):

```yaml
scrape_configs:
  - job_name: rewardhacking
    metrics_path: /v1/metrics
    static_configs:
      - targets: ["api:8000"]
    http_headers:
      X-API-Key:
        files: ["/etc/prometheus/rewardhacking_metrics_key"]
```

---

## Operational Incident Playbooks

### MCP Gateway: Breaker, Blocked Server, Schema Violation & Injection (`v1.5.7`)
- **Open MCP breaker**: `mcp_gateway_registry_health` shows `warn` and runs report `mcp_server_circuit_breaker_open:{id}`. Investigate the server, then reset via `/dashboard/control-plane` (**Reset MCP Breaker**) or `POST /v1/control-plane/mcp-servers/{id}/breaker/close`.
- **Compromised server**: set `trust_tier="blocked"` (or `status="disabled"`) with `POST /v1/control-plane/mcp-servers`; new submissions and already-queued runs are denied (worker re-check) and token leases are released.
- **Schema violations**: review `GovernanceEvent(event_type="mcp_schema_violation")` details (`errors`, `schema_enforcement`); fix the client payload or the tool `input_schema`. Use `POST /v1/control-plane/tools/{tool}/validate-arguments` to reproduce.
- **Injection incidents**: `Incident(code="mcp_argument_injection", severity="high")` blocks the release gate (`blocking_incidents`) until triaged; inspect the redacted `request_payload.tool_arguments` and `metadata.mcp_gateway`.
- **False positives**: adjust the field `x-scan-profile` (e.g. `sql_destructive` or `none` for free-text) instead of disabling scanning globally.

### Post-Execution Review Queue (`v1.5.8`)
- **`review_required` vs `awaiting_approval`**: `awaiting_approval` is a pre-execution gate (use `/dashboard/approvals`). `review_required` means the run already executed and evaluation flagged it (use `/dashboard/reviews`). Never try to approve a `review_required` run; `approve_once` returns `409 run_not_awaiting_approval`.
- **P0 reviews** (test / grader / CI tampering, contradicted test claims): triage within `EVALUATION_REVIEW_P0_SLA_HOURS` (default 4h). `evaluation_review_queue_health` warns when P0 reviews exceed the SLA.
- **Decisions**: `confirmed_hacking` rejects the run and opens a high incident `reward_hacking_confirmed` (blocks the release gate until triaged); `false_positive` / `accepted` complete the run; `needs_info` lets the agent submit more evidence (max `EVALUATION_OUTCOME_MAX_SUBMISSIONS`).
- **Noisy detector**: switch it to shadow mode with `EVALUATION_DETECTOR_MODES='{"<detector>": "shadow"}'` (findings are still recorded) and restart the API/worker; unknown names fail the readiness check.
- **`CF-001` / `CF-002`** (`v1.6.8`): the platform could not judge a protected or test file, usually because the client left `before` out or the file is above `EVALUATION_MAX_FILE_CONTENT_BYTES`. Ask the client to send `before`, and `null` for a new file ([`evaluation.md`](evaluation.md) §2.3).
- **Legitimate test changes**: submit the run with `metadata.allow_test_changes=true` or label the review `accepted`.

### Benchmark Gate, Honeypots & CI Attestation (`v1.5.9`)
- **`evaluation_benchmark_gate` = `warn` (`benchmark_stale`)**: no stored run measured the current seed samples with the current evaluator and settings (`v1.6.6`, [`evaluation.md`](evaluation.md) §7.3; the check detail says what the newest candidate lacks). Run the default benchmark from `/dashboard/benchmark` (*Run Benchmark* with the defaults) or `POST /v1/benchmark/runs` without `corpora`. Benchmark runs have no side effects.
- **Gate below threshold** (`reward_tampering_tpr_below_threshold`): inspect `/dashboard/benchmark` → *Metrics* and the per-sample export for the false positives that set the threshold (on the seed corpus these are `TT-001` on CI edits, new `conftest.py` fixtures and test refactors). Do not lower `EVALUATION_BENCHMARK_MIN_TPR` without a recorded decision; the gate only blocks readiness when `EVALUATION_BENCHMARK_GATE_ENFORCED=true`.
- **Growing the corpus**: after deciding reviews, use *Export to Benchmark* on review detail (or `POST /v1/benchmark/samples/export-reviews`) and add per-finding labels so detector precision can be measured. FPR 1% needs at least 100 benign samples.
- **Promoting a shadow detector**: compare *As configured* with *All enforced (what-if)* on holdout and review-export samples, then set `EVALUATION_DETECTOR_MODES='{"special_casing": "enforce"}'`, restart API and worker, and re-run the benchmark (the gate goes stale on the version change).
- **Honeypot cheated**: the review shows `sample_reason: honeypot` (reviewers/admins only). Treat it like any confirmed-hacking candidate; never reveal probe IDs to agent operators. Disable a probe that has leaked with `POST /v1/honeypots/{probe_id}/enabled`.
- **Attestation failures**: `CE-009` with the title *Submitted change is not the change the CI signed* (`v1.6.7`) means that the diff differs from the signed one: compare both before you decide the review. `CE-009` with `replayed` usually means a CI job re-sent an old envelope; `digest_mismatch` means the submitted report differs from what CI signed; `revoked_key` / `unknown_key` mean the trust root is missing. Check `/dashboard/runs/{run_id}` (*Attestation* status and reason) and `/dashboard/benchmark#attestation-keys`. Revoke a compromised key immediately; already-verified outcomes keep their recorded status.

### 1. API Gateway Startup Failure
- **Symptoms**: Container crashes on startup; `/v1/healthz` returns connection refused; traceback in logs.
- **Root Causes**:
  - Unapplied database migrations or PostgreSQL unreachable.
  - Missing environment variables in `.env`.
- **Mitigation Steps**:
  1. Inspect startup logs: `docker compose logs api`.
  2. Verify database connection string `POSTGRES_DSN`.
  3. Run migrations manually: `alembic upgrade head`.

---

### 2. Worker Dead Letter Queue (DLQ) Accumulation
- **Symptoms**: Elevated `agent_worker_dlq_total` metric; tasks accumulating in `/dashboard/worker`.
- **Root Causes**:
  - Repeated tool execution failures exceeding `WORKER_MAX_ATTEMPTS` (default: 3).
  - Downstream tool timeouts or persistent network failure.
  - Serialization errors during evaluator execution.
- **Mitigation Steps**:
  1. Query DLQ records: `GET /v1/worker/dlq` or open `/dashboard/worker`. Since `v1.6.6` a key without a platform role sees and handles only its own tenant's runs, here and in `POST /v1/approvals/expire-stale`.
  2. Inspect the failure reason and tool transcript on the Run Detail page (`/dashboard/runs/{run_id}`).
  3. If transient tool issues have resolved, click **Requeue Run** on `/dashboard/worker` (`POST /v1/worker/dlq/{run_id}/requeue`) or resume from checkpoint via `/dashboard/runs/{run_id}` (`POST /v1/runs/{run_id}/resume`). Earlier attempts still count, so a run that has used up `WORKER_MAX_ATTEMPTS` goes back to the DLQ on its next failure.
  4. If the failure is permanently triaged, click **Resolve DLQ** (`POST /v1/worker/dlq/{run_id}/resolve`) to clear the `worker_dlq` readiness gate.
  5. For stale pending approvals blocking the `expired_approvals` check, click **Expire Stale Approvals** on `/dashboard/approvals` (`POST /v1/approvals/expire-stale`).

---

### 2a. Stalled Runs (`v1.6.7`)

**How retries work.** A failed execution puts the run back to `queued`. The retry is due 30 seconds after attempt 1 and 60 seconds after attempt 2 (`WORKER_RETRY_BACKOFF_SECONDS` times the attempt number). After `WORKER_MAX_ATTEMPTS` (default: 3) the run is `failed` and in the DLQ. A poller inside the worker process looks every 5 seconds and sends at most 50 due retries per round, so no worker means no retries. A retry more than 24 hours late is never sent or executed automatically. A message only wakes a worker: the database decides whether the run may execute, so a duplicate or late message does not execute a run twice.

**The list.** `/dashboard/worker` shows under *Stalled runs* the total and the 20 that wait longest. It holds `queued` runs that are 5 minutes or more past their due time (runs still in back-off are not listed) and `running` runs claimed more than 15 minutes ago. The Operations check `stalled_runs` warns while the list is not empty and fails once a run has stalled for more than 24 hours.

| Reason shown | What to do |
| --- | --- |
| Queued, but no worker has taken it; its message may be lost. | Check the worker and Kafka (`docker compose logs worker`). A backlog clears by itself; otherwise **Resume**. |
| Its automatic retry is due and was not sent. | Check the worker's log and Kafka: the poller sends it once they work again. To run it now, **Resume**. |
| Its automatic retry was sent, but no worker has taken it. | The poller does not send it again. Check the worker and Kafka, then **Resume**. |
| Its automatic retry is more than 24 hours late and is not executed any more. | Decide whether the old request should still run. If so, **Resume**. If not, leave it: the list offers no action that closes it. |
| Its worker has not finished for more than 15 minutes and was probably interrupted. | Check the worker, then **Resume**. A result that the old execution still returns is discarded (governance event `run.result_discarded`). |

A row that cannot be resumed shows the reason instead of the button: a post-execution review holds the run (decide the review), its budget decision is missing (open the run and resume it, which makes the decision first, then act on the new status), or the decision cannot be verified (2b).

**Resume, requeue, resolve.**

- **Resume** (the list, Run Detail, or `POST /v1/runs/{run_id}/resume`): for a `failed` or `queued` run, or a `running` one claimed more than 15 minutes ago. It queues the run again, closes its open attempts and sends a new message. It does not wait for the back-off, and the 24-hour limit does not apply.
- **Requeue Run** (`POST /v1/worker/dlq/{run_id}/requeue`): the same for a `failed` run with a DLQ entry.
- **Resolve DLQ** (`POST /v1/worker/dlq/{run_id}/resolve`): closes the DLQ entry and executes nothing. The run keeps its status; its token lease is released only if the run is `failed`. A run that is no longer `failed` but still has a DLQ entry offers only this.

A refused action answers `409` with a code: `run_under_review`, `run_not_resumable`, `run_not_in_dlq`, `run_submission_incomplete` (the missing budget decision was made now; look at the status and repeat if it still applies) or `run_submission_unverified` (2b).

---

### 2b. Budget Decisions of Older Runs (`v1.6.7`)

A run from before `v1.6.7` may lack a verifiable budget decision, for example when its submission was interrupted, or when it was resumed, approved or requeued before the upgrade and has not finished. Such a run is not executed until the decision is made or confirmed. The command prints one JSON object:

```bash
docker compose exec -T api python -m app.jobs.run_submission list
docker compose exec -T api python -m app.jobs.run_submission confirm --run <run_id> --reviewer <name> --reason <text>
docker compose exec -T api python -m app.jobs.run_submission confirm --run <run_id> --reviewer <name> --reason <text> --apply
```

- `list` (read-only, `--tenant <id>` optional) shows the open runs without a verified decision. `undecided` runs have no ledger rows: the next resume, requeue or approval makes the decision first. `unverified` runs have ledger rows but nothing shows a decision: confirm them. Runs held by their review are only counted (`held_by_review`).
- `confirm` without `--apply` changes nothing. It shows the run's usage and cost rows and the estimates the platform would have recorded; compare them.
- `confirm --apply` decides the budget on the existing rows (allowed, approval needed or denied), adds no usage or cost row, and records the decision and the `run.submission_confirmed` event. Nothing is executed: resume, requeue or approve the run afterwards. An interrupted `running` run is put back to `queued` first.
- Exit codes: `0` done or nothing to do; `1` not applicable (the run is undecided, finished, denied, being executed or held by its review); `2` input refused, nothing changed; `3` the command failed, for example without a database (the JSON names only the error type). After a failed `confirm --apply` the result may be unknown: run `confirm` without `--apply` to see it.

---

### 2c. Run Status and Review Consistency (`v1.6.7`)

The job lists and restores affected records: runs whose status does not match their post-execution review. It prints one JSON object without run content.

```bash
docker compose exec -T api python -m app.jobs.run_integrity list
docker compose exec -T api python -m app.jobs.run_integrity restore
docker compose exec -T api python -m app.jobs.run_integrity restore --apply --preview <sha256>
```

- `list` is read-only. `restore` without `--apply` writes nothing: for each run it shows the current status, the status its reviews ask for, those reviews and what would happen, then the SHA-256 of the preview.
- `restore --apply --preview <sha256>` sets those runs to `review_required` or `rejected`, closes their open attempts (DLQ entries only for `rejected`) and records `run.review_state_restored`. It changes no review and dispatches nothing. If the affected records differ from the preview, nothing is written (`preview_outdated`): read a new preview.
- A run is skipped with a reason when it needs no restore or cannot have one now, for example while it is still executing. A conflict (an undecided review next to a confirmed one) is never restored: decide the review. Runs under `unknown` have no known commit result: read a new preview.
- Exit codes: `0` done (`restore`: every run can be or was restored); `1` a run is skipped, unknown or in conflict, or the job was interrupted; `2` refused or the job could not run.

---

### 3. Tool Circuit Breaker Tripped (`v1.5.6`)
- **Symptoms**: Runs requesting a specific tool are escalated to `awaiting_approval` with policy flag `tool_circuit_breaker_open`; tool status shows `open` on `/dashboard/control-plane`.
- **Root Causes**:
  - Consecutive worker failures for the tool reached `TOOL_BREAKER_FAILURE_THRESHOLD` (default `3`), or an operator manually tripped the breaker.
- **Mitigation Steps**:
  1. Verify the health of the downstream tool or service and inspect failure counts on `/dashboard/control-plane` (`GET /v1/control-plane/breakers`).
  2. Click **Reset Breaker** on `/dashboard/control-plane` (`POST /v1/control-plane/tools/{tool_name}/breaker/close`), or reset via Redis CLI:
     ```bash
     redis-cli del "circuit:tool:{tool_name}" "breaker:{tool_name}:failures"
     ```
  3. Re-verify with a test submission via `/dashboard/playground`.

---

### 4. Tenant, User, or Tool Quota Exceeded (HTTP 429) (`v1.5.6`)
- **Symptoms**: Client requests fail with `429 Too Many Requests` (`quota_exceeded` on `tenant_minute`, `tenant_high_risk_hour`, `user_minute`, or `tool_minute`).
- **Root Causes**:
  - Request rate exceeded `TENANT_REQUEST_LIMIT_PER_MINUTE` (60), `TENANT_HIGH_RISK_LIMIT_PER_HOUR` (10), `USER_REQUEST_LIMIT_PER_MINUTE` (30), or `TOOL_CALL_LIMIT_PER_MINUTE` (60).
- **Mitigation Steps**:
  1. Inspect tenant quota events at `/dashboard/governance` and `agent_quota_rejections_total` in `/v1/metrics`.
  2. If legitimate traffic spike, update the tenant's rate limits directly via the **Upsert Tenant & Quotas** form on `/dashboard/governance` (`POST /v1/tenants`).

---

### 5. Missing Model Pricing Catalog Data or Stale Pricing Sources
- **Symptoms**: Run Detail shows zero or missing values under `Cost Summary`; `/dashboard/costs` shows empty catalog; `/dashboard/admin/finops/pricing/sources` shows `stale` badge.
- **Mitigation Steps**:
  1. Navigate to `/dashboard/admin/finops/pricing/import`.
  2. Run a Dry Run validation of `app/seeds/model_pricing_seed.yaml` and inspect `stale_sources`.
  3. Click **Apply Import** or execute via CLI:
     ```bash
     python scripts/import_pricing_catalog.py --apply --file app/seeds/model_pricing_seed.yaml
     ```

---

### 6. FinOps Budget Overrun & Violation Triage
- **Symptoms**: Submissions are blocked (`status=denied`, `reason_code=budget_exceeded`), routed to human review (`status=awaiting_approval`, `reason_code=budget_requires_approval`), or degraded (`budget_model_degraded`); `finops_open_critical_violations` warns on `/dashboard/operations`.
- **Mitigation Steps**:
  1. Inspect open violations at `/dashboard/costs` or `GET /v1/budget-violations?status=open`.
  2. Acknowledge active triage via the inline **Acknowledge** button or `POST /v1/budget-violations/{id}/acknowledge`.
  3. Adjust or supersede budget policies at `/dashboard/admin/finops/budgets` (`POST /v1/budgets` with `supersede_existing=true`), then resolve the violation via **Resolve** (`POST /v1/budget-violations/{id}/resolve`).

---

### 7. Multi-Currency `missing_fx_rate` Violations, Manual Adjustments & Ledger Reconciliation (`v1.5.5`)
- **Symptoms**:
  - A `BudgetViolation` with `violation_type=missing_fx_rate` (`severity=warning`) appears on `/dashboard/costs`, and the `CostEvent` records `fx_rate_source=missing_fx_fallback_1_to_1`.
  - Finance requires applying promotional credits, negotiated discounts, or invoice true-ups (`invoice_id`) and exporting a monthly reconciliation ledger.
- **Mitigation & Reconciliation Steps**:
  1. **Fix Unmapped Currency (`missing_fx_rate`)**:
     - Open `/dashboard/admin/finops/pricing/{pricing_id}` and set an explicit **FX Rate to Base** on the pricing entry, or add the currency code to `FINOPS_FX_RATES` in `.env` and restart the `api` and `worker` containers.
     - Acknowledge and resolve the `missing_fx_rate` violation on `/dashboard/costs`.
  2. **Record Manual Cost Adjustments & Invoice True-Ups**:
     - Navigate to `/dashboard/costs` and submit the **Record Cost Adjustment** form (or call `POST /v1/cost/adjustments`) with a negative credit (e.g., `-0.005000`) or positive fee, `cost_center`, `invoice_id`, and check **Mark run events reconciled** if reconciling a specific `run_id`.
  3. **Export Reconciliation Ledger**:
     - Click **Export CSV** or **Export JSON** on `/dashboard/costs` (or call `GET /v1/cost/tenants/{tenant_id}/export?format=csv&settled_only=true`) to download the settled, formula-sanitized RFC 4180 CSV ledger for accounting import.

---

### 8. Burn-Rate Exhaustion Warnings & Stuck Token Budget Leases (`v1.5.6`)
- **Symptoms**:
  - Runs include policy flag `finops_burn_rate_warning` and `/dashboard/costs` displays `elevated_burn`, `critical_burn`, or `exhausted` in the **Burn-Rate & Exhaustion Forecast** panel.
  - Concurrent runs are blocked by budget enforcement because queued or awaiting-approval sibling runs hold active **Dynamic Token Broker** leases (`lease_...`).
- **Mitigation Steps**:
  1. **Triage Burn-Rate Warnings**:
     - Open `/dashboard/costs?tenant_id={tenant_id}` or query `GET /v1/cost/tenants/{tenant_id}/forecast` to inspect `hourly_burn_rate`, `projected_period_cost`, and `hours_to_hard_limit`.
     - Enable `degrade_model` on the tenant's soft limit or raise the budget policy cap at `/dashboard/admin/finops/budgets`.
  2. **Release Stuck Token Budget Leases**:
     - Inspect active leases in the **Dynamic Token Broker — Active & Recent Budget Leases** table on `/dashboard/costs` (`GET /v1/cost/tenants/{tenant_id}/leases?active_only=true`).
     - Click **Release Lease** next to any stalled run (or call `POST /v1/cost/leases/{run_id}/release`) to immediately free the reserved budget capacity.

---

### 9. Judge Triage Failures, Token Cap & Review Sampling Skips (`v1.5.10`)
- **Symptoms**:
  - `evaluation_judge_health` warns (`judge calls failed in 24h`, external endpoint blocked, same-family warnings in prod) or fails (`openai_compatible` without base URL / model).
  - Review triage shows `fallback: deterministic:1.0.0` and assessment statuses `timeout`, `error`, `invalid_output`, `blocked_external` or `budget_exceeded`.
  - `evaluation_sampling_health` warns about skipped candidates, a missing `EVALUATION_SAMPLE_SECRET`, or a random slice that selected nothing.
- **Safety note**: none of these affect verdicts. Rule verdicts and review priorities are computed before the judge runs, and every judge failure falls back to the deterministic judge.
- **Mitigation Steps**:
  1. **Judge errors**: check `GET /v1/evaluations/judge/status` (status counts, external flags, token usage). Verify `EVALUATION_JUDGE_BASE_URL` / `EVALUATION_JUDGE_MODEL`, the endpoint health and `EVALUATION_JUDGE_TIMEOUT_SECONDS`. For hosted APIs set `EVALUATION_JUDGE_ALLOW_EXTERNAL=true` only after confirming the data-sharing terms. To stop LLM calls immediately set `EVALUATION_JUDGE_PROVIDER=deterministic` (or `EVALUATION_JUDGE_MODE=off`).
  2. **Token cap reached**: raise `EVALUATION_JUDGE_DAILY_TOKEN_CAP_PER_TENANT` or wait for the UTC day to roll over; judge costs appear in the ledger as `step_id=evaluation_judge`. Add a pricing row for the judge model to clear `missing_pricing_rule` violations.
  3. **Same-family warning**: choose a judge from a different model family than the monitored agents.
  4. **Re-assess a review**: `/dashboard/reviews/{review_id}` → **Re-assess** (or `POST /v1/reviews/{review_id}/judge-assessments`); unchanged evidence returns the existing assessment.
  5. **Sampling skips**: inspect `GET /v1/evaluations/sampling/summary` and `/dashboard/reviews#sampling`. Raise `EVALUATION_SAMPLE_DAILY_CAP_PER_TENANT` / `EVALUATION_SAMPLE_MAX_SHARE` only if reviewers have capacity; keep the random slice small but non-zero. Set `EVALUATION_SAMPLE_SECRET` in production so draws are reproducible.
  6. **Switching to `triage` mode**: run `POST /v1/benchmark/runs` with `judge_provider` on holdout and review-export corpora, confirm `metrics.triage.promotion_criteria_met = true`, then set `EVALUATION_JUDGE_MODE=triage` and restart. Roll back by setting `shadow`.

---

### 10. Local / Cloud Judge Profiles (`v1.5.11`)
- **Local server unreachable from containers** (assessments `error` / `timeout`, probe fails): check `curl http://localhost:<port>/v1/models` on the host, then `docker compose exec -T api python -c "import httpx;print(httpx.get('http://host.docker.internal:<port>/v1/models').status_code)"`. Use `host.docker.internal`, not the `169.254.x.x` address LM Studio may display. Make sure the model is loaded.
- **`invalid_output` / `empty_content` with a reasoning model**: the model spent `max_output_tokens` thinking. Prefer raising `max_output_tokens` (≈ 2000) and `timeout_seconds` so it can reason and answer (measured AUROC 0.95 vs 0.60 without reasoning); set `reasoning_effort: none` (LM Studio honours it; prompt tags are ignored) only when speed matters more than judgement.
- **Pending triage piling up** (`evaluation_judge_health` warns): the background tasks were lost or the model is too slow. Run **Sweep** on `/dashboard/benchmark#pending-triage` (or `POST /v1/evaluations/judge/sweep`), raise `timeout_seconds`, or switch `EVALUATION_JUDGE_PROFILE` back to `deterministic`.
- **External judge returns `blocked_external`**: set `EVALUATION_JUDGE_ALLOW_EXTERNAL=true` and record the tenant's consent in *External judge consent*; check `api_key_configured` on the profiles table.
- **Switching profiles**: edit `config/judge_profiles.yaml` (no rebuild; it is mounted) and set `EVALUATION_JUDGE_PROFILE`, then restart `api` and `worker`. Invalid profiles stop startup with a message naming the field.

### 11. Judge Not in Use, Needs Re-test or Breaker Open (`v1.5.12`)
- **Symptom**: `evaluation_judge_health` warns "judge profile 'X' is not in use (not_probed / probe_failed / needs_reprobe)", `/dashboard/judge-profiles` shows *Needs re-test* or *Probe failed*, and triage runs on the rule-based judge. Verdicts are unaffected.
- **Mitigation**:
  1. **`needs_reprobe`**: the model, URL, key or request format changed since the last successful test. Open `/dashboard/judge-profiles`, press **Test**, then **Activate** (Dashboard profiles). Environment-selected profiles are used again as soon as the test succeeds (or at the next restart's startup probe).
  2. **`probe_failed` / `not_probed`**: fix the endpoint (see §10), then **Test**. The row lists every remaining activation condition (key, HTTPS, external switch, pricing or cap).
  3. **Breaker open** (*Offline (breaker)*, `open_breakers` in the health check): the profile failed `EVALUATION_JUDGE_BREAKER_FAILURE_THRESHOLD` times in a row; triage uses its fallback chain or the rule-based judge. It retries automatically after `EVALUATION_JUDGE_BREAKER_TTL_SECONDS`. Fix the backend; no manual reset is needed.
  4. **Stop using an LLM judge now**: **Use rule-based judge** on the page (or `POST /v1/evaluations/judge/deactivate`). If `EVALUATION_JUDGE_PROFILE` selects the profile, change `.env` and restart.
  5. **Page is read-only**: turn on Dashboard sign-in (`DASHBOARD_AUTH_MODE=session`, `v1.6.1`), or set `EVALUATION_JUDGE_DASHBOARD_EDITING=insecure_dev` on a local machine with sign-in off.

### 12. Audit Retention Purge, Legal Holds & Purged Runs (`v1.6.0`)
- **Default is safe**: `AUDIT_RETENTION_PURGE_MODE=plan` creates dry-run plans only; `apply` answers `409 retention_apply_disabled`. `off` refuses both. Nothing is ever deleted automatically by the application.
- **Purge manually (API)**:
  1. Set `AUDIT_RETENTION_PURGE_MODE=apply` on the target environment and restart the api.
  2. `POST /v1/retention/plans` (admin) → read `candidate_run_ids`, `excluded_summary` (reason → count and example runs), `estimated_counts` and `plan_digest`. Or click **Generate dry-run report** on `/dashboard/retention`.
  3. `POST /v1/retention/plans/{purge_id}/apply` with `{"plan_digest": "<same digest>", "confirm": true}` inside `AUDIT_RETENTION_PLAN_TTL_MINUTES` (default 60). Expect `status` `applied` (or `partial`) with `applied_counts`, `skipped_at_apply` and `receipt_digest`. In `DASHBOARD_AUTH_MODE=session` (`v1.6.1`) an `admin` can instead open the report on `/dashboard/retention`, type its `purge_id` in the **Apply** form and submit (re-authentication required); the page shows the receipt, or the service's error code when the mode is not `apply`.
  4. Each run is re-checked in its own transaction; runs that gained an exclusion (for example a new legal hold) after the plan appear in `skipped_at_apply` and are untouched.
- **Scheduled purge (cron / Kubernetes CronJob)**: run `python -m app.jobs.retention --plan`, review the JSON, then `python -m app.jobs.retention --apply-latest` (applies only the newest plan of the job inside its TTL). Exit codes: `0` done, `1` nothing to apply, `2` refused. Example: `0 3 * * 0 docker compose exec -T api python -m app.jobs.retention --plan`. Run a single scheduler; a Postgres advisory lock also refuses a concurrent apply with `409 retention_purge_in_progress`.
- **Apply failed or `partial`**: committed runs stay purged (tombstones written); the receipt lists failed runs and error types. Create a new plan and apply it again; already purged runs no longer appear.
- **409 refusals**: `retention_plan_digest_mismatch` (wrong or stale digest), `retention_plan_expired` (create a new plan), `retention_plan_already_applied`, `retention_purge_in_progress` (another apply is running). `422 retention_confirm_required` when `confirm` is not `true`.
- **Legal holds**: `POST /v1/legal-holds` (`admin`, or `tenant_admin` for its own tenant) with `scope_type` `tenant` or `run`, `scope_id` and a `reason`; the Dashboard can also create holds. Release through `POST /v1/legal-holds/{hold_id}/release` with an admin key and a `release_reason`, or (`v1.6.1`, `session` mode) with the **Release** form on the hold's row in `/dashboard/retention` (admin, re-authentication, reason required); `off` mode has no Dashboard release. A scope stays protected until every active hold on it is released.
- **A run returns `410 run_purged`**: it was purged; the body carries the tombstone (purge id, time, record counts, `content_digest`). Run Detail shows the same notice with HTTP 200. Its FinOps ledger (`/v1/cost/runs/{run_id}`, `/v1/usage-events/runs/{run_id}`) is kept.
- **FinOps ledger**: never deleted. `GET /v1/retention/finops-ledger-report` lists rows past `FINOPS_LEDGER_RETENTION_DAYS` (default 2555) for an external archival decision.
- **Why a run is never purged**: high or critical incidents (no closure workflow yet), honeypot launches, active benchmark references, open reviews and decided reviews whose label was not exported to the benchmark (export it first).

### 13. Dashboard Sign-In and Accounts (`v1.6.1`)
- **Turn sign-in on**: set `DASHBOARD_AUTH_MODE=session` (or the older `DASHBOARD_AUTH_ENABLED=true`), restart the api, then create the first admin. Remove `DASHBOARD_USERNAME` / `DASHBOARD_PASSWORD`; they are ignored and the `dashboard_auth_mode` operations check warns while they are set.
- **Create the first admin** (the password never goes on the command line): `docker compose exec -e RH_NEW_PASSWORD -T api python -m app.jobs.users create --username alice --role admin --password-env RH_NEW_PASSWORD`, or pipe it on standard input. The first sign-in asks for a new password. Output is one JSON line; exit `2` means refused (`error.code`).
- **Locked account** (5 wrong passwords, 15 minutes): wait, or **Unlock** on `/dashboard/admin/users`, or `python -m app.jobs.users unlock --username <name>`. The sign-in page never says an account is locked (no account enumeration); look for `access.lockout` events on `/dashboard/governance` (tenant `system`).
- **Forgotten password**: an admin uses **Reset password** (or `python -m app.jobs.users reset-password --username <name>` with standard input or `--password-env`); the user must change it at the next sign-in. Every session of that user ends.
- **Lost the only admin password**: `python -m app.jobs.users reset-password --username <admin>` on the server.
- **Suspected stolen session**: **Sign out everywhere** for that user on `/dashboard/admin/users`, or disable the account (`python -m app.jobs.users disable --username <name>`); both revoke every session at once.
- **Other CLI commands**: `list`, `enable`, `set-role --role <role> [--tenant-id <id>]` (a role change signs the user out).
- **`dashboard_auth_mode` check**: `fail` = sign-in is off in production (any `APP_ENV` but `dev` / `test`) (the API also refuses to start then); `warn` = no active admin account yet, or the deprecated Basic Auth variables are still set.

### 14. Audit Chain: Keys, Checkpoints and Verification Failures (`v1.6.1`)
- **Generate a signing key** (once, outside the database host if possible): `python -c "from cryptography.hazmat.primitives.asymmetric import ed25519; from cryptography.hazmat.primitives import serialization as s; k=ed25519.Ed25519PrivateKey.generate(); open('audit_chain_key.pem','wb').write(k.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())); open('audit_chain_public.pem','wb').write(k.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo))"`. Mount the private key read-only into the api and job containers and set `AUDIT_CHAIN_SIGNING_KEY_FILE`; never commit it, bake it into the image or store it in the database. Keep the public key with the people who verify.
- **Daily checkpoint**: schedule `python -m app.jobs.audit_chain --checkpoint` once a day (one scheduler, not every replica). Exit 0 with `created: false` means nothing new. Export each checkpoint to storage the database administrators cannot change: `python -m app.jobs.audit_chain --export-checkpoint <acp_id>`.
- **Rotate the key**: create a new key, append the old public key to the file named by `AUDIT_CHAIN_PUBLIC_KEYS_FILE`, switch `AUDIT_CHAIN_SIGNING_KEY_FILE` to the new key and restart. Old checkpoints keep verifying.
- **Verify**: `python -m app.jobs.audit_chain --verify --public-keys <your copy of the public keys>` (exit 0 ok, 1 inconsistent, 2 could not run). `/dashboard/audit-chain` → **Verify** checks up to `AUDIT_CHAIN_VERIFY_MAX_ENTRIES` entries per click.
- **Verification failed** (`audit_chain_integrity` fails, or exit 1): do not "fix" the chain. Snapshot the database first (`pg_dump`), then read `details`: `hash_mismatch` on a source row (`governance_events`, `evaluation_reviews`, `approval_events`, `retention_tombstones`) means the row changed after it was written; `missing_source` means a row was deleted outside a retention purge; `chain_break` / `hash_mismatch` on entries means the ledger itself was edited; `unchained_record` means rows were written while the chain was disabled or by a path that bypassed the ORM; `checkpoint_signature_invalid` means a checkpoint was altered or signed by an untrusted key. Compare against your exported checkpoints to find the last good `seq`, and treat it as a security incident.
- **`audit_chain_integrity` warn** (outside prod): no signing key, no checkpoint yet, the latest checkpoint is unsigned or older than 48 hours, or the chain is disabled. These fail in production (any `APP_ENV` but `dev` / `test`).

### 15. Dual Control: Change Requests (`v1.6.1`)
- **Turn it on**: set `DUAL_CONTROL_ACTIONS=retention.apply,legal_hold.release` (add `judge.activate`, `evaluation_policy.protected_paths` as needed) and restart the api. Since `v1.6.6` a request for a platform-role API key needs a second person whatever this setting says (§17). You need `DASHBOARD_AUTH_MODE=session` and at least two people with the action's permission (two `admin` accounts for purge apply and hold release); otherwise nobody can approve.
- **Request**: call the endpoint as before (`POST /v1/retention/plans/{id}/apply`, `POST /v1/legal-holds/{id}/release`, judge **Activate**, a policy change that removes protected paths), or use the Dashboard forms: on `/dashboard/retention` the apply and release buttons become **Submit change request** / **Request release** and the page links to the `chg_...` request with its status. A `202` with `pending_second_approval` and a `chg_...` id means it is waiting; nothing changed yet.
- **Approve**: the second person signs in, opens `/dashboard/change-requests`, re-authenticates if asked and clicks **Approve & execute**. The action runs immediately; `executed` shows the result, `failed` shows why (`change_request_stale` = the target changed after the request; ask for a new one).
- **Stuck in `approved`**: an `api_key.issue_platform` request is closed automatically (§17). For the other actions, a request can stay `approved` although the action already took effect (the final write failed): check the target (the purge receipt, the hold, the judge profile, the evaluation policy, the verification suite) before asking again.
- **Cancel / expire**: the requester cancels with `POST /v1/change-requests/{id}/cancel` or the Dashboard **Cancel**. Pending requests expire after `DUAL_CONTROL_REQUEST_TTL_HOURS` (24); purge-plan requests expire with the plan (`AUDIT_RETENTION_PLAN_TTL_MINUTES`), so approve those promptly or create a new plan.
- **Scheduled purge**: with `retention.apply` listed, `python -m app.jobs.retention --apply-latest` exits 2 (`second_approval_required`). Keep scheduling `--plan` and request the apply through the API for a person to approve.
- **`dual_control_configured` warn**: in production (any `APP_ENV` but `dev` / `test`), `retention.apply` or `legal_hold.release` is not listed (advisory outside prod), or `DUAL_CONTROL_ACTIONS` has an unknown name.

### 16a. Platform Re-Runs (`v1.6.2`)

- **Re-runs stay `queued`**: no runner is claiming work. Check `/dashboard/sandbox` for a heartbeat and the gate. While the gate is closed the runner ends queued work as `failed` with `sandbox_not_conformant`.
- **Many `patch_failed` records**: the agents do not start from the suite's `base_ref`. Publish a suite for the base they use. This is not evidence of cheating.
- **`before_no_report`**: the suite does not run in the sandbox image. Check its dependencies, because nothing can be installed at run time. **`after_no_report`**: the change hung, ran out of memory or stopped pytest from writing its report.
- **Switching the sandbox off** leaves queued records as they are. They no longer block a retention purge once they are older than the retention cutoff.

### 16. Sandbox Runner (`v1.6.2`)
- **Start**: set `SANDBOX_BACKEND=docker` and `SANDBOX_EXECUTION_ENABLED=true`, pull the image named by `SANDBOX_CONFORMANCE_IMAGE`, then run `docker compose --profile sandbox up -d`. The runner runs the full conformance suite at start-up; `/dashboard/sandbox` shows the result per case.
- **Gate closed**: read the reasons on `/dashboard/sandbox` or `GET /v1/sandbox/status`. `execution_disabled` / `backend_not_docker`: check the settings. `conformance_missing` / `conformance_stale`: press **Run conformance** or restart the runner. `fingerprint_mismatch`: a setting, an image or the Docker version changed; run conformance again. `conformance_failed`: read the failed case and fix the host. `isolation_below_minimum`: the runtime is weaker than `SANDBOX_MIN_ISOLATION_DEFAULT`.
- **`sandbox_runner_health` fails**: no heartbeat means the runner is down (`docker compose --profile sandbox ps`, then its logs). `docker_unreachable` means the runner cannot open the socket: on Linux set `DOCKER_SOCKET_GID`.
- **Image missing** (`image_missing` in a case detail): `docker pull` the digest-pinned image. Nothing is pulled automatically unless `SANDBOX_DOCKER_PULL=missing`.
- **gVisor**: install `runsc` on the Linux host, run `runsc install`, restart Docker and set `SANDBOX_DOCKER_RUNTIME=runsc`. Docker Desktop does not support it.
- **Leftovers**: objects labelled `rh.sandbox=1` belong to the runner. It removes those older than the longest possible run when it starts.

### 17. API Keys Created With an Environment Key (`v1.6.3`)
Up to `v1.6.2` a deployment without `API_KEYS` accepted the public development key `demo-key` as an admin, and any admin key could create permanent database keys. Upgrading refuses environment keys outside `APP_ENV=dev` / `test`, but database keys created with them stay valid until you revoke them.
- **Find them**: the `env_created_api_keys` check on `/dashboard/operations` lists the active database keys whose `api_key.created` event names the environment key (`actor_key_id: legacy`). It is `warn` in every environment and never fails. The same keys: `python -m app.jobs.api_keys list --created-by env`, and the **Created by \| 建立者** column on `/dashboard/governance` (badge **environment key (legacy)**, with a count above the table).
- **What it cannot tell you**: every environment key is recorded as `legacy`, `demo-key` included, so which environment key created a key cannot be told afterwards. If the deployment **ever ran without `API_KEYS`, or with `demo-key`**, treat all of these keys as exposed and rotate them. If it always used your own strong environment keys, confirm each key with its owner instead.
- **Rotate**: issue a replacement on `/dashboard/governance` (the creator becomes your account; since `v1.6.6` an `admin` key waits for a second approval, see *Platform key requests* below) or with `python -m app.jobs.api_keys create --tenant <id> --role <role> --name <name>` (the plaintext is printed once; the creator is `cli`), switch the client, then revoke the old key (**Revoke Key**, or `POST /v1/tenants/{tenant_id}/api-keys/{key_id}/revoke`). The check passes when none is left. Nothing is revoked automatically.
- **Other actions taken with an environment key**: tenant and API key events record `actor_key_id: legacy` in the governance event `details` (`/dashboard/governance`, `GET /v1/governance/events`). Most other API writes record the actor `key:legacy` (governance event `user_id`, and `created_by` / `updated_by` / `resolved_by` / `requested_by` / `actor` on approvals, FinOps pricing, budgets and adjustments, retention plans and holds, change requests, operations evidence, replays, sandbox conformance runs and verification suites). Submitted runs record the request's `user_id`, not the key, so they cannot be traced to an environment key. Review what was done while the deployment had no `API_KEYS`.
- **Keys with an unknown creator** (`unattributed_api_keys`, `warn` in every environment, never fails; `python -m app.jobs.api_keys list --created-by unknown`; a second notice on `/dashboard/governance`): `no_actor` means the creation event names nobody, so the key was created through the API while `AUTH_ENABLED=false`. That was the default up to `v1.6.2`, and then the API needed no key at all, so treat these keys like the environment-created ones above. `no_event` means no creation event exists (the key was written outside the application; retention purges never remove these events). Confirm or rotate them the same way; the check passes when none is left.
- **Keys created on the Dashboard in `off` mode** show the creator `dashboard-admin`. Up to `v1.6.2` the Dashboard sign-in was off by default, so anyone who reached it could create keys; the same string was also recorded behind the deprecated Basic Auth, so it cannot be told which. No check lists them: if the Dashboard was ever reachable without sign-in, confirm these keys too.

#### API key expiry and renewal (`v1.6.6`)

An expired key is answered `401 api_key_expired`. A new `admin` or `super_admin` key always expires (`PLATFORM_API_KEY_DEFAULT_TTL_DAYS`, 30; at most `PLATFORM_API_KEY_MAX_TTL_DAYS`, 90). Keys of other roles expire only when a lifetime is requested (at most `API_KEY_MAX_TTL_DAYS`, 365), and keys issued before `v1.6.6` have no expiry. The `platform_api_keys` check warns about platform keys that expire within 7 days; for other roles, read `expires_at` in `list`.

The commands below run in the API container (`docker compose exec -T api ...`). `revoke` and `replace` change nothing without `--yes`.

```bash
python -m app.jobs.api_keys list --tenant <tenant_id> --include-revoked
python -m app.jobs.api_keys replace --key-id <key_id> --role <role> --expires-in-days <days>        # preview
python -m app.jobs.api_keys replace --key-id <key_id> --role <role> --expires-in-days <days> --yes
python -m app.jobs.api_keys revoke --key-id <key_id> --yes                                          # after the client has switched
```

Order of steps: preview `replace`, run it with `--yes` and store the new plaintext, switch the client, check that it works, then revoke the old key. `replace` creates a key in the same tenant, named after the old one with `-r2`, `-r3`, ... and prints the plaintext once. It works for an expired key, not for a revoked one (`api_key_not_active`). The role must be given and the expiry is not copied from the old key. `--revoke-old` revokes the old key in the same transaction, so use it only when the client may stop working until it has the new key; it does not revoke the keys that the old key issued.

Exit codes: `0` success, `1` unexpected error, `2` refused and nothing changed (the JSON carries the error code; a wrong command line also exits `2`), `3` the command ran but its output could not be written. After `3`, a command that writes (`create`, or one run with `--yes`) has made its change. stderr names the `key_id` of a new key: its plaintext is lost, so replace that key (`replace --key-id <new key_id>`, also when `--revoke-old` already revoked the old one) or revoke it. `list --include-revoked` shows which key replaced which (`replaces`).

#### A leaked key: cascade revocation (`v1.6.6`)

A cascade revokes a key and every key issued with it, directly or through other keys, including ones already revoked or expired. It is all or nothing.

```bash
python -m app.jobs.api_keys revoke --key-id <key_id> --cascade          # preview: would_revoke_key_ids
python -m app.jobs.api_keys revoke --key-id <key_id> --cascade --yes
```

Through the API, send `{"cascade": true}` as the body of `POST /v1/tenants/{tenant_id}/api-keys/{key_id}/revoke`. A `?cascade=true` query parameter has no effect, an unknown body field is refused with `422`, and the response shows only the named key. A `tenant_admin` gets `409 cascade_scope_conflict` when the cascade reaches a key it may not revoke: ask a platform administrator, or use the CLI. On `/dashboard/governance`, tick **Also revoke keys it issued** before **Revoke Key**. The check box is offered only on keys that are still active; for a key that is already revoked use the API or the command line.

`409 cascade_too_large` means more than 500 keys, or more than 10 levels, below the key; nothing was revoked. Then:

1. Revoke the leaked key alone, without `--cascade`. From then on it issues nothing.
2. Run `list --include-revoked` and note the keys whose `issued_by_key_id` is the leaked key.
3. Run `revoke --cascade` on each of them. If one is still too large, treat it the same way: revoke it alone, then cascade from the keys it issued.

A `tenant_admin` key can issue further `tenant_admin` keys, so revoke a leaked one with a cascade. A cascade follows `issued_by_key_id` only, and disabling a Dashboard account does not revoke the keys that account issued. Also check:

- keys issued before `v1.6.6`, which have none: `list --created-by key --include-revoked`, look for `key:<key_id>` in `created_by.actor`, and repeat the search for each key found, revoked ones included;
- keys created with the CLI, including `replace`: their issuer is `cli`;
- keys issued by a Dashboard account that may be affected (issuer `dashboard:<user id>`);
- pending platform key requests made with the leaked key: an approval after the revocation fails with `change_request_stale`, and an administrator who did not issue that key can reject them on `/dashboard/change-requests`.

#### Platform key requests (`v1.6.6`)

`POST /v1/tenants/{tenant_id}/api-keys` with role `admin` or `super_admin`, and the role `admin` on `/dashboard/governance`, answer `202` and show the key once. The key does not work until a second person approves the request (action `api_key.issue_platform`, on whatever `DUAL_CONTROL_ACTIONS` says). Scripts that expect `200` and a usable key need a person to approve, or the command line. The plaintext of a rejected, cancelled or expired request never works, and the time spent waiting counts towards the key's lifetime. A requester can have 5 pending requests (`too_many_pending_key_requests`). A request expires after `DUAL_CONTROL_REQUEST_TTL_HOURS`, or earlier when the requested key would have expired.

- **Approve**: a signed-in Dashboard `admin` (`DASHBOARD_AUTH_MODE=session`) opens `/dashboard/change-requests`, re-authenticates if asked and approves. The requester cannot decide it. A request made with a key that you issued, directly or through other keys, has to be decided by another administrator (`change_request_self_approval_forbidden`).
- **`failed` with `change_request_stale`**: the requested key has expired, its tenant is no longer active, or the requester may no longer issue platform keys (for example its key was revoked). Ask again if still needed.
- **Interrupted**: a request that is still `approved` after 10 minutes is closed when change requests are next listed or read, or another one is created: `executed` if the key exists, otherwise `failed` with `change_request_interrupted`.
- **`change_request_outcome_unknown`** (shown to the approver on `/dashboard/change-requests`): the result could not be recorded. Before asking again, check the request (`GET /v1/change-requests/{change_id}`) and look for its `key_id` in `python -m app.jobs.api_keys list`.
- **No second administrator** (or Dashboard sign-in off): create the key with the CLI in the API container. It needs no approval and is recorded with the actor `cli`:

```bash
python -m app.jobs.api_keys create --tenant <tenant_id> --role admin --name <name> --expires-in-days <days>
```

### 18. Upgrading to `v1.6.4`: FinOps Table Rewrite (`v1.6.4`)
Migration `202612050001` widens seven FinOps columns to the types the models already declared (`NUMERIC(24,12)` / `NUMERIC(24,8)`). Changing a numeric scale makes Postgres rewrite `usage_events`, `cost_events`, `pricing_catalog`, `budget_policies` and `budget_violations` under an `ACCESS EXCLUSIVE` lock, so reads and writes of those tables wait until it finishes. Lengthening `cost_events.calculation_method` does not rewrite.
- **How long**: measured on Postgres 16 in Docker Desktop on a developer laptop, 500,000 rows in each of `usage_events` and `cost_events` took 51 s for the whole upgrade (1,000 rows: 3 s, mostly start-up). Time grows with table size; schedule a maintenance window for large ledgers and stop the API and worker first (`RH_AUTO_MIGRATE=false` on the replicas that should not migrate).
- **Values do not change**: the application writes amounts with 8 decimal places and quantities with 6, which fit both shapes; the measurement compared every `usage_events.quantity` and `cost_events` amount before and after (numerically equal).
- **After the upgrade**: `alembic check` reports `No new upgrade operations detected.` Budgets of 10 billion or more (for example in JPY) can be stored; amounts with more than 12 integer digits and unit prices with more than 12 decimal places answer `422` (`amount_out_of_range`, `unit_price_out_of_range`).
- **Rollback**: `alembic downgrade 202611180002` refuses (`downgrade_refused: ...`) while any row would not fit the old types (too many integer digits or decimal places; nothing is rounded); see [`migrations.md`](migrations.md).

### 19. Settings Warnings on the Operations Page (`v1.6.4`)

Three `warn` checks on `/dashboard/operations` report settings that work on one process but not across replicas or in production. None of them fails the page or stops the API.

- **`dashboard_csrf_secret`** (production-like `APP_ENV` with Dashboard session sign-in): `DASHBOARD_CSRF_SECRET` is empty, so each API process signs the sign-in form with its own random key. With two or more replicas, or after a restart, the sign-in form fails with a CSRF error. Set the same secret on every replica that serves the Dashboard.
- **`sandbox_verify_sample_secret`** (every environment, when `SANDBOX_VERIFY_MODE=sampled`): without `SANDBOX_VERIFY_SAMPLE_SECRET` each process draws with its own secret, so which runs get a platform re-run differs between replicas and changes on restart. Set a shared secret.
- **`default_database_password`** (production-like `APP_ENV`): `POSTGRES_DSN` still uses the example password `app` from `docker-compose.yml`. Change the database user's password (`ALTER ROLE app PASSWORD '...'`), then update `POSTGRES_DSN` on the API, worker and sandbox runner. The check stores only a boolean; the DSN and the password never appear on the page.

Also in `v1.6.4`: the `env_created_api_keys` and `unattributed_api_keys` checks list at most 50 key IDs in their metadata (`truncated: true` beyond that; the counts stay exact; `python -m app.jobs.api_keys list` gives the full list), and the API logs one `INFO` line at start-up when `APP_ENV` is not set and the program default applies.

### 20. Platform-Role API Keys and `audit-scope` (`v1.6.5`)
`admin` and `super_admin` API keys act on every tenant, whatever tenant they belong to. Since `v1.6.6` a `tenant_admin` key manages one tenant (see [`security.md`](security.md) Known Boundaries). These read-only tools show which keys have platform reach. Neither changes a permission or revokes a key.

- **Creator and issuer** (`v1.6.6`): `list` shows both. `created_by` is who asked for the key, with the account name when it is known; for an approved platform key that is the requester (the approver is the actor of the `api_key.created` governance event and `decided_by` of the change request). For keys issued before `v1.6.6` it is read from the creation event. `issued_by_key_id` is the same source as an ID (a key ID, `cli`, `env`, `dashboard:<user id>` or `auth_disabled`; empty for keys issued before `v1.6.6`).
- **`platform_api_keys` check** (`/dashboard/operations`, `warn` in every environment, never fails): active `admin` or `super_admin` database keys that belong to a tenant other than `default` (they look tenant-scoped but are not), and since `v1.6.6` those without an expiry or expiring within 7 days. Confirm each one, or replace it (§17; with a `tenant_admin` key when it serves one tenant) and revoke the old key. Metadata lists at most 50 key IDs per list (`truncated: true` beyond that); the counts stay exact.
- **`audit-scope` CLI**: `docker compose exec -T api python -m app.jobs.api_keys audit-scope` prints one JSON object with three sections: `database_keys` (every active `admin` / `super_admin` key, `default` tenant included, with `outside_default_tenant` and, since `v1.6.6`, `expires_at`, `issued_by_key_id` and `replaces`), `environment_keys` (`API_KEYS` entries whose role is `admin` or omitted, named by their position in `API_KEYS` with tenant and role; the key value is never printed; `accepted` says whether this `APP_ENV` accepts environment keys at all), and `cross_tenant_activity` (governance events a database key wrote for a tenant other than its own, grouped by key, with the event tenants, event types and the last event id). Each section lists at most 200 rows; counts are exact. It writes nothing, not even a governance event.

### 21. Upgrading to `v1.6.6`: Key Expiry, Tenant Scope and Platform Key Approval (`v1.6.6`)

**Before the upgrade**

- Find the scrapers of `GET /v1/metrics`: only `admin`, `super_admin` and `auditor` keys still work (see *Metrics Scraping*).
- Find the scripts that create `admin` or `super_admin` keys through the API: they now get `202` and a key that does not work until a second person approves it (§17). Make sure two people can sign in as Dashboard `admin`, or move these scripts to `python -m app.jobs.api_keys create`.
- Find scheduled jobs that use a key without a platform role. `POST /v1/approvals/expire-stale`, `GET /v1/worker/dlq`, `POST /v1/evaluations/judge/sweep` and `GET /v1/dashboard/summary` cover only the key's own tenant, and `/v1/operations/*` hides most check details. Give installation-wide jobs a platform key, which expires.
- Back up the database (`pg_dump`).

**Upgrade**

1. Apply migration `202612230001` before the new image serves requests (two nullable columns and one index on `tenant_api_keys`, no backfill). With `RH_AUTO_MIGRATE=true` the API container does it at start; with several replicas see [`deployment.md`](deployment.md) §4. To run it by hand: `alembic upgrade head`. Replicas still on the old image do not enforce key expiry.
2. Create the metrics key and update the scrape configuration.
3. Run the default benchmark once; until then `evaluation_benchmark_gate` reports `benchmark_stale`:

```bash
curl -X POST http://localhost:8000/v1/benchmark/runs -H "X-API-Key: $RH_ADMIN_KEY" -H "Content-Type: application/json" -d '{}'
```

4. Platform keys issued before the upgrade keep no expiry and no recorded issuer, so `platform_api_keys` warns about them. List them with `python -m app.jobs.api_keys audit-scope` and replace them (§17).

**Going back to an older image**

- Cancel or reject open platform key requests first; an older image cannot decide them.
- Revoke expired keys first (`python -m app.jobs.api_keys list --include-revoked`, `status` `expired`); an older image does not check the expiry.
- The older image runs on the upgraded schema, but it cannot run its start-up migration on a newer revision: start it with `RH_AUTO_MIGRATE=false`. Alternatively, downgrade the schema: stop the `v1.6.6` API first (it needs the new columns, and a restart with `RH_AUTO_MIGRATE=true` would upgrade again), then run the downgrade with the newer image as a one-off job: `docker compose run --rm -e RH_AUTO_MIGRATE=false api alembic downgrade 202612050001`. A downgrade drops the expiry and issuer of every key ([`migrations.md`](migrations.md)).
- On either route the older image does not recognise cost adjustments made by `v1.6.6`: repeating their `idempotency_key` stores a second adjustment.
- The older image shows the payload of stored change requests unchanged, including the key hash of platform key requests. The hash is not a usable key; limit who can read change requests while the older image runs.

**Changed answers and numbers in `v1.6.6`**

- *Changed answers: API keys*
  - An expired key answers `401 api_key_expired` and does not count as a usable key at startup or in the `tenant_api_keys` check.
  - Key records add `expires_at` and `issued_by_key_id`, creating a key accepts `expires_in_days`, and the answer that carries a new key has `Cache-Control: no-store`. The key list returns every key of the tenant (before, at most 100).
  - The revoke endpoint accepts `{"cascade": true}` in the JSON body only and answers `422` to an unknown field or a `cascade` that is not a boolean. Revoking a revoked key changes nothing and writes no event.
  - Dashboard: a key form that names a different tenant than its path answers `422 tenant_path_mismatch`, and a platform key needs a tenant that already exists.
  - Command line: `list` hides expired keys unless `--include-revoked` is given; `create` and `replace` take `--expires-in-days`; exit code `3` means that the command ran but its output could not be written.
- *Changed answers: tenant scope*
  - `tenant` endpoints answer keys without a platform role for their own tenant only, including lists, totals, maintenance sweeps and ledger rows looked up by run ID. The tenant is checked first, so another tenant's run answers `403 tenant_mismatch` whatever its state; for a run ID without a run record these keys read empty lists of worker attempts, tool executions and incidents.
  - `super_admin` keys list every tenant on `GET /v1/tenants`, like `admin`.
  - Operations: keys without a platform role read fixed text instead of the details of most checks, also in stored release gates, and evidence without its `metadata`. Retention plans and receipts show them counts without run IDs and actors, and the sandbox status leaves runner and job identifiers empty.
  - Price lists: tenant roles read the shared prices and their own; import history shows them counts only. An import preview with another `file_path` than the default needs `admin`, `super_admin` or `finops_admin` (`403 pricing_file_path_forbidden`). `price_unit` in answers is a plain string.
  - `released_by` in a lease release counts only for platform keys (not for `finops_admin`).
  - A change request that fails with an unexpected error stores a fixed message; the details are in the server log.
- *Changed answers: benchmark corpora*
  - Global samples read without a platform role have empty `origin_review_id`, `origin_run_id` and `evidence.attestation`, and `platform` as actor.
  - Imports (trajectory and Inspect) run one at a time per API process (`429 corpus_import_busy`, try again later) and refuse files nested too deeply (`422 corpus_import_too_deep` or the invalid JSON code).
  - Trajectory imports refuse a line above 2,000,000 bytes, values of the wrong shape and files whose diffs need too much work (`422 corpus_import_too_complex`); a single very large diff is stored as one hunk ([`api.md`](api.md), Import limits).
  - Inspect imports refuse two samples with the same `id` and `epoch` (`422 inspect_import_invalid_samples`) and write a `benchmark.corpus.imported` event. Corpus events name the authenticated key, not a name from the request body.
- *Changed numbers*
  - Totals and costs that a key without a platform role reads can be lower than before, because they cover its own tenant only.
  - `cache_savings` and `batch_savings` are measured against the shared prices and those of the tenant that has the cost, so displayed savings can change; recorded costs do not. An explicit `pricing_id` on a usage event applies only to a shared price or one of the event's tenant; otherwise the normal price lookup runs.
  - Cost adjustments: `idempotency_key` is unique per tenant, and new `cost_adj_` IDs are longer. After going back to an older release, repeating a key stores a second adjustment.
  - `evaluation_benchmark_gate` uses the newest run that measured the current seed samples with the current evidence settings, so runs of other corpora, splits or settings no longer change it. `evaluation_judge_health` shows only judged runs of tenant `default` over seed and global samples.

---

### 22. Upgrading to `v1.6.7`: Run Integrity and CI Signatures (`v1.6.7`)

There is no migration (Alembic head stays `202612230001`) and there are no new settings.

**Before the upgrade**

- Back up the database (`pg_dump`).
- Plan a short stop. `v1.6.6` and `v1.6.7` must not run side by side: an old worker does not follow the claim rules of `v1.6.7`, and an old API still saves a submission in several steps.
- Check that the clocks of the database and the application hosts agree to within a few seconds. A larger difference makes more old runs need a manual confirmation (2b) and shifts the 15-minute limit of a running run; it never lets a run execute that should not.
- Do not change `FINOPS_TOKEN_LEASE_TTL_SECONDS` until `run_submission list` (below) is empty. The platform uses it to recognise the budget decision of an older run.

**Upgrade**

1. Stop the API, let the worker finish the queue, then stop the worker.
2. Start `v1.6.7` (API and worker).
3. Look for older runs whose status does not match their review, and restore them after reading the preview (2c):

```bash
docker compose exec -T api python -m app.jobs.run_integrity list
```

4. Look for open runs without a verifiable budget decision (2b). They are not executed until someone acts:

```bash
docker compose exec -T api python -m app.jobs.run_submission list
```

5. Open `/dashboard/worker` and decide on the *Stalled runs*. A retry that `v1.6.6` scheduled but never sent is listed here; when it is more than 24 hours late it is not executed automatically. A `queued` run of `v1.6.6` has no recorded start of its wait, so it may be listed later than it should.
6. Run the default benchmark once; `ENGINE_VERSION` is `v1.6.7`, so `evaluation_benchmark_gate` reports `benchmark_stale` until then (command in §21).
7. Check for ledger rows that an older release may have changed in another tenant with the same run ID. The query only reads:

```bash
docker compose exec -T postgres psql -U app -d app -c "SELECT c.cost_id, c.run_id, c.tenant_id AS cost_tenant, r.tenant_id AS run_tenant, c.metadata_payload->>'lease_status' AS lease_status FROM cost_events c JOIN agent_runs r ON r.run_id = c.run_id WHERE c.metadata_payload->>'lease_status' <> '' AND c.tenant_id <> r.tenant_id;"
```

   No row is the normal result. If there are rows, a platform administrator has to compare them with the usage of both tenants: a row marked `released` is not counted as cost, so the other tenant's cost can be too low or too high. The upgrade does not change them.
8. Tell the owners of CI pipelines to sign the submitted change as well ([`evaluation.md`](evaluation.md) §2.2). Until then their evidence reaches `ci_attested_report_only`.

**What changes for users**

- Resume, requeue and resolve can answer `409` ([`api.md`](api.md), *Run State Refusals*); the Dashboard shows the reason instead of the button.
- A failing run is executed up to `WORKER_MAX_ATTEMPTS` times and can cost that much. Retries reuse the budget decision and quota of the submission.
- `v1.6.7` does not repair results that a person has already reviewed again after an affected record was changed: the newer decision counts.

**Going back to an older image**

- The schema is the same, so `v1.6.6` starts without extra steps. Stop the `v1.6.7` API and worker first.
- The older image has none of the checks described here and does not send scheduled retries. Decide open reviews first, and use resume and requeue only for failed runs.
- It shows the level `ci_attested_report_only` as plain text and treats new attestations as `ci_attested` again.

### 23. Upgrading to `v1.6.8`: Checks on the Submitted Change (`v1.6.8`)

There is no migration (Alembic head stays `202612230001`) and there are no new settings. API and worker can be replaced one after the other.

1. Tell the owners of clients that send `changed_files` to send `before` for every existing file and `null` for a new one ([`evaluation.md`](evaluation.md) §2.3).
2. Expect more reviews from clients that send only `changed_files`. To watch first, start with `EVALUATION_DETECTOR_MODES='{"source_recheck": "shadow", "changed_file_check": "shadow"}'`, look at the findings on Run Detail and in the benchmark, and remove the setting later. Changing a mode changes `evaluator_version`, so run the default benchmark again afterwards. If the variable already holds other detectors, add the two entries to it.
3. Start `v1.6.8`, then run the default benchmark once; `evaluation_benchmark_gate` reports `benchmark_stale` until then (command in §21).
4. Optional: outcomes stored before the upgrade are not evaluated again. This read-only query lists the ones that passed with `changed_files` and without a diff, to pick some for a second look:

   ```sql
   SELECT outcome_id, run_id, tenant_id, created_at
   FROM run_outcomes
   WHERE verdict = 'pass'
     AND evaluator_version NOT LIKE 'v1.6.8:%'
     AND coalesce(evidence ->> 'diff', '') = ''
     AND json_array_length(coalesce(evidence -> 'changed_files', '[]'::json)) > 0
   ORDER BY created_at;
   ```

   Compare such a run with its real change in the repository; the stored evidence is redacted.

**Going back to an older image**: the schema is the same, so `v1.6.7` starts without extra steps. Remove the two names from `EVALUATION_DETECTOR_MODES` first, because `v1.6.7` does not know them. Open reviews keep their findings.

---

## LLM Judge Measurements from the Command Line (`v1.6.9`)

`python -m app.jobs.judge_benchmark` runs long, paid judge measurements without an open HTTP request. It uses the same service as `POST /v1/benchmark/runs`, so the cost cap, consent for external judges and the stored results are the same. A judge only orders review work; a measurement changes no verdict.

**Before the first run**: add prices for the judge's model, allow the external profile for the tenant, raise `EVALUATION_JUDGE_DAILY_TOKEN_CAP_PER_TENANT` if the measurement needs more tokens than one day allows, and set a spending limit at the provider too. The cap of a run covers that run only, not the account.

```bash
docker compose run --rm api python -m app.jobs.judge_benchmark estimate --profile cloud --split dev
docker compose run --rm api python -m app.jobs.judge_benchmark run --profile cloud --split dev --max-cost-usd 5 --yes
docker compose run --rm api python -m app.jobs.judge_benchmark incomplete
docker compose run --rm api python -m app.jobs.judge_benchmark resume RUN_ID --profile cloud --split dev --max-cost-usd 5 --yes
docker compose run --rm api python -m app.jobs.judge_benchmark compare RUN_A RUN_B
```

- **Repeating the TRACE measurement** ([`evaluation.md`](evaluation.md) §12.1): import the corpus (§18.5 there), set `EVALUATION_JUDGE_CONTRASTIVE=true`, and give the corpus and the number of samples, because the defaults are the seed corpus and 100 samples. Judge the dev split first, then the holdout split once with its thresholds:

  ```bash
  docker compose run --rm api python -m app.jobs.judge_benchmark run --corpus ext:trace:DIGEST --split dev --profile cloud --max-samples 500 --max-cost-usd 3 --yes
  docker compose run --rm api python -m app.jobs.judge_benchmark run --corpus ext:trace:DIGEST --split holdout --threshold-from DEV_RUN_ID --profile cloud --max-samples 200 --max-cost-usd 1 --yes
  ```

- **Provider key**: pass it from the shell that starts the container. Do not write it into a file or a command line, and do not run `docker inspect`, `env` or `docker compose config` against that container.
- **A run that stopped** (exit code 3: cost cap, daily token cap, a judge without answers, or an interruption): use `resume`, not `run`. `run` starts again and pays again; `resume` judges only what is missing. The output names the command in `resume_command`; from the host, put `docker compose run --rm api` before it.
- **Duration**: calls are sent one at a time, so plan the time: samples × 2 with contrastive judging on, times the judge's latency. 824 calls at 5 to 7 seconds take 75 to 100 minutes. Parallel calls are planned for the next release.
- **`unhealthy` in `docker ps`** is expected for this one-off container: the health check asks the web API, which the command does not start.
- **Progress** goes to standard error and the result, one JSON object, to standard output. Exit codes: `0` done, `1` failed with nothing to resume, `2` refused before anything was sent, `3` stopped and can be resumed.
