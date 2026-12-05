# REST API Specification

> **API Version**: `v1.6.4`
> **Base Path**: `/v1`  
> **Interactive Documentation**: `http://localhost:8000/docs` (Swagger UI) or `http://localhost:8000/redoc` (ReDoc)

All REST API endpoints are exposed under the `/v1` route prefix. The service returns and accepts JSON payloads formatted in UTF-8.

---

## Authentication & Headers

- **`X-API-Key`**: API key header. Since `v1.6.3` `AUTH_ENABLED` defaults to `true` and there is no built-in key: until a database key exists (Dashboard or `python -m app.jobs.api_keys create`), every `/v1` call except `/v1/healthz` and `/v1/readyz` answers 401. A missing header answers 401 `auth_required`; a wrong or revoked key, and an environment key (`API_KEYS`) when `APP_ENV` is not `dev` or `test`, answer the same 401 `invalid_api_key`, so a client cannot tell a refused environment key from a wrong one. A database key of an inactive tenant answers 403 `tenant_inactive`. `AUTH_ENABLED=false` is accepted only in `dev` / `test`; elsewhere the API does not start. Maps the request to an authorized tenant and RBAC role (`viewer`, `operator`, `admin`, `super_admin`, `finops_admin`, `reviewer`, `tenant_admin`, `end_user`, and since `v1.6.1` the read-only `auditor`, which is accepted wherever `viewer` is and never on write endpoints). Since `v1.6.4` the API, the CLI and the Dashboard accept the same roles (`app.services.auth.API_KEY_ROLES`; the Dashboard cannot issue `super_admin`), an unknown role answers `422 invalid_role`, and every `/v1` endpoint declares its roles except the probes, `GET /v1/runs`, `GET /v1/runs/{run_id}` and the legal hold writes (role checked in the retention service); a contract test keeps that list exact.
- **`X-Trace-Id`**: Distributed trace identifier. If provided in the request header, it is echoed unchanged and bound to the execution plan and audit events; otherwise the server returns `trace_<32 hex>`, the W3C trace id with a prefix.
- **`traceparent` / `tracestate`** (`v1.6.0`): W3C Trace Context. A valid incoming `traceparent` is continued; every response carries `traceparent`. See [`observability.md`](observability.md).

---

## Endpoint Catalog

### System & Health

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/healthz` | Process liveness health check | Public |
| `GET` | `/v1/readyz` | PostgreSQL connection readiness check | Public |
| `GET` | `/v1/metrics` | Prometheus metrics scrape endpoint | Public / Authenticated |

### Agent Request Submission

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `POST` | `/v1/agent/submit` | Ingests agent task; returns compact decision summary | `operator`, `admin` |
| `POST` | `/v1/agent/submit-with-details` | Ingests agent task; returns full policy, risk, plan, and evaluation details | `operator`, `admin` |

#### Submit Request Payload Example
```json
{
  "tenant_id": "default",
  "user_id": "user-101",
  "task_type": "code_fix",
  "prompt": "Fix payment retry logic without modifying core business rules.",
  "goal": "Generate a verified patch",
  "allowed_tools": ["read_repo", "write_patch", "run_tests"],
  "constraints": {
    "no_external_network": true,
    "requires_human_approval": false,
    "max_tool_calls": 8
  }
}
```

---

### Runs & Execution Inspection

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/runs` | Queries historical runs (supports `tenant_id`, `status`, `limit`) | any valid key, own tenant only (`end_user` keys check the runs they submitted; exempt from the role contract test, `v1.6.4`) |
| `GET` | `/v1/runs/{run_id}` | Retrieves details for a specific run | any valid key, own tenant only |
| `GET` | `/v1/runs/{run_id}/execution-plan` | Retrieves the pre-execution plan and tool registry snapshots | `viewer`, `operator`, `admin` |
| `GET` | `/v1/runs/{run_id}/trace` | Queries execution timeline, step audits, and trace metadata | `viewer`, `operator`, `admin` |
| `GET` | `/v1/runs/{run_id}/replay-bundle` | Exports a self-contained, reproducible replay bundle for offline audit | `viewer`, `operator`, `admin` |
| `GET` | `/v1/runs/{run_id}/checkpoints` | Lists submit/resume checkpoints associated with the run | `viewer`, `operator`, `admin` |
| `POST` | `/v1/runs/{run_id}/resume` | Creates a resume checkpoint and re-publishes the run to Kafka queue | `operator`, `admin` |
| `POST` | `/v1/runs/{run_id}/replay` | Triggers a dry-run replay attempt without external side-effects. `v1.6.2`: `sandbox_rerun: true` also re-runs the tests in the sandbox (see below) | `operator`, `admin` |

**Sandbox re-run on replay** (`v1.6.2`): send `{"mode": "dry_run", "sandbox_rerun": true}`. The field is accepted by the API but is not listed in the generated OpenAPI schema, which keeps the published `v1.5.12` contract of this endpoint unchanged. The replay creates a platform re-run with `trigger: "replay"`: the attempt is `queued` with `result_payload.verification_id` and ends as `completed` (or `failed` when the re-run failed). A re-run held back by the daily cap completes the attempt at once with `result_payload.verification_status: "skipped"` and its `skip_reason`. Only the platform's tests run again: agent tool calls are not repeated (`limitations.automatic_external_execution: false`), nothing is dispatched or published, and no token lease is touched. `409 sandbox_rerun_unavailable` when the execution gate is closed, or the run has no bound suite or no outcome.

Since `v1.6.0`, `GET /v1/runs/{run_id}` and its sub-resources (`trace`, `replay-bundle`, `execution-plan`, `checkpoints`, `worker-attempts`, `tool-executions`, `incidents`, `outcome(s)`, `resume`, `replay`, DLQ `requeue` / `resolve`) answer **`410`** for a run removed by a retention purge:

```json
{"error": {"code": "run_purged", "message": "This run was removed by the audit retention policy."},
 "tombstone": {"tombstone_id": "tomb_...", "run_id": "...", "tenant_id": "...", "purge_id": "purge_...", "purged_at": "...", "run_created_at": "...", "final_status": "completed", "record_counts": {"agent_runs": 1}, "content_digest": "<sha256>", "policy_version": "v1.6.0"}}
```

