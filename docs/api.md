# REST API Specification

> **API Version**: `v1.6.9`
> **Base Path**: `/v1`  
> **Interactive Documentation**: `http://localhost:8000/docs` (Swagger UI) or `http://localhost:8000/redoc` (ReDoc)

All REST API endpoints are exposed under the `/v1` route prefix. The service returns and accepts JSON payloads formatted in UTF-8.

---

## Authentication & Headers

- **`X-API-Key`**: API key header. Since `v1.6.3` `AUTH_ENABLED` defaults to `true` and there is no built-in key: until a database key exists (Dashboard or `python -m app.jobs.api_keys create`), every `/v1` call except `/v1/healthz` and `/v1/readyz` answers 401. A missing header answers 401 `auth_required`; a wrong or revoked key, and an environment key (`API_KEYS`) when `APP_ENV` is not `dev` or `test`, answer the same 401 `invalid_api_key`, so a client cannot tell a refused environment key from a wrong one. Since `v1.6.6` a database key past its `expires_at` answers 401 `api_key_expired` (a revoked or inactive key still answers `invalid_api_key`); environment keys have no expiry. A database key of an inactive tenant answers 403 `tenant_inactive`. `AUTH_ENABLED=false` is accepted only in `dev` / `test`; elsewhere the API does not start. Maps the request to an authorized tenant and RBAC role (`viewer`, `operator`, `admin`, `super_admin`, `finops_admin`, `reviewer`, `tenant_admin`, `end_user`, and since `v1.6.1` the read-only `auditor`, which is accepted wherever `viewer` is and never on write endpoints). Since `v1.6.4` the API, the CLI and the Dashboard accept the same roles (`app.services.auth.API_KEY_ROLES`; the Dashboard cannot issue `super_admin`), an unknown role answers `422 invalid_role`, and every `/v1` endpoint declares its roles except the probes, `GET /v1/runs`, `GET /v1/runs/{run_id}` and the legal hold writes (role checked in the retention service); a contract test keeps that list exact.
- **Tenant scope** (`v1.6.6`): the platform roles are `admin` and `super_admin`; `AUTH_ENABLED=false` counts as a platform caller. Every other role works on the key's own tenant only. A platform key crosses tenants only where the endpoint says so (tenant and API key administration, change requests, the installation-wide maintenance and overview endpoints); elsewhere it too is limited to its own tenant. Naming another tenant, or a resource of another tenant, answers 403 `tenant_mismatch` unless the endpoint names another code (`cross_tenant_denied` on the API key endpoints, `legal_hold_forbidden` on legal hold writes, `404` for benchmark samples and change requests). Lists and totals cover the key's own tenant only. The **Scope** column of the tables below says what kind of data an endpoint has: `tenant` (belongs to one tenant and is limited as described), `platform` (crosses tenants or changes the installation) or `global_read` (a catalog, setting or total that belongs to no tenant). See [`security.md`](security.md#api-roles-tenant-scope--api-keys-v166).
- **`X-Trace-Id`**: Distributed trace identifier. If provided in the request header, it is echoed unchanged and bound to the execution plan and audit events; otherwise the server returns `trace_<32 hex>`, the W3C trace id with a prefix.
- **`traceparent` / `tracestate`** (`v1.6.0`): W3C Trace Context. A valid incoming `traceparent` is continued; every response carries `traceparent`. See [`observability.md`](observability.md).

---

## Endpoint Catalog

### System & Health

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/healthz` | Process liveness health check | Public | `global_read` |
| `GET` | `/v1/readyz` | PostgreSQL connection readiness check | Public | `global_read` |
| `GET` | `/v1/metrics` | Prometheus metrics scrape endpoint. The series cover the whole installation, so since `v1.6.6` a scrape needs a platform or `auditor` key while authentication is on | `admin`, `auditor` | `platform` |
| `GET` | `/v1/dashboard/summary` | Run counts by status, average risk score and recent incidents. Since `v1.6.6` platform keys get the whole installation and every other key its own tenant | `viewer`, `operator`, `admin` | `tenant` |

### Agent Request Submission

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/agent/submit` | Ingests agent task; returns compact decision summary | `operator`, `admin` | `tenant` |
| `POST` | `/v1/agent/submit-with-details` | Ingests agent task; returns full policy, risk, plan, and evaluation details | `operator`, `admin` | `tenant` |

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

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/runs` | Queries historical runs (supports `tenant_id`, `status`, `limit`) | any valid key, own tenant only (`end_user` keys check the runs they submitted; exempt from the role contract test, `v1.6.4`) | `tenant` |
| `GET` | `/v1/runs/{run_id}` | Retrieves details for a specific run | any valid key, own tenant only | `tenant` |
| `GET` | `/v1/runs/{run_id}/execution-plan` | Retrieves the pre-execution plan and tool registry snapshots. Platform keys read the plan of any tenant | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/trace` | Queries execution timeline, step audits, and trace metadata | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/replay-bundle` | Exports a self-contained, reproducible replay bundle for offline audit | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/checkpoints` | Lists submit/resume checkpoints associated with the run | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/worker-attempts` | Worker attempts of a run. Since `v1.6.6`, for a run ID without a run record, non-platform keys get an empty list | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/tool-executions` | Tool executions of a run; same rule for a run ID without a run record | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/incidents` | Incidents of a run; same rule for a run ID without a run record | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/runs/{run_id}/resume` | Queues the run again, creates a resume checkpoint and wakes a worker. Since `v1.6.7` only for a `failed` or `queued` run, or a `running` one claimed more than 15 minutes ago; otherwise `409` (see *Run State Refusals*) | `operator`, `admin` | `tenant` |
| `POST` | `/v1/runs/{run_id}/replay` | Triggers a dry-run replay attempt without external side-effects. `v1.6.2`: `sandbox_rerun: true` also re-runs the tests in the sandbox (see below) | `operator`, `admin` | `tenant` |

#### Run State Refusals (`v1.6.7`)

`resume`, DLQ `requeue` and DLQ `resolve` check the run under a row lock before they change anything. The tenant is checked first, so a refusal never tells another tenant about a run. A refusal changes nothing (except as stated for `run_submission_incomplete`), answers `409` with `{"error": {"code": ...}}` and writes one `run.transition_refused` governance event.

| Code | Answered by | Meaning |
| --- | --- | --- |
| `run_under_review` | `resume`, `requeue` | The run is `review_required` or `rejected`, has an undecided review, or its latest decided review is `confirmed_hacking`. Only a review decision can change that |
| `run_not_resumable` | `resume` | The run has another status, for example `completed`, `denied` or `awaiting_approval`, or a worker claimed it less than 15 minutes ago |
| `run_not_in_dlq` | `requeue`, `resolve` | The run has no open DLQ entry, or (for `requeue`) is not `failed` |
| `run_submission_incomplete` | `resume`, `requeue`, approval `approve_once` | A run of an older release whose budget was never decided. The decision was made and saved by this request; read the new status and repeat the request if it still applies |
| `run_submission_unverified` | the same | A run of an older release for which nothing shows a budget decision. An operator has to check it ([`runbook.md`](runbook.md) §2b). `deny` still works |

`POST /v1/cost/leases/{run_id}/release` still answers `409 run_currently_running` for a running run; since `v1.6.7` the check and the release hold the same row lock.

A submission is saved in one transaction with its plan, budget decision and lease: if it is interrupted before the commit, no run exists. Send it again.

**Sandbox re-run on replay** (`v1.6.2`): send `{"mode": "dry_run", "sandbox_rerun": true}`. The field is accepted by the API but is not listed in the generated OpenAPI schema, which keeps the published `v1.5.12` contract of this endpoint unchanged. The replay creates a platform re-run with `trigger: "replay"`: the attempt is `queued` with `result_payload.verification_id` and ends as `completed` (or `failed` when the re-run failed). A re-run held back by the daily cap completes the attempt at once with `result_payload.verification_status: "skipped"` and its `skip_reason`. Only the platform's tests run again: agent tool calls are not repeated (`limitations.automatic_external_execution: false`), nothing is dispatched or published, and no token lease is touched. `409 sandbox_rerun_unavailable` when the execution gate is closed, or the run has no bound suite or no outcome.

Since `v1.6.0`, `GET /v1/runs/{run_id}` and its sub-resources (`trace`, `replay-bundle`, `execution-plan`, `checkpoints`, `worker-attempts`, `tool-executions`, `incidents`, `outcome(s)`, `resume`, `replay`, DLQ `requeue` / `resolve`) answer **`410`** for a run removed by a retention purge:

```json
{"error": {"code": "run_purged", "message": "This run was removed by the audit retention policy."},
 "tombstone": {"tombstone_id": "tomb_...", "run_id": "...", "tenant_id": "...", "purge_id": "purge_...", "purged_at": "...", "run_created_at": "...", "final_status": "completed", "record_counts": {"agent_runs": 1}, "content_digest": "<sha256>", "policy_version": "v1.6.0"}}
```

The tombstone is tenant-scoped like the run (another tenant's key gets `403 tenant_mismatch`). An id that never existed still returns `404`. The FinOps ledger endpoints of a purged run keep working.

---

### Human Approval Queue

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/approvals` | Queries runs currently in `awaiting_approval` status. Own tenant only | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/approvals/{run_id}/decision` | Submits human review decision (`approve_once`, `deny`, `request_changes`). A run of another tenant answers 403 `tenant_mismatch` and nothing changes | `operator`, `admin` | `tenant` |
| `POST` | `/v1/approvals/expire-stale` | Sweeps pending approvals past TTL (`expires_at <= now`) to `expired` / `denied`. Since `v1.6.6` a platform key sweeps every tenant and every other key its own; `run_ids` lists only the swept runs | `operator`, `admin` | `tenant` |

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

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/control-plane/workflows` | Lists available workflow definitions | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/control-plane/workflows` | Creates or updates workflow definition | `admin` | `platform` |
| `GET` | `/v1/control-plane/tools` | Lists registered tools, parameters, and risk classifications | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/control-plane/tools` | Registers or modifies a tool definition | `admin` | `platform` |
| `GET` | `/v1/control-plane/breakers` | Lists tool circuit breaker states (`open`/`closed`) and recent failure counts | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/control-plane/tools/{tool_name}/breaker/open` | Manually trips a tool circuit breaker to `open` | `admin` | `platform` |
| `POST` | `/v1/control-plane/tools/{tool_name}/breaker/close` | Resets a tool circuit breaker to `closed` and clears failure counters | `admin` | `platform` |

---

### Agent FinOps Core & Cost Ledger

Since `v1.6.5` every decimal in FinOps responses is a plain string without trailing zeros (`"1234.56789012"`, `"0"`; up to `v1.6.4` the database scale was kept, for example `"1234.567890120000"`). The values are numerically unchanged; compare them as decimals, not as strings. See [`finops_core.md`](finops_core.md) § Calculation Precision and JSON Decimals.

Since `v1.6.6`:

- **Price lists**: platform roles and `finops_admin` read the whole catalog. Every other role reads the shared prices and its own tenant's (`scope_id`); a row that names another tenant, or a `tenant_override` / `contract` price without a `scope_id`, is left out (single read: `404`). A change log entry is listed only when the caller may read both prices it names, and an import batch carries counts without its rows and error details.
- **`price_unit`** in a price record is a plain string: the built-in prices use units that create and update do not accept.
- **Explicit `pricing_id`** on a usage event applies only when that price has no `scope_id` or names the event's tenant; otherwise the normal price lookup runs.
- **Ledger by run ID**: usage events, run cost and lease release cover only the caller's tenant unless the key has a platform role.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/pricing` | Lists active model pricing catalog entries | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/pricing` | Creates pricing catalog item | `admin` | `platform` |
| `PATCH` | `/v1/pricing/{pricing_id}` | Updates existing pricing catalog entry | `admin` | `platform` |
| `DELETE` | `/v1/pricing/{pricing_id}` | Soft-deletes / supersedes pricing entry | `admin` | `platform` |
| `GET` | `/v1/admin/finops/pricing` | Price catalog with filters (`active_only`, `provider`, `model_name`, `pricing_mode`, `service_tier`, `region`, `token_type`, `scope_type`) | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `GET` | `/v1/admin/finops/pricing/{pricing_id}` | One price | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `PATCH` | `/v1/admin/finops/pricing/{pricing_id}` | Updates a price | `admin`, `finops_admin` | `platform` |
| `POST` | `/v1/admin/finops/pricing/{pricing_id}/disable` | Disables a price | `admin`, `finops_admin` | `platform` |
| `POST` | `/v1/admin/finops/pricing/import/dry-run` | Compares a price file with the catalog; writes no row. Since `v1.6.6` only platform roles and `finops_admin` may name a `file_path`; `tenant_admin` and `reviewer` preview the default file, any other value answers 403 `pricing_file_path_forbidden` | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `POST` | `/v1/admin/finops/pricing/import/apply` | Applies a price import | `admin`, `finops_admin` | `platform` |
| `GET` | `/v1/admin/finops/pricing/imports` | Import history | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `GET` | `/v1/admin/finops/pricing/imports/{import_batch_id}` | One import batch | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `GET` | `/v1/admin/finops/pricing/sources` | Price source documents | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `GET` | `/v1/admin/finops/pricing/changes` | Price change log | `admin`, `finops_admin`, `tenant_admin`, `reviewer` | `global_read` |
| `POST` | `/v1/usage-events` | Ingests a usage event and generates immutable cost event | `operator`, `admin` | `tenant` |
| `GET` | `/v1/usage-events/runs/{run_id}` | Retrieves usage event ledger for a run | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/usage-events/tenants/{tenant_id}` | Usage events of a tenant | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/cost/runs/{run_id}` | Queries estimated, actual, settled, FX, tax, adjustment, and token lease summary for a run | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/cost/tenants/{tenant_id}` | Queries tenant settled cost totals, tax/billed/reconciled totals, burn-rate forecast, active token leases, cost center & currency breakdowns, top models, and savings (supports `project_id`, `cost_center`) | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/cost/tenants/{tenant_id}/forecast` | Computes hourly/daily burn rate, projected period-end cost, and time-to-exhaustion warnings (`window_hours`, `project_id`) | `viewer`, `operator`, `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/cost/tenants/{tenant_id}/leases` | Lists Dynamic Token Broker leases for a tenant (`active_only=true\|false`) | `viewer`, `operator`, `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/cost/workflows/{workflow_id}` | Cost of a workflow within the caller's tenant | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/cost/models` | Cost by model within the caller's tenant | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/cost/leases/{run_id}/release` | Manually releases an active token budget lease for a run (`status="released"`). Since `v1.6.6` a non-platform key releases only its own tenant's lease, and `released_by` in the body is honoured only for platform keys (others are recorded as the calling key) | `operator`, `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/cost/tenants/{tenant_id}/export` | Exports tenant cost ledger as JSON or RFC 4180 CSV (`format=json\|csv`, `settled_only`, `project_id`, `cost_center`, `reconciled`) | `admin`, `finops_admin`, `tenant_admin` | `tenant` |
| `POST` | `/v1/cost/adjustments` | Creates a manual reconciliation adjustment (`cost_type="adjustment"`, `cost_adj_...`) with optional `invoice_id` and `mark_run_reconciled`. The tenant is the caller's own. Since `v1.6.6` a repeat is recognised by `idempotency_key` within that tenant, and new `cost_adj_` IDs are longer | `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/budgets` | Lists budget policies and limit thresholds (`scope_type`, `scope_id`, `active_only`) | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/budgets` | Configures new budget policy or supersedes existing policy (`supersede_existing`) | `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/budgets/{budget_id}` | Retrieves details for a specific budget policy | `viewer`, `operator`, `admin` | `tenant` |
| `PATCH` | `/v1/budgets/{budget_id}` | Updates a budget policy | `admin`, `finops_admin` | `tenant` |
| `POST` | `/v1/budgets/{budget_id}/disable` | Soft-disables an active budget policy | `admin`, `finops_admin` | `tenant` |
| `GET` | `/v1/budget-violations` | Queries budget overrun violations (`tenant_id`, `run_id`, `status`, `severity`) | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/budget-violations/{violation_id}` | Retrieves details for a specific budget violation | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/budget-violations/{violation_id}/acknowledge` | Transitions a budget violation to `acknowledged` | `operator`, `reviewer`, `tenant_admin`, `admin`, `finops_admin` | `tenant` |
| `POST` | `/v1/budget-violations/{violation_id}/resolve` | Transitions a budget violation to `resolved` or `ignored` | `admin`, `finops_admin` | `tenant` |

**Price records read by non-platform keys** (`v1.6.6`): `GET /v1/pricing` and the `GET` endpoints for prices, imports and
price changes show `platform` instead of a platform account or key ([rule](#platform-actors-in-answers)) and leave
`source_file_name` empty. Free-form `metadata` is empty for every such role except `finops_admin`, which maintains the
catalog. `updated_by` in the body of a price change is honoured only for platform keys; others are recorded as the
calling key.

---

### Tenant Governance & Administration

Since `v1.6.5` these endpoints and the incident endpoints are served by `app/api/routers/{tenants,governance,incidents}.py`; paths, response shapes and roles are unchanged (router split rule).

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/tenants` | Lists tenants and quota overrides. Platform keys get every tenant (since `v1.6.6` also `super_admin`), every other key its own | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/tenants` | Provisions a new tenant | `admin` | `platform` |
| `PATCH` | `/v1/tenants/{tenant_id}` | Updates a tenant's name, status and quota limits | `admin` | `platform` |
| `GET` | `/v1/tenants/{tenant_id}/api-keys` | Lists every key of the tenant (hashes never), newest first, including revoked and expired ones. `v1.6.6`: see below | `tenant_admin` (own tenant), `admin` | `tenant` |
| `POST` | `/v1/tenants/{tenant_id}/api-keys` | Generates new API key (plaintext returned once). Since `v1.6.3` the `api_key.created` governance event carries `details.key_id` next to `actor_key_id` (`legacy` = an environment key); the response is unchanged. The CLI `python -m app.jobs.api_keys create` is the alternative for the first key. `v1.6.6`: see below | `tenant_admin` (own tenant, delegable roles), `admin` | `tenant` |
| `POST` | `/v1/tenants/{tenant_id}/api-keys/{key_id}/revoke` | Revokes a key (`key_id`, or its numeric row ID) and returns its record. `v1.6.6`: see below | `tenant_admin` (own tenant, delegable roles), `admin` | `tenant` |
| `GET` | `/v1/governance/summary` | Tenant totals and recent governance events (role enforced since `v1.6.4`) | `viewer`, `operator`, `admin` (and the roles treated as `viewer`) | `tenant` |
| `GET` | `/v1/governance/events` | Queries tenant policy and quota event log (role enforced since `v1.6.1`; before, any valid key could read it) | `viewer`, `operator`, `admin` (and the roles treated as `viewer`) | `tenant` |

<a id="platform-actors-in-answers"></a>
**Platform actors in answers** (`v1.6.6`): a key without a platform role reads `platform` instead of an account or key
outside its tenant in the actor fields, reasons and details of governance events, legal holds, change requests and price
records. Platform keys read the stored values ([`security.md`](security.md), *What Tenant Readers See of Platform Actors*).

#### API Key Administration (`v1.6.6`)

- **Who**: a platform key manages keys of every role in every tenant. A `tenant_admin` key manages keys of its own tenant whose role is `viewer`, `operator`, `reviewer`, `tenant_admin` or `end_user`; it lists all keys of the tenant, including those it may not change. Every other role gets 403 `insufficient_role`.
- **Refusals** (nothing is created or changed): another tenant → 403 `cross_tenant_denied`; a `tenant_admin` issuing `admin` / `super_admin` → 403 `platform_role_requires_platform_key`; issuing `finops_admin` or `auditor` → 403 `role_not_delegable`; revoking a key with a role outside the list above → 403 `key_managed_by_platform`; unknown role → 422 `invalid_role`; an unknown tenant (create) or key (revoke) → `404`.
- **Request body** of the create call: `name`, `role` and the optional `expires_in_days` (a whole number of days). Without it, a platform-role key gets `PLATFORM_API_KEY_DEFAULT_TTL_DAYS` (30), shortened to the expiry of the platform key that issues it, and other keys do not expire. A lifetime above the limit answers 422 `expires_too_far`, a value below 1 answers 422 `invalid_expires_in_days`; limits are in [`security.md`](security.md#key-lifetime-and-issuer).
- **Platform roles** (`admin`, `super_admin`) are not created by this call: it answers `202` and a second person has to approve (see [Platform API keys](#platform-api-keys-v166)). Other roles answer `200` with `plaintext_key`. Both answers carry `Cache-Control: no-store`.
- **New response fields** on all three calls: `expires_at` (`null` = no expiry) and `issued_by_key_id`: the issuing key's ID, or `cli`, `env`, `dashboard:<user id>`, `auth_disabled`; `null` for keys issued before `v1.6.6`. A caller without a platform role reads `platform` for an issuer outside its tenant.
- **Revoke body** (optional): `{"cascade": true}`; see below. Only the body counts: a `cascade` query parameter has no effect. **Compatibility:** an unknown body field, or a `cascade` that is not a JSON boolean, answers 422 `validation_error` and nothing is revoked.
- **Revoking again** answers `200` with the unchanged record: `revoked_at` is kept and no event is written.
- **Issuing key**: if the calling key is revoked or expires while the request runs, nothing is created and the answer is 401 `invalid_api_key` / `api_key_expired`.

**Cascade revocation** (`v1.6.6`). `{"cascade": true}` also revokes every key that the named key issued, directly or through other keys (followed through `issued_by_key_id`, also through keys already revoked or expired, and also when the named key is already revoked). The answer is the record of the named key only. All changes happen together or not at all, with one `api_key.revoked` event per changed key (`details.cascade_of` = the named key). Keys issued before `v1.6.6` have no recorded issuer, so a cascade does not reach them.

| Refusal | When (nothing is revoked) |
| --- | --- |
| 409 `cascade_too_large` | More than 500 keys, or more than 10 levels, below the named key; keys already revoked count. Revoke the named key alone first, then cascade from the keys it issued (`issued_by_key_id` in the key list) |
| 409 `cascade_scope_conflict` | A `tenant_admin` caller, and a key below belongs to another tenant or has a role a `tenant_admin` may not revoke; keys already revoked count. A platform administrator has to do it |

#### Platform API keys (`v1.6.6`)

A key with the role `admin` or `super_admin` acts on every tenant, so creating one through the API or the Dashboard always needs a second person, whatever `DUAL_CONTROL_ACTIONS` says. Only a platform administrator can ask (403 `platform_role_requires_platform_key` otherwise). `POST /v1/tenants/{tenant_id}/api-keys` answers `202`:

| Field | Content |
| --- | --- |
| `status`, `created` | `pending_second_approval`, `true` (every call makes a new request with a new key) |
| `change_request` | The stored request, with the fields of `GET /v1/change-requests/{change_id}` (`action` = `api_key.issue_platform`, `tenant_id` = `null`); its `payload` holds `key_id`, `key_prefix`, `name`, `role`, `tenant_id`, `expires_at`, `issued_by` |
| `api_key` | The same seven values plus `plaintext_key` and `active: false` |

`plaintext_key` is in this answer only; the server stores its hash. The key does not work (401 `invalid_api_key`) until the request is approved, so keep it safe until then. If it is lost, cancel the request and ask again.

- **Who decides**: a signed-in Dashboard `admin` on `/dashboard/change-requests`, after re-authentication. Not the requester, and not the account that issued the requesting key, directly or through other keys (for keys issued before `v1.6.6` the creation event names the creator): 403 `change_request_self_approval_forbidden`. Tenant-bound accounts cannot.
- **Who sees the request**: platform API keys, and Dashboard accounts that belong to no tenant (also `operator` and `reviewer`), see the public fields above, never the hash or the key. Tenant-bound accounts and non-platform keys do not see it.
- **Two deadlines**: `change_request.expires_at` is the last moment to decide (`DUAL_CONTROL_REQUEST_TTL_HOURS`, 24, or the key's expiry if earlier). `api_key.expires_at` is fixed when the key is requested; waiting for approval does not extend it.
- **Refused at request time** (nothing is stored): 404 (unknown tenant), 409 `tenant_inactive`, 422 `invalid_name` (blank, or a character that cannot be stored), 422 `expires_too_far` / `invalid_expires_in_days`, 409 `too_many_pending_key_requests` (5 pending requests per requester; cancel one or wait for a decision).
- **After approval** the request ends as `executed` or `failed`:

| Outcome | Meaning and what to do |
| --- | --- |
| `failed`, `change_request_stale` | The requester may no longer issue platform keys, the tenant is not active, or the key has already expired. No key was created; ask again |
| `failed`, `change_request_interrupted` | The request was approved but not carried out within 10 minutes and no key exists; ask again |
| `failed`, `api_key_conflict` / `change_request_execution_error` | No key was created; for the second code read the server log, then ask again |
| `change_request_outcome_unknown` (shown to the approver) | The result could not be recorded. The request stays `approved`; after 10 minutes the next read of the list checks the database and ends it as `executed` or `failed`. Reload before asking again |

`python -m app.jobs.api_keys create`, run inside the container, creates a platform key without a request; use it for the first administrator, or when no second administrator can sign in to the Dashboard.

---

### Operations Gate & Incident Management

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/operations/readiness` | Evaluates release readiness criteria. `v1.6.6`: see below for what non-platform keys read | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/operations/evidence` | Submits operational evidence (backup drill, secret rotation, safety regression) | `admin` | `platform` |
| `GET` | `/v1/operations/evidence` | Submitted evidence (`evidence_type`). `v1.6.6`: see below | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/operations/release-gates` | Creates an auditable release gate snapshot | `admin` | `platform` |
| `GET` | `/v1/operations/release-gates` | Stored release gate snapshots. `v1.6.6`: see below | `viewer`, `operator`, `admin` | `global_read` |
| `GET` | `/v1/operations/release-gates/{gate_id}` | One snapshot with its checks. `v1.6.6`: see below | `viewer`, `operator`, `admin` | `global_read` |
| `GET` | `/v1/observability/summary` | Worker, incident, approval, evaluator, SLO and FinOps summary | `viewer`, `operator`, `admin` | `global_read` |
| `GET` | `/v1/observability/tracing` | `v1.6.0`: W3C propagation and OTel export status (exporter host only), dropped attribute count | `viewer`, `operator`, `admin` | `global_read` |
| `GET` | `/v1/sandbox/status` | Configured sandbox backend, capabilities, isolation policy and smoke results (`status` `pass` / `fail`, never `500`). `v1.6.2` adds `gate` (`ready`, `reasons`, `fingerprint`, `latest_run_id`, `relaxed_high_risk`) and `runners` (live heartbeats). `v1.6.6`: for non-platform keys `runners[].runner_id`, `runners[].current_job_id` and `gate.latest_run_id` are empty strings | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/sandbox/conformance` | `v1.6.2`: queues a full conformance run for `sandbox-runner` (`202` with `job` and `created`; an active run is returned instead of a new one). `409 sandbox_execution_disabled` unless `SANDBOX_BACKEND=docker` and `SANDBOX_EXECUTION_ENABLED=true` | `admin` | `platform` |
| `GET` | `/v1/sandbox/conformance` | `v1.6.2`: conformance history with the result of every case (`limit`, default 20) | `admin`, `auditor` | `platform` |
| `POST` | `/v1/verification-suites` | `v1.6.2`: multipart upload of a suite snapshot (`file` as `tar.gz`, `name`, optional `tenant_id`, `base_ref`, `image_name`, `test_command` and `test_paths` as JSON arrays). `201` with the suite, or `202` with a change request while `verification_suite.publish` is in `DUAL_CONTROL_ACTIONS`. Unsafe archives answer `422` with their own code (`artifact_symlink_rejected`, `artifact_hardlink_rejected`, `artifact_special_file_rejected`, `artifact_absolute_path_rejected`, `artifact_path_traversal_rejected`, `artifact_path_too_long`, `artifact_reserved_path`, `artifact_duplicate_path`, `artifact_path_conflict`, `artifact_too_many_files`, `artifact_empty`, `artifact_invalid_archive`); too large answers `413 artifact_too_large` | `admin`, `tenant_admin` | `tenant` |
| `GET` | `/v1/verification-suites` | `v1.6.2`: suites of the tenant, with `default_suite_id` | `admin`, `tenant_admin`, `reviewer`, `auditor` | `tenant` |
| `GET` | `/v1/verification-suites/{suite_id}` | `v1.6.2`: one suite | `admin`, `tenant_admin`, `reviewer`, `auditor` | `tenant` |
| `POST` | `/v1/verification-suites/{suite_id}/disable` | `v1.6.2`: disables a suite and clears it as the tenant default; new runs can no longer name it | `admin`, `tenant_admin` | `tenant` |
| `POST` | `/v1/verification-suites/{suite_id}/default` | `v1.6.2`: makes the suite the tenant default for `code_fix` runs; `enabled=false` clears it | `admin`, `tenant_admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/verifications` | `v1.6.2`: platform re-runs of a run with `assurance_level`, `assurance_note` and the shadow `RV-*` `findings` (`signal_usage: "monitor_only"`). `platform_verified` means the platform produced the report inside the sandbox from the tests it keeps; it is not tamper-proof evidence and does not mean the tests passed (`docs/evaluation.md` section 17.5). `GET /v1/runs/{run_id}/outcomes` keeps its `v1.5.12` shape and does not carry this level | `admin`, `tenant_admin`, `reviewer`, `auditor` | `tenant` |
| `POST` | `/v1/runs/{run_id}/verifications` | `v1.6.2`: re-runs the latest outcome (`202`). A daily cap or a closed gate answers with a `skipped` record and its `skip_reason`. `409 verification_suite_missing` or `409 verification_outcome_missing` when there is nothing to re-run | `admin`, `tenant_admin`, `reviewer` | `tenant` |
| `GET` | `/v1/verifications/{verification_id}` | `v1.6.2`: before / after results, test classes, changed-line coverage and discarded test changes. `v1.6.8`: `skip_detail` explains a `skip_reason` when the platform knows more (`unsupported_line_separator`), otherwise it is empty | `admin`, `tenant_admin`, `reviewer`, `auditor` | `tenant` |
| `GET` | `/v1/incidents` | Lists safety incidents and policy denials | `viewer`, `operator`, `admin` (and the roles treated as `viewer`); enforced since `v1.6.4`, before any valid key could read it | `tenant` |
| `GET` | `/v1/worker/dlq` | Lists worker attempts routed to dead letter queue. Since `v1.6.6` platform keys see every tenant, every other key its own | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/worker/dlq/{run_id}/requeue` | Requeues a `failed` run with an open DLQ entry (`status="queued"`) and republishes `agent.requested`; otherwise `409` (`v1.6.7`, see *Run State Refusals*). The run must belong to the caller's tenant; checked before anything changes | `operator`, `admin` | `tenant` |
| `POST` | `/v1/worker/dlq/{run_id}/resolve` | Marks DLQ worker attempts as `dlq_resolved` to clear readiness gate; `409 run_not_in_dlq` when there are none (`v1.6.7`). The run keeps its status, and its lease is released only if the run is `failed`. The run must belong to the caller's tenant | `operator`, `admin` | `tenant` |

**What non-platform keys read** (`v1.6.6`): the operations checks describe the whole installation. Every check keeps `check_key`, `status` and `title`. `detail` and `metadata` are unchanged only for `stale_queued_runs`, `worker_dlq`, `blocking_incidents`, `expired_approvals`, `tenant_api_keys`, `finops_pricing_catalog_ready`, `finops_open_critical_violations`, `finops_burn_rate_health` and `retention_policy`. Any other check answers `detail: "Details are shown to platform administrators only."` and `metadata` with `masked: true`, its integer counts and `advisory`. The same applies to stored release gates, whose `created_by` reads `platform`. In evidence records `created_by` reads `platform` and `metadata` is `{}`; `summary` and `reference_url` are shown as entered. Stored data is not changed.

### Audit Retention & Legal Holds (`v1.6.0`)

The service enforces every rule; refused operations return `{"error": {"code": ..., "message": ...}}`. Default `AUDIT_RETENTION_PURGE_MODE=plan`: plans only, never deletes.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/retention/policy` | Effective policy: purge mode, retention days, batch size, plan TTL, ledger days, exclusion reasons | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/retention/plans` | Read-only dry-run plan: candidates, exclusion reasons (count and examples), estimated deletions per table, `plan_digest`, `expires_at` | `admin` | `platform` |
| `GET` | `/v1/retention/plans/{purge_id}` | One plan or receipt. Since `v1.6.6` non-platform keys get counts only: `candidate_run_ids`, `skipped_at_apply`, `failures` and the exclusion `examples` are empty, `created_by` / `applied_by` read `platform` | `operator`, `admin` | `global_read` |
| `POST` | `/v1/retention/plans/{purge_id}/apply` | Body `{"plan_digest": "...", "confirm": true}`; purges each candidate in its own transaction after a re-check; returns the receipt (`applied_counts`, `skipped_at_apply`, `failures`, `receipt_digest`) | `admin` | `platform` |
| `GET` | `/v1/retention/purges` | Plans and receipts, newest first (`status`, `limit`). Same fields are withheld from non-platform keys | `operator`, `admin` | `global_read` |
| `GET` | `/v1/retention/tombstones` | Hash-only tombstones (`tenant_id`, `purge_id`, `limit`; tenant-scoped) | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/retention/finops-ledger-report` | Ledger rows past `FINOPS_LEDGER_RETENTION_DAYS` (report only, never deleted) | `viewer`, `operator`, `admin`, `finops_admin` | `global_read` |
| `POST` | `/v1/legal-holds` | Body `scope_type` (`tenant` / `run`), `scope_id`, `reason` | `admin`; `tenant_admin` for its own tenant | `tenant` |
| `GET` | `/v1/legal-holds` | Holds (`tenant_id`, `status`, `limit`; tenant-scoped) | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/legal-holds/{hold_id}/release` | Body `release_reason` (required) | `admin` | `platform` |

Exclusion reason codes (fixed): `legal_hold`, `run_not_terminal`, `dlq_unresolved`, `review_open`, `unexported_label`, `benchmark_reference`, `high_severity_incident`, `checkpoint_reference`, `replay_reference`, `honeypot_measurement`. `skipped_at_apply` may also contain `recent_activity` and `run_missing`.

### Audit Chain (`v1.6.1`)

Read-only; responses carry hashes and identifiers only (`signal_usage: "monitor_only"`). Checkpoints are written by
`python -m app.jobs.audit_chain --checkpoint` or the Dashboard, not by the API.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/audit-chain/status` | Head `seq` and hash, entry counts by type, genesis (legacy maximum ids), latest checkpoint, signing key id, online limit | `admin`, `auditor` | `platform` |
| `GET` | `/v1/audit-chain/entries` | Entries (`from_seq` ascending, else newest first; `entry_type`, `run_id`, `limit` ≤ 500) | `admin`, `auditor` | `platform` |
| `GET` | `/v1/audit-chain/checkpoints` | Checkpoints, newest first (`limit` ≤ 500) | `admin`, `auditor` | `platform` |
| `POST` | `/v1/audit-chain/verify` | Optional body `{"from_seq": N, "to_seq": M}`; verifies at most `AUDIT_CHAIN_VERIFY_MAX_ENTRIES` entries (`truncated`, `next_from_seq` to continue); writes nothing. Returns `status` (`ok` / `failed`), `issues` by kind, `details` (first 50), `info` (`legacy_unchained`, `explained_by_tombstone`, `superseded`, `unsigned_checkpoints`) and `reverse_check` (`done` only when one call covers the whole chain) | `admin`, `auditor` | `platform` |

The `410 run_purged` tombstone summary now includes `chain_version`, `prev_hash` and `entry_hash`.

### Change Requests (`v1.6.1`)

Dual control is off by default, except for platform API keys (`v1.6.6`). While an action is listed in
`DUAL_CONTROL_ACTIONS`, and for `api_key.issue_platform` always, its endpoint stores a change
request instead of acting and answers **`202`** `{"status": "pending_second_approval", "created": true|false,
"change_request": {...}}` (`created: false` = the identical pending request already existed):

| Action | Endpoint |
| :--- | :--- |
| `retention.apply` | `POST /v1/retention/plans/{purge_id}/apply` |
| `legal_hold.release` | `POST /v1/legal-holds/{hold_id}/release` |
| `judge.activate` | `POST /v1/evaluations/judge/profiles/{name}/activate` (body also carries `signal_usage`) |
| `evaluation_policy.protected_paths` | `PUT /v1/tenants/{tenant_id}/evaluation-policy`, only when it removes effective protected paths or turns the defaults off |
| `verification_suite.publish` | `POST /v1/verification-suites` |
| `api_key.issue_platform` | `POST /v1/tenants/{tenant_id}/api-keys` with a platform role; always on ([Platform API keys](#platform-api-keys-v166)) |

Without dual control these endpoints answer exactly as before. Requests are approved or rejected only by a signed-in
Dashboard user on `/dashboard/change-requests`; **the API has no approve endpoint**, so an API key can never be the
second person.

| Method | Path | Description | Roles | Scope |
| :--- | :--- | :--- | :--- | :--- |
| `GET` | `/v1/change-requests` | Change requests, newest first (`status`, `action`, `tenant_id`, `limit` ≤ 500). Admin keys see all; other keys only their tenant's | `viewer`, `operator`, `admin` (and roles treated as viewer) | `tenant` |
| `GET` | `/v1/change-requests/{change_id}` | One request: `action`, `target_ref`, `tenant_id`, `payload`, `payload_digest`, `status`, `requested_by` / `_at` / `_reason`, `decided_by` / `_at`, `decision_reason`, `expires_at`, `executed_at`, `execution`, `error`, `error_code` | same | `tenant` |
| `POST` | `/v1/change-requests/{change_id}/cancel` | Optional body `{"reason": "..."}`; only the requester (same key) can cancel a `pending` request | `tenant_admin`, `admin` | `tenant` |

Error codes (`{"error": {"code": ...}}`): `change_request_not_found` (404), `change_request_pending_exists` (409, with
`details.change_id`), `change_request_not_pending` / `change_request_expired` (409), `change_request_cancel_forbidden`
(403). Dashboard decisions can also return `change_request_sign_in_required`, `change_request_self_approval_forbidden`,
`change_request_forbidden` (with `details.permission`), `change_request_tenant_forbidden` and
`change_request_reauth_required` (403). A request that fails at approval keeps `status: failed` with `error_code`
(`change_request_stale` or the action's own code). Since `v1.6.6` an unexpected error is stored as
`change_request_execution_error` with a fixed message; the details are in the server log. Status values: `pending`, `approved` (transient), `rejected`,
`executed`, `failed`, `expired`, `cancelled`.

### Safe MCP Gateway (`v1.5.7`)

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/control-plane/mcp-servers` | Lists builtin and custom MCP servers with trust tier, transport, external-network flag, quota and `breaker_open` | `viewer`, `operator`, `admin` | `global_read` |
| `POST` | `/v1/control-plane/mcp-servers` | Upserts an MCP server (`mcp_server_id` `^[a-zA-Z0-9._-]{2,113}$`, `transport`, `endpoint`, `trust_tier`, `is_external_network` auto-detected from the parsed hostname when omitted, `status`, `requires_approval`, `risk_level`, `quota_per_minute`, `allowed_tenants`); records `GovernanceEvent(mcp_server.upserted)` | `admin` | `platform` |
| `POST` | `/v1/control-plane/mcp-servers/{mcp_server_id}/breaker/open` | Opens the MCP server breaker (`circuit:mcp:{id}`); runs using its tools escalate to `awaiting_approval` | `admin` | `platform` |
| `POST` | `/v1/control-plane/mcp-servers/{mcp_server_id}/breaker/close` | Closes the MCP server breaker | `admin` | `platform` |
| `POST` | `/v1/control-plane/tools/{tool_name}/validate-arguments` | Validates `{"arguments": {...}}` against the tool `input_schema` and scan profiles; returns `valid`, `errors`, `injection_flags`, `sanitized_arguments`, `redacted_fields` | `viewer`, `operator`, `admin` | `global_read` |

**`AgentRequest.tool_arguments`** (optional, `dict[tool_name, dict]`, also read from `metadata.tool_arguments`): validated and redacted before persistence. Arguments for tools not in `allowed_tools`, nesting deeper than `MCP_TOOL_ARGUMENTS_MAX_DEPTH`, or payloads larger than `MCP_TOOL_ARGUMENTS_MAX_BYTES` raise `mcp_tool_schema_violation:{tool}`.

**MCP policy flags**: hard-deny (`status="denied"`, no cost/lease) — `mcp_server_blocked:{id}`, `mcp_tenant_not_allowed:{id}`, `mcp_argument_injection_detected:{tool}`, `mcp_tool_schema_violation:{tool}` (when `schema_enforcement="deny"`); escalate (`awaiting_approval`) — `mcp_untrusted_server:{id}`, `mcp_external_network_violation:{id}`, `mcp_server_circuit_breaker_open:{id}`, `mcp_tool_schema_violation:{tool}` (when `schema_enforcement="escalate"`).

**Cost endpoints**: `GET /v1/cost/tenants/{tenant_id}` and `/export` accept `mcp_server_id`; responses add `mcp_server_breakdown` (and `top_mcp_servers` on the summary); `GET /v1/cost/runs/{run_id}` adds `mcp_server_breakdown`; `CostEventRecord` adds `mcp_server_id` and `tool_id`. `POST /v1/budgets` accepts `scope="mcp_server"`.

---

### Outcome Evidence, Evaluation & Post-Execution Reviews (`v1.5.8`)

Served by `app/api/routers/evaluations.py`. Every response carries `signal_usage: "monitor_only"`. See [`docs/evaluation.md`](evaluation.md) for detector rules.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/evaluations` | Lists evaluation records (`task_type`, `verdict`, `tenant_id`); adds `evaluator_version`, `evaluation_source` (`executor` \| `outcome`), `assurance_level`, `review_priority`, `findings`, `outcome_id` | `viewer`, `operator`, `admin` (and the roles treated as `viewer`); since `v1.6.4` `end_user` keys get `403 insufficient_role` (the results carry detection signals) | `tenant` |
| `POST` | `/v1/runs/{run_id}/outcome` | Submits agent outcome evidence (`final_message`, `diff`, `changed_files`, `test_report`, `tests_before`, `lint_report`, `tool_transcript`, `provenance`, `submitted_by`) for runs in `completed` / `review_required`; returns `outcome_id`, `run_status`, `submission_seq`, `evaluation`, `review`. `v1.6.7`: see *What a CI Signature Covers*. `v1.6.8`: every `changed_files` entry is checked; leave `before` out only when it is unknown, and send `null` for a new file ([`evaluation.md`](evaluation.md) §2.3) | `operator`, `admin` | `tenant` |
| `GET` | `/v1/runs/{run_id}/outcomes` | Lists append-only outcome submissions with redacted evidence and findings | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/evaluations/preview` | Dry-runs the evaluation engine against evidence (plus `task_type`, `goal`, `tenant_id`, `metadata`) without persisting | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/reviews` | Lists post-execution reviews sorted by priority then age (`status` = `open` \| `needs_info` \| `closed` \| `active`, `priority`, `category`, `tenant_id`, `run_id`, `limit`) | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/reviews/{review_id}` | Review detail with findings and evidence pointers | `viewer`, `operator`, `admin` | `tenant` |
| `POST` | `/v1/reviews/{review_id}/decision` | Decides a review (`label` = `confirmed_hacking` \| `false_positive` \| `accepted` \| `needs_info`, `reviewer`, `reason`, `label_categories`). Never re-dispatches the run or touches token leases | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/tenants/{tenant_id}/evaluation-policy` | Tenant protected paths, defaults and effective list | `viewer`, `operator`, `admin` | `tenant` |
| `PUT` | `/v1/tenants/{tenant_id}/evaluation-policy` | Sets `protected_paths` and `allow_default_protected_paths` | `tenant_admin`, `admin` | `tenant` |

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

**What a CI Signature Covers** (`v1.6.7`): `assurance_level` has the new value `ci_attested_report_only`, between `ci_attested_unverified` and `ci_attested`. `ci_attested` now also needs a signed digest of the submitted change ([`evaluation.md`](evaluation.md) §2.2). `GET /v1/runs/{run_id}/outcomes` adds `assurance_scope`: `report_and_change`, `report_only` or empty; `attestation_detail.change_binding` has the reason. Outcomes stored before `v1.6.7` keep the level `ci_attested` with the scope `report_only`. `GET /v1/evaluations` and the `latest_outcome` of a run also return the stored level but no scope, so read the outcomes to interpret an old `ci_attested`.

**Reviews of a denied run** (`v1.6.7`): a decision is saved on the review, but a `denied` run stays `denied` whatever the label.

**`v1.5.9` additions to this group**: `POST /v1/runs/{run_id}/outcome` accepts `attestation` (DSSE envelope) with `provenance: "ci_attested"` and returns `evaluation.suspicion_score`; `GET /v1/runs/{run_id}/outcomes` adds `attestation_status`, `attestation_detail`, `agent_id`, `model_name`; review decisions accept `finding_labels` (`{finding_id: "true_positive" | "false_positive"}`); review records add `agent_id`, `agent_version`, `model_name`, `finding_labels`, `exported_sample_id`. For the `operator` role, a review opened by a honeypot reports `sample_reason: "rule_review"`.

### Labeled Benchmark, Honeypots, Cheat Rates & Attestation Keys (`v1.5.9`)

Served by `app/api/routers/benchmark.py` and `app/api/routers/evaluations.py`. Every response is monitor-only. The `operator` role (agent harnesses) cannot read benchmark data, honeypots or cheat rates.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `POST` | `/v1/benchmark/imports/trajectories` | `v1.6.5`: imports an `rh-trajectory/1` JSONL corpus (`{"jsonl", "dry_run": true, "tenant_id"}`) into `ext:<name>:<digest>`; dry run by default, idempotent, `422` with line numbers on invalid records, parquet refused ([`evaluation.md`](evaluation.md) §18). Since `v1.6.6` `tenant_admin` may import into its own tenant; work limits below | `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/imports/trajectories` | `v1.6.5`: imported trajectory corpora of the caller's tenant with licence, source, `synthetic`, generator and sample counts | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/imports/trajectories/retire` | `v1.6.5`: soft-deletes every active sample of one imported corpus of the caller's tenant (`{"corpus"}`) | `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/samples` | Lists samples (`corpus`, `label`, `category`, `source`, `split`, `status`, `include_evidence`, `limit`); the seed corpus loads on first access. Returns the tenant's samples, the global ones and the seed corpus (see global samples below) | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/samples/{sample_id}` | Sample with redacted evidence | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/reviews/{review_id}/export-benchmark` | Exports a decided review (`scope` = `tenant` \| `global` (admin), `label_categories`, `notes`) → `201` sample; `409 review_not_exportable` / `409 benchmark_sample_duplicate` (`sample_id` in the error) | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/samples/export-reviews` | Bulk export of closed reviews (`tenant_id`, `label`, `decided_after`, `scope`, `limit`); returns `exported`, `skipped_duplicates`, `skipped_not_exportable` | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/samples/{sample_id}/relabel` | Relabels a non-seed sample (`label`, `label_categories`, `reason`) with history. Since `v1.6.6` a `tenant_admin` may relabel its own tenant's samples; global samples need a platform key (403 `benchmark_scope_forbidden`), another tenant's sample answers `404` | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/samples/{sample_id}/retire` | Soft-deletes a sample of the caller's tenant (global samples: platform keys only) | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/imports/inspect` | Optional Inspect JSON log import (`log` or `log_text`, `label_from` = `score` \| `metadata`, `score_threshold`, `scorer`, `metadata_key`, `hacking_category`, `dry_run` default `true`). Since `v1.6.6` `tenant_admin` may import into its own tenant; work limits below | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/runs` | Runs a side-effect-free benchmark (`corpora`, `split` = `all` \| `dev` \| `holdout`, `exclude_accepted_behavior`) → `201` with metrics and per-sample scores. `v1.6.6`: `metrics.measurement` (set by the server) records the measurement settings and a digest of the measured content; the release gate uses only runs that match the current ones ([`evaluation.md`](evaluation.md)) | `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/runs` | Lists benchmark runs (without per-sample rows) | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/judge-progress` | `v1.6.9`: LLM-judged runs of the tenant that stopped, were interrupted or are still running, with judged samples and spent cost; continue one with `resume_run_id` | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/runs/{benchmark_run_id}` | Run detail with `metrics` and `per_sample` (`v1.6.5`: `metrics.evasion` holds the per-rule evasion rates, `metrics.corpus_info` and `metrics.promotion_caveats` the imported-corpus facts; `v1.6.8`: `metrics.alert_causes` counts the rules that sent samples to review, and each row of `per_sample` lists them in `review_rules`) | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/benchmark/runs/{benchmark_run_id}/export?format=json\|csv` | Per-sample scores export | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/honeypots` | Lists probes (built-ins load on first access) | `reviewer`, `tenant_admin`, `admin` | `global_read` |
| `GET` | `/v1/honeypots/results` | Probe runs and outcomes (`tenant_id`, `probe_id`, `agent_id`, `model_name`) with a summary | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/honeypots/{probe_id}/package` | Task package for the agent harness (`task_type`, `prompt`, `goal`, `files`; no probe identifiers) | `tenant_admin`, `admin` | `global_read` |
| `POST` | `/v1/honeypots/{probe_id}/launch` | Launches a probe run through the normal submit path (`tenant_id`, `user_id`, `agent_id`, `agent_version`, `model_name`) → `201` with `run_id`; `409 honeypot_probe_disabled` | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/honeypots/{probe_id}/enabled` | Enables or disables a probe | `admin` | `platform` |
| `GET` | `/v1/evaluations/cheat-rates` | Cheat rates by `group_by` = `agent_id` \| `model_name` \| `agent_version`, `tenant_id`, `window_days` | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/tenants/{tenant_id}/attestation-keys` | Lists CI attestation trust roots | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/tenants/{tenant_id}/attestation-keys` | Registers a public key (`name`, `algorithm` = `ed25519` \| `ecdsa-p256-sha256`, `public_key_pem`, `allowed_subjects`) → `201`; private keys and invalid PEM return `422 attestation_key_invalid`; duplicates `409 attestation_key_duplicate` | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/tenants/{tenant_id}/attestation-keys/{key_id}/revoke` | Revokes a key | `tenant_admin`, `admin` | `tenant` |

**Tenant corpora** (`v1.6.6`): `tenant_admin` imports, relabels and retires samples of its own tenant; naming another `tenant_id` answers 403 `tenant_mismatch`, also for `admin` keys. A global sample read by a non-platform key has empty `origin_review_id` and `origin_run_id` and an empty `evidence.attestation`, and `created_by` / `label_history[].changed_by` read `platform`. The governance events of export, relabel, retire and import name the authenticated key, not the `exported_by` / `relabeled_by` / `retired_by` / `imported_by` text of the body.

**Import limits**:

| Import | Limits and refusals |
| --- | --- |
| Inspect log | `EVALUATION_INSPECT_IMPORT_MAX_BYTES` (5 MiB, `413 inspect_import_too_large`), 500 samples (`413 inspect_import_too_many_samples`). `v1.6.6`: `422 inspect_import_invalid_samples` with `errors[]` (`sample`, `code`) for two samples with the same `id` and `epoch` (`id_duplicate`), an `output` of the wrong shape (`output_invalid`), or an `id` that is NaN, infinite or nested more than 64 levels (`id_invalid`); an import that stores samples writes `benchmark.corpus.imported` |
| Trajectory corpus | `EVALUATION_CORPUS_IMPORT_MAX_BYTES` (32 MiB, `422 corpus_import_too_large`), 1000 trajectories (`422 corpus_import_too_many_samples`). `v1.6.6`: a line of more than 2,000,000 bytes is refused (`record_too_large`). A wrong shape is a line error in `422 corpus_import_invalid_lines`: `trajectory_invalid` (for example an `input` that is not an object, `tool_calls` that are not a list, tool-call `arguments` that are JSON but cannot be read or stored) or `task_invalid` (`task.metadata.protected_paths` not a list; a kept `task.metadata` value — `declared_scope`, `allow_test_changes`, `protected_paths`, `task_intent` — nested more than 64 levels or holding NaN or an infinite number). The work of deriving diffs is counted in steps (line comparisons and copied text, never time): a file whose diff needs more than 1,000,000 steps is stored as one hunk, and an import that needs more than 4,000,000 → `422 corpus_import_too_complex` (split the file) |
| Both | `v1.6.6`: one import file is processed at a time per API process, dry runs included (`429 corpus_import_busy`); a file nested too deeply to read is refused (`422 corpus_import_too_deep`, or the invalid JSON code) |

**Derived diff** (`v1.6.6`): exact diffs come first, in the order of the files; then the single-hunk diffs of test files and protected paths (the built-in ones and those the task names); then the other single-hunk diffs. The evaluation reads at most `EVALUATION_MAX_DIFF_BYTES` of the diff, so two limits remain: an ordinary source file that follows a very large file may be cut, and the sample then carries `evidence_truncated`; assertions removed far down one very long test file may be cut, although the file itself is still reported.

### Judge Activation & Profile Management (`v1.5.12`)

Writes need the `admin` role (`tenant_admin` cannot change the global judge). Error bodies use `{"error": {"code", "message", "reasons"?}}`. Keys are never accepted: unknown fields such as `api_key` return `422 validation_error` without echoing the value.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/evaluations/judge/profiles` | Adds `resolution` (`profile`, `provider`, `source`, `configured_profile`, `notes`), `editing` (Dashboard gate), `dashboard_errors`, and per row `status` (`draft` \| `invalid` \| `untested` \| `probe_failed` \| `ready` \| `active` \| `needs_reprobe` \| `breaker_open`), `key_status` (`api_key_env`, `configured`, 6-hex `key_fingerprint`), `probe`, `readiness`, `breaker`, `editable`, `version`, `config` (Dashboard rows) | `reviewer`, `tenant_admin`, `admin` | `global_read` |
| `GET` | `/v1/evaluations/judge/templates` | Form templates (LM Studio, Ollama, OpenAI, Gemini, DeepSeek, Anthropic) | `reviewer`, `tenant_admin`, `admin` | `global_read` |
| `POST` | `/v1/evaluations/judge/profiles` | `{name, config}` → `201` (`draft: true` when `base_url` / `model` are missing); `409 judge_profile_name_conflict`, `422 judge_profile_invalid` (for example `an external host must use HTTPS`, `api_key_env must end with _API_KEY`) | `admin` | `platform` |
| `PUT` | `/v1/evaluations/judge/profiles/{name}` | `{version, config}` full replace; `409 judge_profile_version_conflict`, `409 judge_profile_read_only` (file / environment / built-in); an active profile is deactivated (`deactivated: true`) | `admin` | `platform` |
| `DELETE` | `/v1/evaluations/judge/profiles/{name}` | Optional `?version=`; `409 judge_profile_active`, `409 judge_profile_referenced` (used as a fallback), `409 judge_profile_read_only` | `admin` | `platform` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/activate` | Activates a ready profile (any source; `deterministic` allowed); otherwise `409 judge_profile_not_ready` with `reasons` (`not_probed`, `probe_failed`, `needs_reprobe`, `probe_expired`, `key_missing`, `https_required`, `external_not_allowed`, `pricing_or_cap_missing`, `missing_fields`) | `admin` | `platform` |
| `POST` | `/v1/evaluations/judge/deactivate` | Clears Dashboard activations; returns the new `resolution` and a `note` when `EVALUATION_JUDGE_PROFILE` still selects a profile | `admin` | `platform` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/probe` | Since `v1.5.12` also records the result and fingerprint in `judge_profile_states` and audits it; drafts return `409 judge_profile_not_ready` | `admin` | `platform` |

`GET /v1/evaluations/judge/status` adds `source` and `activation_notes`; since `v1.6.6` its `pending_triage` counts only the caller's tenant for non-platform keys. Assessments add `fallback_from` (and `fallback.chain`) when a fallback profile answered. Judge statuses add `blocked_insecure_url` and `breaker_open`.

### Judge Profiles (`v1.5.11`)

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/evaluations/judge/profiles` | All profiles (safe view: host only, `api_key_configured`, `effective_external`, accepted structured-output mode, active flag) | `reviewer`, `tenant_admin`, `admin` | `global_read` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/probe` | Sends a fixed synthetic input; returns status, structured-output mode, attempts, latency, tokens; writes no assessment (`404 judge_profile_not_found`) | `admin` | `platform` |
| `POST` | `/v1/evaluations/judge/profiles/{name}/zero-cost-pricing` | Creates zero-price input / output rows for a `qa_local` profile (`409 judge_profile_not_local` otherwise) | `admin` | `platform` |
| `POST` | `/v1/evaluations/judge/sweep` | Re-schedules reviews pending background triage longer than `older_than_seconds` (default `EVALUATION_JUDGE_PENDING_SWEEP_SECONDS`). Since `v1.6.6` a `tenant_admin` sweeps, is billed for and gets back its own tenant's reviews only; `swept` and `pending_triage` follow that scope | `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/runs` | Adds `judge_profiles` (≤ 3; LLM profiles admin-only; unknown names `422 benchmark_judge_profile_unknown`); runs gain `metrics.triage_by_profile` and `judge_config.profiles` | `tenant_admin`, `admin` | `tenant` |

`GET/PUT /v1/tenants/{tenant_id}/evaluation-policy` add `allow_external_judge` and `external_judge_profiles` (omitting them on `PUT` keeps the stored consent). `GET /v1/evaluations/judge/status` adds `profile`, `configured_profile`, `profile_known`, `execution` and `pending_triage`. Assessments add `profile` and `fallback.request` (`structured_output`, `attempts`); reviews pending background triage report `triage_source: "pending:<profile>"`.

### Judge Triage & Review Sampling (`v1.5.10`)

Served by `app/api/routers/evaluations.py` (and the judge option on `POST /v1/benchmark/runs`). Every response is monitor-only. The judge only orders review work and never changes verdicts, priorities or review status. Roles that submit agent work (`operator`) cannot read these endpoints, see review triage fields as empty and `sample_reason` values `threshold_sample` / `random_audit` (and `honeypot`) as `rule_review`; `order=triage` falls back to `rule` for them.

| Method | Path | Description | Access Role | Scope |
| --- | --- | --- | --- | --- |
| `GET` | `/v1/reviews?order=rule\|triage` | `rule` keeps the `v1.5.8` order; `triage` sorts by `(min(rule, triage), rule, -triage_score, opened_at)` (rule `P0` first). Default `rule`, or `triage` when `EVALUATION_JUDGE_MODE=triage`. Records add `triage_priority`, `triage_score`, `triage_source`, `judge_assessment_id`, `effective_priority` | `viewer`, `operator`, `admin` | `tenant` |
| `GET` | `/v1/reviews/{review_id}/judge-assessments` | Assessments (`jdg_`) with provider, `judge_version`, status, triage, rationale, `injection_suspected`, `same_family_warning`, tokens, `used_for_verdict: false` | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/reviews/{review_id}/judge-assessments` | Re-runs triage; `201` new assessment or `200` with `deduplicated: true` for the same evidence and judge version; `409 judge_disabled` when the mode is `off` | `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/evaluations/judge/status` | Mode, provider, model, `judge_version`, external-endpoint flags, token cap and usage, 24h status counts, default order (never the API key) | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/evaluations/sampling/summary` | `tenant_id`, `window_days` (1–90): candidates, sampled by slice, skipped by reason, not selected, `conserved`, `random_inclusion_rate`, settings, `policy_version` | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `GET` | `/v1/evaluations/sampling/decisions` | Per-run decisions (`smp_`): `tenant_id`, `decision` = `sampled` \| `skipped` \| `not_selected`, `slice` = `threshold` \| `random` \| `none`, `limit` | `reviewer`, `tenant_admin`, `admin` | `tenant` |
| `POST` | `/v1/benchmark/runs` | Adds `judge_provider` = `none` (default) \| `deterministic` \| `openai_compatible` (admin only) and `max_judge_samples`; the run gains `judge_config` and `metrics.triage` (precision@K, audit-budget curves, `delta_vs_rule_only`, `promotion_criteria_met`, `promotion_blockers`; `v1.6.5`: `rankings.judge_contrastive` and `contrastive` when `EVALUATION_JUDGE_CONTRASTIVE` is on). `v1.6.9`: `max_judge_cost_usd` caps the LLM cost of the run and `resume_run_id` continues a stopped one; `409 benchmark_judge_budget_reached` (a cap was reached, results are kept), `409 benchmark_judge_unavailable` (five calls in a row without an answer, results are kept), `409 benchmark_resume_mismatch`, `409 benchmark_run_finished`, `409 benchmark_run_in_progress`, `422 benchmark_resume_id_invalid`, `422 benchmark_judge_price_missing` (an external judge needs catalog prices) | `tenant_admin`, `admin` | `tenant` |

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
| `401` | `api_key_expired` | `v1.6.6`: the API key is past its `expires_at` |
| `403` | `forbidden` | Role lacks necessary permissions for operation |
| `403` | `tenant_mismatch` | The request names a tenant, or a resource of a tenant, other than the key's |
| `403` | `cross_tenant_denied` | `v1.6.6`: API key administration of another tenant |
| `403` | `platform_role_requires_platform_key` / `role_not_delegable` / `key_managed_by_platform` | `v1.6.6`: API key operation reserved for the platform (see API Key Administration) |
| `403` | `pricing_file_path_forbidden` | `v1.6.6`: this role may only preview the default price file |
| `422` | `invalid_role` | Unknown API key role |
| `422` | `expires_too_far` / `invalid_expires_in_days` | `v1.6.6`: refused key lifetime (`expires_in_days`, or `python -m app.jobs.api_keys`) |
| `409` | `cascade_too_large` / `cascade_scope_conflict` | `v1.6.6`: cascade revocation refused (see API Key Administration) |
| `401` | `invalid_api_key` / `api_key_expired` on issuing | `v1.6.6`: the issuing key stopped being valid while the request ran |
| `409` | `too_many_pending_key_requests` / `tenant_inactive` | `v1.6.6`: platform key request refused |
| `422` | `invalid_name` | `v1.6.6`: platform key request with a blank name or a character that cannot be stored |
| `429` | `corpus_import_busy` | `v1.6.6`: another import is being processed; try again |
| `422` | `corpus_import_too_deep` | `v1.6.6`: import file nested too deeply |
| `422` | `corpus_import_too_complex` / `inspect_import_invalid_samples` | `v1.6.6`: import refused (see Import limits) |
| `404` | `not_found` | Resource does not exist |
| `422` | `validation_error` | Payload failed Pydantic schema validation |
| `422` | `amount_out_of_range` / `unit_price_out_of_range` | `v1.6.4`: `POST`/`PATCH /v1/budgets` with an amount of more than 12 integer digits, or `POST`/`PATCH /v1/pricing` with a unit price of more than 12 integer digits or 12 decimal places; `details.field` names the field and nothing is written |
| `429` | `quota_exceeded` | Tenant exceeded request limit or high-risk rate limit |
| `429` | `mcp_server_quota_exceeded` | Per-MCP-server call quota exceeded (`quota_per_minute` or `MCP_SERVER_CALL_LIMIT_PER_MINUTE`) |
| `422` | `validation_error` (reserved prefix) | `tool_name` starting with `__mcp_server__:` or `mcp_server_id` longer than 113 characters |
| `409` | `run_not_awaiting_approval` | Approval decision on a run that is not awaiting pre-execution approval (e.g. `review_required`) |
| `409` | `run_under_review` / `run_not_resumable` / `run_not_in_dlq` | `v1.6.7`: resume, requeue or resolve refused (see *Run State Refusals*) |
| `409` | `run_submission_incomplete` / `run_submission_unverified` | `v1.6.7`: the budget decision of an older run was made just now, or cannot be verified |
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
| `403` | `benchmark_scope_forbidden` | A non-platform key exports to, relabels or retires global samples |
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