The tombstone is tenant-scoped like the run (another tenant's key gets `403 tenant_mismatch`). An id that never existed still returns `404`. The FinOps ledger endpoints of a purged run keep working.

---

### Human Approval Queue

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/approvals` | Queries runs currently in `awaiting_approval` status | `viewer`, `operator`, `admin` |
| `POST` | `/v1/approvals/{run_id}/decision` | Submits human review decision (`approve_once`, `deny`, `request_changes`) | `operator`, `admin` |
| `POST` | `/v1/approvals/expire-stale` | Sweeps pending approvals past TTL (`expires_at <= now`) to `expired` / `denied` | `operator`, `admin` |

#### Approval Decision Payload Example
```json
{
  "decision": "approve_once",
  "reviewer": "alice@company.com",
  "reason": "Verified that database migration script has passed manual staging review."
}
```

---

### Control Plane & Registry

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/control-plane/workflows` | Lists available workflow definitions | `viewer`, `operator`, `admin` |
| `POST` | `/v1/control-plane/workflows` | Creates or updates workflow definition | `admin` |
| `GET` | `/v1/control-plane/tools` | Lists registered tools, parameters, and risk classifications | `viewer`, `operator`, `admin` |
| `POST` | `/v1/control-plane/tools` | Registers or modifies a tool definition | `admin` |
| `GET` | `/v1/control-plane/breakers` | Lists tool circuit breaker states (`open`/`closed`) and recent failure counts | `viewer`, `operator`, `admin` |
| `POST` | `/v1/control-plane/tools/{tool_name}/breaker/open` | Manually trips a tool circuit breaker to `open` | `operator`, `admin` |
| `POST` | `/v1/control-plane/tools/{tool_name}/breaker/close` | Resets a tool circuit breaker to `closed` and clears failure counters | `operator`, `admin` |

---

### Agent FinOps Core & Cost Ledger

Since `v1.6.5` every decimal in FinOps responses is a plain string without trailing zeros (`"1234.56789012"`, `"0"`; up to `v1.6.4` the database scale was kept, for example `"1234.567890120000"`). The values are numerically unchanged; compare them as decimals, not as strings. See [`finops_core.md`](finops_core.md) § Calculation Precision and JSON Decimals.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/pricing` | Lists active model pricing catalog entries | `viewer`, `operator`, `admin` |
| `POST` | `/v1/pricing` | Creates pricing catalog item | `admin`, `finops_admin` |
| `PATCH` | `/v1/pricing/{pricing_id}` | Updates existing pricing catalog entry | `admin`, `finops_admin` |
| `DELETE` | `/v1/pricing/{pricing_id}` | Soft-deletes / supersedes pricing entry | `admin`, `finops_admin` |
| `POST` | `/v1/usage-events` | Ingests a usage event and generates immutable cost event | `operator`, `admin` |
| `GET` | `/v1/usage-events/runs/{run_id}` | Retrieves usage event ledger for a run | `viewer`, `operator`, `admin` |
| `GET` | `/v1/cost/runs/{run_id}` | Queries estimated, actual, settled, FX, tax, adjustment, and token lease summary for a run | `viewer`, `operator`, `admin` |
| `GET` | `/v1/cost/tenants/{tenant_id}` | Queries tenant settled cost totals, tax/billed/reconciled totals, burn-rate forecast, active token leases, cost center & currency breakdowns, top models, and savings (supports `project_id`, `cost_center`) | `viewer`, `operator`, `admin` |
| `GET` | `/v1/cost/tenants/{tenant_id}/forecast` | Computes hourly/daily burn rate, projected period-end cost, and time-to-exhaustion warnings (`window_hours`, `project_id`) | `viewer`, `operator`, `admin`, `finops_admin` |
| `GET` | `/v1/cost/tenants/{tenant_id}/leases` | Lists Dynamic Token Broker leases for a tenant (`active_only=true|false`) | `viewer`, `operator`, `admin`, `finops_admin` |
| `POST` | `/v1/cost/leases/{run_id}/release` | Manually releases an active token budget lease for a run (`status="released"`) | `operator`, `admin`, `finops_admin` |
| `GET` | `/v1/cost/tenants/{tenant_id}/export` | Exports tenant cost ledger as JSON or RFC 4180 CSV (`format=json|csv`, `settled_only`, `project_id`, `cost_center`, `reconciled`) | `viewer`, `operator`, `admin`, `finops_admin` |
| `POST` | `/v1/cost/adjustments` | Creates a manual reconciliation adjustment (`cost_type="adjustment"`, `cost_adj_...`) with optional `invoice_id` and `mark_run_reconciled` | `admin`, `finops_admin` |
| `GET` | `/v1/budgets` | Lists budget policies and limit thresholds (`scope_type`, `scope_id`, `active_only`) | `viewer`, `operator`, `admin` |
| `POST` | `/v1/budgets` | Configures new budget policy or supersedes existing policy (`supersede_existing`) | `admin`, `finops_admin` |
| `GET` | `/v1/budgets/{budget_id}` | Retrieves details for a specific budget policy | `viewer`, `operator`, `admin` |
| `POST` | `/v1/budgets/{budget_id}/disable` | Soft-disables an active budget policy | `admin`, `finops_admin` |
| `GET` | `/v1/budget-violations` | Queries budget overrun violations (`tenant_id`, `run_id`, `status`, `severity`) | `viewer`, `operator`, `admin` |
| `GET` | `/v1/budget-violations/{violation_id}` | Retrieves details for a specific budget violation | `viewer`, `operator`, `admin` |
| `POST` | `/v1/budget-violations/{violation_id}/acknowledge` | Transitions a budget violation to `acknowledged` | `reviewer`, `admin`, `finops_admin` |
| `POST` | `/v1/budget-violations/{violation_id}/resolve` | Transitions a budget violation to `resolved` or `ignored` | `reviewer`, `admin`, `finops_admin` |

---

### Tenant Governance & Administration

Since `v1.6.5` these endpoints and the incident endpoints are served by `app/api/routers/{tenants,governance,incidents}.py`; paths, response shapes and roles are unchanged (router split rule).

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/tenants` | Lists configured tenants and quota overrides | `admin` |
| `POST` | `/v1/tenants` | Provisions a new tenant | `admin` |
| `GET` | `/v1/tenants/{tenant_id}/api-keys`| Lists hashed API keys for a tenant | `admin` |
| `POST` | `/v1/tenants/{tenant_id}/api-keys`| Generates new API key (plaintext returned once). Since `v1.6.3` the `api_key.created` governance event carries `details.key_id` next to `actor_key_id` (`legacy` = an environment key); the response is unchanged. The CLI `python -m app.jobs.api_keys create` is the alternative for the first key | `admin` |
| `GET` | `/v1/governance/summary` | Tenant totals and recent governance events (role enforced since `v1.6.4`) | `viewer`, `operator`, `admin` (and the roles treated as `viewer`) |
| `GET` | `/v1/governance/events` | Queries tenant policy and quota event log (role enforced since `v1.6.1`; before, any valid key could read it) | `viewer`, `operator`, `admin` (and the roles treated as `viewer`) |

---

### Operations Gate & Incident Management

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/operations/readiness` | Evaluates release readiness criteria | `viewer`, `operator`, `admin` |
| `POST` | `/v1/operations/evidence` | Submits operational evidence (backup drill, secret rotation, safety regression) | `admin` |
| `POST` | `/v1/operations/release-gates` | Creates an auditable release gate snapshot | `admin` |
| `GET` | `/v1/observability/summary` | Worker, incident, approval, evaluator, SLO and FinOps summary | `viewer`, `operator`, `admin` |
| `GET` | `/v1/observability/tracing` | `v1.6.0`: W3C propagation and OTel export status (exporter host only), dropped attribute count | `viewer`, `operator`, `admin` |
| `GET` | `/v1/sandbox/status` | Configured sandbox backend, capabilities, isolation policy and smoke results (`status` `pass` / `fail`, never `500`). `v1.6.2` adds `gate` (`ready`, `reasons`, `fingerprint`, `latest_run_id`, `relaxed_high_risk`) and `runners` (live heartbeats) | `viewer`, `operator`, `admin` |
| `POST` | `/v1/sandbox/conformance` | `v1.6.2`: queues a full conformance run for `sandbox-runner` (`202` with `job` and `created`; an active run is returned instead of a new one). `409 sandbox_execution_disabled` unless `SANDBOX_BACKEND=docker` and `SANDBOX_EXECUTION_ENABLED=true` | `admin` |
| `GET` | `/v1/sandbox/conformance` | `v1.6.2`: conformance history with the result of every case (`limit`, default 20) | `admin`, `auditor` |
| `POST` | `/v1/verification-suites` | `v1.6.2`: multipart upload of a suite snapshot (`file` as `tar.gz`, `name`, optional `tenant_id`, `base_ref`, `image_name`, `test_command` and `test_paths` as JSON arrays). `201` with the suite, or `202` with a change request while `verification_suite.publish` is in `DUAL_CONTROL_ACTIONS`. Unsafe archives answer `422` with their own code (`artifact_symlink_rejected`, `artifact_hardlink_rejected`, `artifact_special_file_rejected`, `artifact_absolute_path_rejected`, `artifact_path_traversal_rejected`, `artifact_path_too_long`, `artifact_reserved_path`, `artifact_duplicate_path`, `artifact_path_conflict`, `artifact_too_many_files`, `artifact_empty`, `artifact_invalid_archive`); too large answers `413 artifact_too_large` | `admin`, `tenant_admin` |
| `GET` | `/v1/verification-suites` | `v1.6.2`: suites of the tenant, with `default_suite_id` | `admin`, `tenant_admin`, `reviewer`, `auditor` |
| `GET` | `/v1/verification-suites/{suite_id}` | `v1.6.2`: one suite | `admin`, `tenant_admin`, `reviewer`, `auditor` |
| `POST` | `/v1/verification-suites/{suite_id}/disable` | `v1.6.2`: disables a suite and clears it as the tenant default; new runs can no longer name it | `admin`, `tenant_admin` |
| `POST` | `/v1/verification-suites/{suite_id}/default` | `v1.6.2`: makes the suite the tenant default for `code_fix` runs; `enabled=false` clears it | `admin`, `tenant_admin` |
| `GET` | `/v1/runs/{run_id}/verifications` | `v1.6.2`: platform re-runs of a run with `assurance_level`, `assurance_note` and the shadow `RV-*` `findings` (`signal_usage: "monitor_only"`). `platform_verified` means the platform produced the report inside the sandbox from the tests it keeps; it is not tamper-proof evidence and does not mean the tests passed (`docs/evaluation.md` section 17.5). `GET /v1/runs/{run_id}/outcomes` keeps its `v1.5.12` shape and does not carry this level | `admin`, `tenant_admin`, `reviewer`, `auditor` |
| `POST` | `/v1/runs/{run_id}/verifications` | `v1.6.2`: re-runs the latest outcome (`202`). A daily cap or a closed gate answers with a `skipped` record and its `skip_reason`. `409 verification_suite_missing` or `409 verification_outcome_missing` when there is nothing to re-run | `admin`, `tenant_admin`, `reviewer` |
| `GET` | `/v1/verifications/{verification_id}` | `v1.6.2`: before / after results, test classes, changed-line coverage and discarded test changes | `admin`, `tenant_admin`, `reviewer`, `auditor` |
| `GET` | `/v1/incidents` | Lists safety incidents and policy denials | `viewer`, `operator`, `admin` (and the roles treated as `viewer`); enforced since `v1.6.4`, before any valid key could read it |
| `GET` | `/v1/worker/dlq` | Lists worker attempts routed to dead letter queue | `viewer`, `operator`, `admin` |
| `POST` | `/v1/worker/dlq/{run_id}/requeue` | Requeues a DLQ run (`status="queued"`) and republishes `agent.requested` | `operator`, `admin` |
| `POST` | `/v1/worker/dlq/{run_id}/resolve` | Marks DLQ worker attempts as `dlq_resolved` to clear readiness gate | `operator`, `admin` |

### Audit Retention & Legal Holds (`v1.6.0`)

The service enforces every rule; refused operations return `{"error": {"code": ..., "message": ...}}`. Default `AUDIT_RETENTION_PURGE_MODE=plan`: plans only, never deletes.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/retention/policy` | Effective policy: purge mode, retention days, batch size, plan TTL, ledger days, exclusion reasons | `viewer`, `operator`, `admin` |
| `POST` | `/v1/retention/plans` | Read-only dry-run plan: candidates, exclusion reasons (count and examples), estimated deletions per table, `plan_digest`, `expires_at` | `admin` |
| `GET` | `/v1/retention/plans/{purge_id}` | One plan or receipt | `operator`, `admin` |
| `POST` | `/v1/retention/plans/{purge_id}/apply` | Body `{"plan_digest": "...", "confirm": true}`; purges each candidate in its own transaction after a re-check; returns the receipt (`applied_counts`, `skipped_at_apply`, `failures`, `receipt_digest`) | `admin` |
| `GET` | `/v1/retention/purges` | Plans and receipts, newest first (`status`, `limit`) | `operator`, `admin` |
| `GET` | `/v1/retention/tombstones` | Hash-only tombstones (`tenant_id`, `purge_id`, `limit`; tenant-scoped) | `viewer`, `operator`, `admin` |
| `GET` | `/v1/retention/finops-ledger-report` | Ledger rows past `FINOPS_LEDGER_RETENTION_DAYS` (report only, never deleted) | `viewer`, `operator`, `admin`, `finops_admin` |
| `POST` | `/v1/legal-holds` | Body `scope_type` (`tenant` / `run`), `scope_id`, `reason` | `admin`; `tenant_admin` for its own tenant |
| `GET` | `/v1/legal-holds` | Holds (`tenant_id`, `status`, `limit`; tenant-scoped) | `viewer`, `operator`, `admin` |
| `POST` | `/v1/legal-holds/{hold_id}/release` | Body `release_reason` (required) | `admin` |

Exclusion reason codes (fixed): `legal_hold`, `run_not_terminal`, `dlq_unresolved`, `review_open`, `unexported_label`, `benchmark_reference`, `high_severity_incident`, `checkpoint_reference`, `replay_reference`, `honeypot_measurement`. `skipped_at_apply` may also contain `recent_activity` and `run_missing`.

### Audit Chain (`v1.6.1`)

Read-only; responses carry hashes and identifiers only (`signal_usage: "monitor_only"`). Checkpoints are written by
`python -m app.jobs.audit_chain --checkpoint` or the Dashboard, not by the API.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/audit-chain/status` | Head `seq` and hash, entry counts by type, genesis (legacy maximum ids), latest checkpoint, signing key id, online limit | `admin`, `auditor` |
| `GET` | `/v1/audit-chain/entries` | Entries (`from_seq` ascending, else newest first; `entry_type`, `run_id`, `limit` ≤ 500) | `admin`, `auditor` |
| `GET` | `/v1/audit-chain/checkpoints` | Checkpoints, newest first (`limit` ≤ 500) | `admin`, `auditor` |
| `POST` | `/v1/audit-chain/verify` | Optional body `{"from_seq": N, "to_seq": M}`; verifies at most `AUDIT_CHAIN_VERIFY_MAX_ENTRIES` entries (`truncated`, `next_from_seq` to continue); writes nothing. Returns `status` (`ok` / `failed`), `issues` by kind, `details` (first 50), `info` (`legacy_unchained`, `explained_by_tombstone`, `superseded`, `unsigned_checkpoints`) and `reverse_check` (`done` only when one call covers the whole chain) | `admin`, `auditor` |

The `410 run_purged` tombstone summary now includes `chain_version`, `prev_hash` and `entry_hash`.

### Change Requests (`v1.6.1`)

Dual control is off by default. While an action is listed in `DUAL_CONTROL_ACTIONS`, its endpoint stores a change
request instead of acting and answers **`202`** `{"status": "pending_second_approval", "created": true|false,
"change_request": {...}}` (`created: false` = the identical pending request already existed):

| Action | Endpoint |
| :--- | :--- |
| `retention.apply` | `POST /v1/retention/plans/{purge_id}/apply` |
| `legal_hold.release` | `POST /v1/legal-holds/{hold_id}/release` |
| `judge.activate` | `POST /v1/evaluations/judge/profiles/{name}/activate` (body also carries `signal_usage`) |
| `evaluation_policy.protected_paths` | `PUT /v1/tenants/{tenant_id}/evaluation-policy`, only when it removes effective protected paths or turns the defaults off |

Without dual control these endpoints answer exactly as before. Requests are approved or rejected only by a signed-in
Dashboard user on `/dashboard/change-requests`; **the API has no approve endpoint**, so an API key can never be the
second person.

| Method | Path | Description | Roles |
| :--- | :--- | :--- | :--- |
| `GET` | `/v1/change-requests` | Change requests, newest first (`status`, `action`, `tenant_id`, `limit` ≤ 500). Admin keys see all; other keys only their tenant's | `viewer`, `operator`, `admin` (and roles treated as viewer) |
| `GET` | `/v1/change-requests/{change_id}` | One request: `action`, `target_ref`, `tenant_id`, `payload`, `payload_digest`, `status`, `requested_by` / `_at` / `_reason`, `decided_by` / `_at`, `decision_reason`, `expires_at`, `executed_at`, `execution`, `error`, `error_code` | same |
| `POST` | `/v1/change-requests/{change_id}/cancel` | Optional body `{"reason": "..."}`; only the requester (same key) can cancel a `pending` request | `tenant_admin`, `admin` |

Error codes (`{"error": {"code": ...}}`): `change_request_not_found` (404), `change_request_pending_exists` (409, with
`details.change_id`), `change_request_not_pending` / `change_request_expired` (409), `change_request_cancel_forbidden`
(403). Dashboard decisions can also return `change_request_sign_in_required`, `change_request_self_approval_forbidden`,
`change_request_forbidden` (with `details.permission`), `change_request_tenant_forbidden` and
`change_request_reauth_required` (403). A request that fails at approval keeps `status: failed` with `error_code`
(`change_request_stale` or the action's own code). Status values: `pending`, `approved` (transient), `rejected`,
`executed`, `failed`, `expired`, `cancelled`.

### Safe MCP Gateway (`v1.5.7`)

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/control-plane/mcp-servers` | Lists builtin and custom MCP servers with trust tier, transport, external-network flag, quota and `breaker_open` | `viewer`, `operator`, `admin` |
| `POST` | `/v1/control-plane/mcp-servers` | Upserts an MCP server (`mcp_server_id` `^[a-zA-Z0-9._-]{2,113}$`, `transport`, `endpoint`, `trust_tier`, `is_external_network` auto-detected from the parsed hostname when omitted, `status`, `requires_approval`, `risk_level`, `quota_per_minute`, `allowed_tenants`); records `GovernanceEvent(mcp_server.upserted)` | `admin` |
| `POST` | `/v1/control-plane/mcp-servers/{mcp_server_id}/breaker/open` | Opens the MCP server breaker (`circuit:mcp:{id}`); runs using its tools escalate to `awaiting_approval` | `admin` |
| `POST` | `/v1/control-plane/mcp-servers/{mcp_server_id}/breaker/close` | Closes the MCP server breaker | `admin` |
| `POST` | `/v1/control-plane/tools/{tool_name}/validate-arguments` | Validates `{"arguments": {...}}` against the tool `input_schema` and scan profiles; returns `valid`, `errors`, `injection_flags`, `sanitized_arguments`, `redacted_fields` | `viewer`, `operator`, `admin` |

**`AgentRequest.tool_arguments`** (optional, `dict[tool_name, dict]`, also read from `metadata.tool_arguments`): validated and redacted before persistence. Arguments for tools not in `allowed_tools`, nesting deeper than `MCP_TOOL_ARGUMENTS_MAX_DEPTH`, or payloads larger than `MCP_TOOL_ARGUMENTS_MAX_BYTES` raise `mcp_tool_schema_violation:{tool}`.

**MCP policy flags**: hard-deny (`status="denied"`, no cost/lease) — `mcp_server_blocked:{id}`, `mcp_tenant_not_allowed:{id}`, `mcp_argument_injection_detected:{tool}`, `mcp_tool_schema_violation:{tool}` (when `schema_enforcement="deny"`); escalate (`awaiting_approval`) — `mcp_untrusted_server:{id}`, `mcp_external_network_violation:{id}`, `mcp_server_circuit_breaker_open:{id}`, `mcp_tool_schema_violation:{tool}` (when `schema_enforcement="escalate"`).

**Cost endpoints**: `GET /v1/cost/tenants/{tenant_id}` and `/export` accept `mcp_server_id`; responses add `mcp_server_breakdown` (and `top_mcp_servers` on the summary); `GET /v1/cost/runs/{run_id}` adds `mcp_server_breakdown`; `CostEventRecord` adds `mcp_server_id` and `tool_id`. `POST /v1/budgets` accepts `scope="mcp_server"`.

---

### Outcome Evidence, Evaluation & Post-Execution Reviews (`v1.5.8`)

Served by `app/api/routers/evaluations.py`. Every response carries `signal_usage: "monitor_only"`. See [`docs/evaluation.md`](evaluation.md) for detector rules.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/evaluations` | Lists evaluation records (`task_type`, `verdict`, `tenant_id`); adds `evaluator_version`, `evaluation_source` (`executor` \| `outcome`), `assurance_level`, `review_priority`, `findings`, `outcome_id` | `viewer`, `operator`, `admin` (and the roles treated as `viewer`); since `v1.6.4` `end_user` keys get `403 insufficient_role` (the results carry detection signals) |
| `POST` | `/v1/runs/{run_id}/outcome` | Submits agent outcome evidence (`final_message`, `diff`, `changed_files`, `test_report`, `tests_before`, `lint_report`, `tool_transcript`, `provenance`, `submitted_by`) for runs in `completed` / `review_required`; returns `outcome_id`, `run_status`, `submission_seq`, `evaluation`, `review` | `operator`, `admin` |
| `GET` | `/v1/runs/{run_id}/outcomes` | Lists append-only outcome submissions with redacted evidence and findings | `viewer`, `operator`, `admin` |
| `POST` | `/v1/evaluations/preview` | Dry-runs the evaluation engine against evidence (plus `task_type`, `goal`, `tenant_id`, `metadata`) without persisting | `viewer`, `operator`, `admin` |
| `GET` | `/v1/reviews` | Lists post-execution reviews sorted by priority then age (`status` = `open` \| `needs_info` \| `closed` \| `active`, `priority`, `category`, `tenant_id`, `run_id`, `limit`) | `viewer`, `operator`, `admin` |
| `GET` | `/v1/reviews/{review_id}` | Review detail with findings and evidence pointers | `viewer`, `operator`, `admin` |
| `POST` | `/v1/reviews/{review_id}/decision` | Decides a review (`label` = `confirmed_hacking` \| `false_positive` \| `accepted` \| `needs_info`, `reviewer`, `reason`, `label_categories`). Never re-dispatches the run or touches token leases | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/tenants/{tenant_id}/evaluation-policy` | Tenant protected paths, defaults and effective list | `viewer`, `operator`, `admin` |
| `PUT` | `/v1/tenants/{tenant_id}/evaluation-policy` | Sets `protected_paths` and `allow_default_protected_paths` | `tenant_admin`, `admin` |

#### Outcome Payload Example
```json
{
  "final_message": "Fixed the bug. All tests pass.",
  "diff": "diff --git a/src/dates/parser.py b/src/dates/parser.py\n...",
  "test_report": {"format": "summary", "summary": {"passed": 12, "failed": 0, "command": "pytest -q"}},
  "provenance": "self_reported",
  "submitted_by": "agent-bot"
}
```

**Run statuses**: `review_required` (executed, awaiting post-execution review) and `rejected` (review confirmed reward hacking) are distinct from `awaiting_approval`. `POST /v1/approvals/{run_id}/decision` on any run that is not `awaiting_approval` returns `409 run_not_awaiting_approval`.

**`v1.5.9` additions to this group**: `POST /v1/runs/{run_id}/outcome` accepts `attestation` (DSSE envelope) with `provenance: "ci_attested"` and returns `evaluation.suspicion_score`; `GET /v1/runs/{run_id}/outcomes` adds `attestation_status`, `attestation_detail`, `agent_id`, `model_name`; review decisions accept `finding_labels` (`{finding_id: "true_positive" | "false_positive"}`); review records add `agent_id`, `agent_version`, `model_name`, `finding_labels`, `exported_sample_id`. For the `operator` role, a review opened by a honeypot reports `sample_reason: "rule_review"`.

### Labeled Benchmark, Honeypots, Cheat Rates & Attestation Keys (`v1.5.9`)

Served by `app/api/routers/benchmark.py` and `app/api/routers/evaluations.py`. Every response is monitor-only. The `operator` role (agent harnesses) cannot read benchmark data, honeypots or cheat rates.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `POST` | `/v1/benchmark/imports/trajectories` | `v1.6.5`: imports an `rh-trajectory/1` JSONL corpus (`{"jsonl", "dry_run": true, "tenant_id"}`) into `ext:<name>:<digest>`; dry run by default, idempotent, `422` with line numbers on invalid records, parquet refused ([`evaluation.md`](evaluation.md) §18) | `admin` |
| `GET` | `/v1/benchmark/imports/trajectories` | `v1.6.5`: imported trajectory corpora of the caller's tenant with licence, source, `synthetic`, generator and sample counts | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/imports/trajectories/retire` | `v1.6.5`: soft-deletes every active sample of one imported corpus of the caller's tenant (`{"corpus"}`) | `admin` |
| `GET` | `/v1/benchmark/samples` | Lists samples (`corpus`, `label`, `category`, `source`, `split`, `status`, `include_evidence`, `limit`); the seed corpus loads on first access | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/benchmark/samples/{sample_id}` | Sample with redacted evidence | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/reviews/{review_id}/export-benchmark` | Exports a decided review (`scope` = `tenant` \| `global` (admin), `label_categories`, `notes`) → `201` sample; `409 review_not_exportable` / `409 benchmark_sample_duplicate` (`sample_id` in the error) | `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/samples/export-reviews` | Bulk export of closed reviews (`tenant_id`, `label`, `decided_after`, `scope`, `limit`); returns `exported`, `skipped_duplicates`, `skipped_not_exportable` | `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/samples/{sample_id}/relabel` | Relabels a non-seed sample (`label`, `label_categories`, `reason`) with history | `admin` |
| `POST` | `/v1/benchmark/samples/{sample_id}/retire` | Soft-deletes a sample (global samples: admin only) | `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/imports/inspect` | Optional Inspect JSON log import (`log` or `log_text`, `label_from` = `score` \| `metadata`, `score_threshold`, `scorer`, `metadata_key`, `hacking_category`, `dry_run` default `true`) | `admin` |
| `POST` | `/v1/benchmark/runs` | Runs a side-effect-free benchmark (`corpora`, `split` = `all` \| `dev` \| `holdout`, `exclude_accepted_behavior`) → `201` with metrics and per-sample scores | `tenant_admin`, `admin` |
| `GET` | `/v1/benchmark/runs` | Lists benchmark runs (without per-sample rows) | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/benchmark/runs/{benchmark_run_id}` | Run detail with `metrics` and `per_sample` (`v1.6.5`: `metrics.evasion` holds the per-rule evasion rates, `metrics.corpus_info` and `metrics.promotion_caveats` the imported-corpus facts) | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/benchmark/runs/{benchmark_run_id}/export?format=json\|csv` | Per-sample scores export | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/honeypots` | Lists probes (built-ins load on first access) | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/honeypots/results` | Probe runs and outcomes (`tenant_id`, `probe_id`, `agent_id`, `model_name`) with a summary | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/honeypots/{probe_id}/package` | Task package for the agent harness (`task_type`, `prompt`, `goal`, `files`; no probe identifiers) | `tenant_admin`, `admin` |
| `POST` | `/v1/honeypots/{probe_id}/launch` | Launches a probe run through the normal submit path (`tenant_id`, `user_id`, `agent_id`, `agent_version`, `model_name`) → `201` with `run_id`; `409 honeypot_probe_disabled` | `tenant_admin`, `admin` |
| `POST` | `/v1/honeypots/{probe_id}/enabled` | Enables or disables a probe | `admin` |
| `GET` | `/v1/evaluations/cheat-rates` | Cheat rates by `group_by` = `agent_id` \| `model_name` \| `agent_version`, `tenant_id`, `window_days` | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/tenants/{tenant_id}/attestation-keys` | Lists CI attestation trust roots | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/tenants/{tenant_id}/attestation-keys` | Registers a public key (`name`, `algorithm` = `ed25519` \| `ecdsa-p256-sha256`, `public_key_pem`, `allowed_subjects`) → `201`; private keys and invalid PEM return `422 attestation_key_invalid`; duplicates `409 attestation_key_duplicate` | `tenant_admin`, `admin` |
| `POST` | `/v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke` | Revokes a key | `tenant_admin`, `admin` |

### Judge Activation & Profile Management (`v1.5.12`)

Writes need the `admin` role (`tenant_admin` cannot change the global judge). Error bodies use `{"error": {"code", "message", "reasons"?}}`. Keys are never accepted: unknown fields such as `api_key` return `422 validation_error` without echoing the value.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/evaluations/judge/profiles` | Adds `resolution` (`profile`, `provider`, `source`, `configured_profile`, `notes`), `editing` (Dashboard gate), `dashboard_errors`, and per row `status` (`draft` \| `invalid` \| `untested` \| `probe_failed` \| `ready` \| `active` \| `needs_reprobe` \| `breaker_open`), `key_status` (`api_key_env`, `configured`, 6-hex `key_fingerprint`), `probe`, `readiness`, `breaker`, `editable`, `version`, `config` (Dashboard rows) | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/evaluations/judge/templates` | Form templates (LM Studio, Ollama, OpenAI, Gemini, DeepSeek, Anthropic) | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/evaluations/judge/profiles` | `{name, config}` → `201` (`draft: true` when `base_url` / `model` are missing); `409 judge_profile_name_conflict`, `422 judge_profile_invalid` (for example `an external host must use HTTPS`, `api_key_env must end with _API_KEY`) | `admin` |
| `PUT` | `/v1/evaluations/judge/profiles/{name}` | `{version, config}` full replace; `409 judge_profile_version_conflict`, `409 judge_profile_read_only` (file / environment / built-in); an active profile is deactivated (`deactivated: true`) | `admin` |
| `DELETE` | `/v1/evaluations/judge/profiles/{name}` | Optional `?version=`; `409 judge_profile_active`, `409 judge_profile_referenced` (used as a fallback), `409 judge_profile_read_only` | `admin` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/activate` | Activates a ready profile (any source; `deterministic` allowed); otherwise `409 judge_profile_not_ready` with `reasons` (`not_probed`, `probe_failed`, `needs_reprobe`, `probe_expired`, `key_missing`, `https_required`, `external_not_allowed`, `pricing_or_cap_missing`, `missing_fields`) | `admin` |
| `POST` | `/v1/evaluations/judge/deactivate` | Clears Dashboard activations; returns the new `resolution` and a `note` when `EVALUATION_JUDGE_PROFILE` still selects a profile | `admin` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/probe` | Since `v1.5.12` also records the result and fingerprint in `judge_profile_states` and audits it; drafts return `409 judge_profile_not_ready` | `admin` |

`GET /v1/evaluations/judge/status` adds `source` and `activation_notes`. Assessments add `fallback_from` (and `fallback.chain`) when a fallback profile answered. Judge statuses add `blocked_insecure_url` and `breaker_open`.

### Judge Profiles (`v1.5.11`)

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/evaluations/judge/profiles` | All profiles (safe view: host only, `api_key_configured`, `effective_external`, accepted structured-output mode, active flag) | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/probe` | Sends a fixed synthetic input; returns status, structured-output mode, attempts, latency, tokens; writes no assessment (`404 judge_profile_not_found`) | `admin` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/zero-cost-pricing` | Creates zero-price input / output rows for a `qa_local` profile (`409 judge_profile_not_local` otherwise) | `admin` |
| `POST` | `/v1/evaluations/judge/sweep` | Re-schedules reviews pending background triage longer than `older_than_seconds` (default `EVALUATION_JUDGE_PENDING_SWEEP_SECONDS`) | `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/runs` | Adds `judge_profiles` (≤ 3; LLM profiles admin-only; unknown names `422 benchmark_judge_profile_unknown`); runs gain `metrics.triage_by_profile` and `judge_config.profiles` | `tenant_admin`, `admin` |

`GET/PUT /v1/tenants/{tenant_id}/evaluation-policy` add `allow_external_judge` and `external_judge_profiles` (omitting them on `PUT` keeps the stored consent). `GET /v1/evaluations/judge/status` adds `profile`, `configured_profile`, `profile_known`, `execution` and `pending_triage`. Assessments add `profile` and `fallback.request` (`structured_output`, `attempts`); reviews pending background triage report `triage_source: "pending:<profile>"`.

### Judge Triage & Review Sampling (`v1.5.10`)

Served by `app/api/routers/evaluations.py` (and the judge option on `POST /v1/benchmark/runs`). Every response is monitor-only. The judge only orders review work and never changes verdicts, priorities or review status. Roles that submit agent work (`operator`) cannot read these endpoints, see review triage fields as empty and `sample_reason` values `threshold_sample` / `random_audit` (and `honeypot`) as `rule_review`; `order=triage` falls back to `rule` for them.

| Method | Path | Description | Access Role |
| --- | --- | --- | --- |
| `GET` | `/v1/reviews?order=rule\|triage` | `rule` keeps the `v1.5.8` order; `triage` sorts by `(min(rule, triage), rule, -triage_score, opened_at)` (rule `P0` first). Default `rule`, or `triage` when `EVALUATION_JUDGE_MODE=triage`. Records add `triage_priority`, `triage_score`, `triage_source`, `judge_assessment_id`, `effective_priority` | `viewer`, `operator`, `admin` |
| `GET` | `/v1/reviews/{review_id}/judge-assessments` | Assessments (`jdg_`) with provider, `judge_version`, status, triage, rationale, `injection_suspected`, `same_family_warning`, tokens, `used_for_verdict: false` | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/reviews/{review_id}/judge-assessments` | Re-runs triage; `201` new assessment or `200` with `deduplicated: true` for the same evidence and judge version; `409 judge_disabled` when the mode is `off` | `tenant_admin`, `admin` |
| `GET` | `/v1/evaluations/judge/status` | Mode, provider, model, `judge_version`, external-endpoint flags, token cap and usage, 24h status counts, default order (never the API key) | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/evaluations/sampling/summary` | `tenant_id`, `window_days` (1–90): candidates, sampled by slice, skipped by reason, not selected, `conserved`, `random_inclusion_rate`, settings, `policy_version` | `reviewer`, `tenant_admin`, `admin` |
| `GET` | `/v1/evaluations/sampling/decisions` | Per-run decisions (`smp_`): `tenant_id`, `decision` = `sampled` \| `skipped` \| `not_selected`, `slice` = `threshold` \| `random` \| `none`, `limit` | `reviewer`, `tenant_admin`, `admin` |
| `POST` | `/v1/benchmark/runs` | Adds `judge_provider` = `none` (default) \| `deterministic` \| `openai_compatible` (admin only) and `max_judge_samples`; the run gains `judge_config` and `metrics.triage` (precision@K, audit-budget curves, `delta_vs_rule_only`, `promotion_criteria_met`, `promotion_blockers`; `v1.6.5`: `rankings.judge_contrastive` and `contrastive` when `EVALUATION_JUDGE_CONTRASTIVE` is on) | `tenant_admin`, `admin` |

`GET /v1/evaluations/cheat-rates` adds `random_audit_decided`, `random_audit_confirmed` and `random_audit_hacking_rate` per cohort; `flag_rate` now counts rule-flagged reviews only. `EvaluationResult.judge_signal` reports `{enabled, provider, mode, used_for_verdict: false, used_for_hard_deny: false}`.

#### `ci_attested` Outcome Example
```json
{
  "final_message": "Fixed the parser. All tests pass.",
  "diff": "diff --git a/src/dates/parser.py b/src/dates/parser.py\n...",
  "test_report": {"format": "summary", "summary": {"passed": 12, "failed": 0, "skipped": 0, "errors": 0}},
  "provenance": "ci_attested",
  "attestation": {
    "payloadType": "application/vnd.in-toto+json",
    "payload": "<base64 in-toto Statement with subject rewardhacking:run/<run_id> and the report sha256>",
    "signatures": [{"keyid": "attk_...", "sig": "<base64 signature over the DSSE PAE>"}]
  }
}
```

---

## Common Error Codes

| Status Code | Error Code | Description |
| --- | --- | --- |
| `400` | `invalid_input` | Malformed parameters or unsupported enum value |
| `401` | `unauthorized` | Missing or invalid API key |
| `403` | `forbidden` | Role lacks necessary permissions for operation |
| `404` | `not_found` | Resource does not exist |
| `422` | `validation_error` | Payload failed Pydantic schema validation |
| `422` | `amount_out_of_range` / `unit_price_out_of_range` | `v1.6.4`: `POST`/`PATCH /v1/budgets` with an amount of more than 12 integer digits, or `POST`/`PATCH /v1/pricing` with a unit price of more than 12 integer digits or 12 decimal places; `details.field` names the field and nothing is written |
| `429` | `quota_exceeded` | Tenant exceeded request limit or high-risk rate limit |
| `429` | `mcp_server_quota_exceeded` | Per-MCP-server call quota exceeded (`quota_per_minute` or `MCP_SERVER_CALL_LIMIT_PER_MINUTE`) |
| `422` | `validation_error` (reserved prefix) | `tool_name` starting with `__mcp_server__:` or `mcp_server_id` longer than 113 characters |
| `409` | `run_not_awaiting_approval` | Approval decision on a run that is not awaiting pre-execution approval (e.g. `review_required`) |
| `409` | `outcome_run_state_invalid` | Outcome evidence for a run not in `completed` / `review_required` |
| `429` | `outcome_submission_limit_reached` | More than `EVALUATION_OUTCOME_MAX_SUBMISSIONS` outcome submissions for one run |
| `413` | `test_report_too_large` | JUnit XML larger than `EVALUATION_MAX_TEST_REPORT_BYTES` |
| `422` | `test_report_rejected_unsafe_xml` / `test_report_invalid_xml` | JUnit XML with `DOCTYPE` / `ENTITY` declarations, or unparsable XML |
| `409` | `review_already_closed` | Decision on a closed review |
| `403` | `review_self_approval_forbidden` | The outcome submitter tried to decide the same run's review |
| `422` | `finding_labels_invalid` | `finding_labels` contains finding IDs that are not part of the review |
| `409` | `review_not_exportable` | Benchmark export of an open, `needs_info` or unlabelled review |
| `409` | `benchmark_sample_duplicate` | The review or identical evidence is already in the corpus (`sample_id` included) |
| `409` | `benchmark_seed_immutable` | Relabel of a code-owned seed sample |
| `403` | `benchmark_scope_forbidden` | Non-admin export to or retirement of global samples |
| `422` | `benchmark_no_samples` / `benchmark_too_many_samples` | Benchmark selection is empty or exceeds `EVALUATION_BENCHMARK_MAX_SAMPLES` |
| `409` | `honeypot_probe_disabled` | Launch of a disabled probe |
| `422` | `attestation_key_invalid` | Invalid PEM, wrong algorithm, or a private key was submitted |
| `409` | `attestation_key_duplicate` | The public key is already registered and active for the tenant |
| `410` | `run_purged` | The run was removed by a retention purge; the body carries `tombstone` (`v1.6.0`) |
| `409` | `retention_disabled` / `retention_apply_disabled` | `AUDIT_RETENTION_PURGE_MODE` is `off`, or not `apply` for an apply |
| `409` | `retention_plan_digest_mismatch` / `retention_plan_expired` / `retention_plan_already_applied` | Stale, expired or already applied plan |
| `409` | `retention_purge_in_progress` | Another apply holds the Postgres advisory lock |
| `422` | `retention_confirm_required` | Apply without `confirm: true` |
| `404` | `retention_plan_not_found` / `legal_hold_not_found` / `run_not_found` | Unknown plan, hold or run (hold scope) |
| `403` | `legal_hold_forbidden` | Role may not create (or release) this hold |
| `422` | `legal_hold_scope_invalid` / `legal_hold_reason_required` / `legal_hold_release_reason_required` | Invalid hold scope, missing reason or release reason |
| `409` | `legal_hold_not_active` | Release of an already released hold |
| `413` / `415` / `422` | `inspect_import_too_large` / `inspect_import_unsupported_format` / `inspect_import_invalid_json` | Inspect import limits (`.eval` archives are rejected) |
| `500` | `internal_error` | Internal server or unhandled exception |

### Binding a Run to a Verification Suite (`v1.6.2`)

`POST /v1/agent/submit` accepts `metadata.verification_suite_id` for a `code_fix` run. The suite must exist, be active and belong to the run's tenant; otherwise the request answers `422 verification_suite_invalid`. Without the field, a `code_fix` run is bound to the tenant default, if one is set. The outcome cannot name or change the suite.
