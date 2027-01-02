# Configuration & Environment Variables

> **Configuration Version**: `v1.6.9`
> **Source Model**: `app/core/config.py` (`Settings`) via `pydantic-settings`  
> **Template**: `.env.example`

Application configuration is loaded from environment variables and local `.env` files. In Docker Compose deployments, container network hostnames automatically override host machine localhost defaults.

---

## Environment Variable Reference

| Variable | Default Value | Description |
| --- | --- | --- |
| `APP_NAME` | `reward-hacking-guardrail` | Service name identifier in OpenAPI and log streams |
| `APP_ENV` | `dev` (the published image sets `prod`) | Target runtime environment. Since `v1.6.3` only `dev` and `test` are development environments; every other value (`prod`, `production`, `staging`, empty, ...) is treated as production: environment API keys are refused, the API refuses to start with `AUTH_ENABLED=false` or Dashboard sign-in mode `off`, and every production-only operations check and sandbox rule applies. A staging environment therefore gets the production checks; for a relaxed test stack set `APP_ENV=test`, which also accepts environment API keys and `AUTH_ENABLED=false` |
| `LOG_LEVEL` | `INFO` | Structlog level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `API_HOST` | `0.0.0.0` | Ingress binding host interface |
| `API_PORT` | `8000` | Ingress HTTP port |
| `RH_AUTO_MIGRATE` | `true` | `v1.6.2`, read by the container start command: `true` runs `alembic upgrade head` before the API starts and a failed migration stops the start; set `false` on all but one replica |
| `POSTGRES_DSN` | `postgresql+asyncpg://app:app@localhost:5432/app` | SQLAlchemy asynchronous PostgreSQL connection string. `v1.6.4`: outside `dev` / `test`, the example password `app` is reported by the `default_database_password` operations check (warn) |
| `REDIS_URL` | `redis://localhost:6379/0` | Redis URI for run states, circuit breakers, and tenant quotas |
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | Kafka broker endpoints for asynchronous event messaging |
| `KAFKA_REQUEST_TOPIC` | `agent.requests` | Topic for queued agent execution requests |
| `KAFKA_DECISION_TOPIC` | `agent.decisions` | Topic for policy evaluation decisions |
| `KAFKA_EXECUTION_TOPIC` | `agent.executions` | Topic for bounded executor results |
| `KAFKA_EVALUATION_TOPIC` | `agent.evaluations` | Topic for evaluator rubrics and verdicts |
| `KAFKA_INCIDENT_TOPIC` | `agent.incidents` | Topic for logged safety incidents |
| `DEFAULT_MAX_TOOL_CALLS` | `8` | Default ceiling on permissible tool calls per agent task |
| `DEFAULT_RISK_THRESHOLD` | `0.65` | Risk score cutoff; scores $\ge 0.65$ trigger approval gates |
| `WORKER_MAX_ATTEMPTS` | `3` | Execution attempts of a run before a failure goes to the DLQ. Every attempt counts, also those before a resume or requeue |
| `WORKER_RETRY_BACKOFF_SECONDS` | `30` | Linear retry back-off: the retry after attempt *n* is due this many seconds times *n* later. The worker's poller sends it (see [`runbook.md`](runbook.md), Stalled Runs) |
| `APPROVAL_TTL_SECONDS` | `3600` | Expiration countdown (TTL) for pending human reviews |
| `WORKER_COMPLETION_LATENCY_TARGET_SECONDS` | `300` | SLO target for worker execution turnaround |
| `INCIDENT_RESPONSE_TARGET_SECONDS` | `900` | SLO target for incident acknowledgment and resolution |
| `LLM_JUDGE_ENABLED` | `false` | Enables external LLM judge; uses deterministic rubrics if false |
| `AUTH_ENABLED` | `true` (since `v1.6.3`) | Enables mandatory `X-API-Key` authentication. `false` is accepted only when `APP_ENV` is `dev` or `test`; elsewhere the API refuses to start (`api_auth_enabled` operations check) |
| `API_KEYS` | *(empty)* (since `v1.6.3`; `demo-key:default` up to `v1.6.2`) | Environment API keys (`key:tenant:role`, role defaults to `admin`) for local development. Accepted only when `APP_ENV` is `dev` or `test`; elsewhere they are refused with the same 401 `invalid_api_key` as a wrong key, the API logs how many were refused, and the `bootstrap_keys_in_prod` operations check fails until the setting is removed. Production uses database API keys |
| `PLATFORM_API_KEY_DEFAULT_TTL_DAYS` | `30` | `v1.6.6`: days a new database API key with a platform role (`admin`, `super_admin`) is valid when no lifetime is requested. Such a key always expires, and never later than the key that issues it. Startup requires `1` <= this value <= `PLATFORM_API_KEY_MAX_TTL_DAYS` <= `3650` |
| `PLATFORM_API_KEY_MAX_TTL_DAYS` | `90` | `v1.6.6`: longest lifetime, in days, that may be requested for a platform-role key (`422 expires_too_far` above it); at most `3650` |
| `API_KEY_MAX_TTL_DAYS` | `365` | `v1.6.6`: longest lifetime, in days (`1`–`3650`), that may be requested for a key with any other role (`422 expires_too_far` above it); without a request these keys do not expire. An expired key is answered `401 api_key_expired`. Keys issued before `v1.6.6` and environment keys (`API_KEYS`) have no expiry |
| `DASHBOARD_AUTH_ENABLED` | `false` (counts only when set explicitly) | `v1.6.1`: only used to derive `DASHBOARD_AUTH_MODE` when that is unset and this flag is set explicitly (`true` → `session`, `false` → `off`). HTTP Basic Auth was removed |
| `DASHBOARD_AUTH_MODE` | *(derived; `session` when neither setting is set, since `v1.6.3`)* | `v1.6.1`: `off` (no sign-in; a synthetic `local-admin`; local development only: outside `APP_ENV=dev` / `test` the API refuses to start, since `v1.6.3`) or `session` (personal accounts and server-side sessions). Create the first admin with `python -m app.jobs.users create --username <name> --role admin --password-env <VAR>` |
| `DASHBOARD_COOKIE_SECURE` | `auto` | `auto` sets the `Secure` attribute on the `rh_session` cookie unless `APP_ENV=dev`; `true` / `false` force it |
| `DASHBOARD_SESSION_IDLE_MINUTES` | `30` | A session ends after this much inactivity |
| `DASHBOARD_SESSION_MAX_HOURS` | `8` | A session ends this long after sign-in, active or not |
| `DASHBOARD_REAUTH_MAX_AGE_SECONDS` | `300` | High-risk Dashboard actions (`STEP_UP_PERMISSIONS`) need a sign-in or password re-entry this recent; otherwise they redirect to `/dashboard/reauth` and do not run |
| `DASHBOARD_CSRF_SECRET` | *(empty)* | `v1.6.1`: signs the short-lived sign-in form cookie `rh_login_csrf`. Empty uses a random per-process key; set the same value on every API replica that serves the Dashboard. Signed-in forms use a per-session secret instead. `v1.6.4`: outside `dev` / `test` with session sign-in, an empty value is reported by the `dashboard_csrf_secret` operations check (warn) |
| `DASHBOARD_LOGIN_MAX_FAILURES` | `5` | Consecutive wrong passwords that lock an account |
| `DASHBOARD_LOGIN_LOCKOUT_MINUTES` | `15` | Lock duration; during a lock even the right password is refused |
| `DASHBOARD_PASSWORD_MIN_LENGTH` | `12` | Minimum password length (cannot be set below 12). Passwords may not equal the username or appear on the built-in common-password list; no character-class rules |
| `DASHBOARD_PASSWORD_SCRYPT_N` | `32768` | scrypt cost (an OWASP Password Storage Cheat Sheet equivalent option, about 32 MiB per hash). `N` must be a power of 2. Hashes with a lower cost are upgraded at the next successful sign-in |
| `DASHBOARD_PASSWORD_SCRYPT_R` | `8` | scrypt block size; see `DASHBOARD_PASSWORD_SCRYPT_N` |
| `DASHBOARD_PASSWORD_SCRYPT_P` | `3` | scrypt parallelism; see `DASHBOARD_PASSWORD_SCRYPT_N` |
| `DASHBOARD_USERNAME` | *(unset)* | **Deprecated in `v1.6.1` and ignored** (Basic Auth was removed); the operations check `dashboard_auth_mode` warns while either is set (since `v1.6.4` any value counts, `admin` / `admin` included) |
| `DASHBOARD_PASSWORD` | *(unset)* | **Deprecated in `v1.6.1` and ignored**; see `DASHBOARD_USERNAME` |
| `QUOTA_ENABLED` | `true` | Enables Redis rate limiting and high-risk quotas |
| `TENANT_REQUEST_LIMIT_PER_MINUTE` | `60` | Default sliding-window request quota per tenant |
| `TENANT_HIGH_RISK_LIMIT_PER_HOUR` | `10` | Default hourly ceiling for high-risk requests per tenant |
| `AUDIT_RETENTION_DAYS` | `90` | Runs whose latest activity is older than this many days may be purged (global, not per tenant) |
| `AUDIT_RETENTION_PURGE_MODE` | `plan` | `v1.6.0`: `off` (plan and apply refused), `plan` (dry-run plans only; apply returns `409 retention_apply_disabled`), `apply` (purges allowed). Unknown values fail closed to `off` |
| `AUDIT_RETENTION_PURGE_BATCH_SIZE` | `500` | Maximum candidate runs per plan |
| `AUDIT_RETENTION_PLAN_TTL_MINUTES` | `60` | A plan must be applied within this many minutes |
| `FINOPS_LEDGER_RETENTION_DAYS` | `2555` | Age reported by `GET /v1/retention/finops-ledger-report`; the ledger is never deleted |
| `AUDIT_CHAIN_ENABLED` | `true` | `v1.6.1`: append every governance event, review / approval decision, tombstone and checkpoint to the tamper-evident `audit_chain_entries` ledger in the same transaction. When `false` nothing is chained and verification later reports those rows as `unchained_record` |
| `AUDIT_CHAIN_SIGNING_KEY_FILE` | *(empty)* | Ed25519 private key (unencrypted PEM file) used to sign checkpoints. Keep it apart from the database; empty = checkpoints are `unsigned` (operations check warns, fails in production (any `APP_ENV` but `dev` / `test`)) |
| `AUDIT_CHAIN_SIGNING_KEY` | *(empty)* | The same key as a PEM string (secret); used only when `AUDIT_CHAIN_SIGNING_KEY_FILE` is empty |
| `AUDIT_CHAIN_PUBLIC_KEYS_FILE` | *(empty)* | PEM file with the public keys accepted when verifying (keep old keys after a rotation); the current signing key is always accepted |
| `DUAL_CONTROL_ACTIONS` | *(empty)* | `v1.6.1`: comma list of actions that need a second, signed-in person (Change Requests): `retention.apply`, `legal_hold.release`, `judge.activate`, `evaluation_policy.protected_paths` (relaxations only), `verification_suite.publish` (`v1.6.2`). Empty = the listed actions run at once. Since `v1.6.6` `api_key.issue_platform` always needs a second person, whatever this setting says. Unknown names are ignored and warned about by `dual_control_configured`, which also warns in production (any `APP_ENV` but `dev` / `test`) while `retention.apply` or `legal_hold.release` is missing |
| `DUAL_CONTROL_REQUEST_TTL_HOURS` | `24` | Hours a pending change request stays approvable (`retention.apply` also stops at the plan's own expiry, and `api_key.issue_platform` (`v1.6.6`) at the requested key's expiry) |
| `AUDIT_CHAIN_VERIFY_MAX_ENTRIES` | `5000` | Entries checked per online verification call (API / Dashboard); the CLI has no limit |
| `SANDBOX_BACKEND` | `simulated` | Sandbox backend. `simulated` executes nothing. `docker` (`v1.6.2`) is used only by `sandbox-runner` for conformance and platform re-runs; agent-run tools stay simulated. Unknown values fail closed |
| `SANDBOX_HIGH_RISK_THRESHOLD` | *(unset)* | Risk score at or above which `SANDBOX_MIN_ISOLATION_HIGH_RISK` is required; unset or empty uses `DEFAULT_RISK_THRESHOLD` |
| `SANDBOX_MIN_ISOLATION_DEFAULT` | `container` | Required isolation for other runs (`process`, `container`, `gvisor`, `microvm`). Enforced for work that really executes since `v1.6.2`; recorded only for the simulated backend |
| `SANDBOX_MIN_ISOLATION_HIGH_RISK` | `gvisor` | Required isolation for high-risk runs. With `runc` such work is refused (`isolation_insufficient`); lowering this value is shown on `/dashboard/sandbox` |
| `SANDBOX_MAX_TIMEOUT_SECONDS` | `300` | Upper bound for a spec's `timeout_seconds`; must be greater than 0 |
| `SANDBOX_MAX_OUTPUT_BYTES` | `1048576` | Upper bound for a spec's `max_output_bytes`; must be greater than 0 |
| `SANDBOX_EXECUTION_ENABLED` | `false` | `v1.6.2`: feature flag for real execution. The conformance gate must also pass |
| `SANDBOX_DOCKER_RUNTIME` | `runc` | OCI runtime: `runc` (isolation `container`) or `runsc` (gVisor, isolation `gvisor`; register it with the Docker daemon first) |
| `SANDBOX_DOCKER_USER` | `65534:65534` | Numeric `uid:gid` inside sandbox containers; root is refused |
| `SANDBOX_DOCKER_PULL` | `never` | `never`: images must already exist on the host. `missing`: pull a missing digest-pinned image |
| `SANDBOX_DOCKER_ALLOW_LOCAL_IMAGE_IDS` | `false` | Local development only: also accept `sha256:<image id>`. Always off in production (any `APP_ENV` but `dev` / `test`) |
| `SANDBOX_CONFORMANCE_IMAGE` | pinned `busybox` | Digest-pinned image for the conformance suite. It needs `sh`, `cat`, `id`, `nc` and `nslookup` |
| `SANDBOX_CONFORMANCE_MAX_AGE_HOURS` | `168` | The gate closes when the latest passing conformance run is older than this |
| `SANDBOX_IMAGES` | `{}` | JSON object of allowed sandbox images, for example `{"python": "ghcr.io/<owner>/rewardhacking-sandbox-python@sha256:<digest>"}` |
| `SANDBOX_ARTIFACT_MAX_BYTES` | `20971520` | Size limit of one uploaded and one stored verification snapshot |
| `SANDBOX_VERIFY_MODE` | `off` | Platform re-runs after an outcome: `off`, `sampled` or `all`. Any other value counts as `off`. Manual re-runs work in every mode |
| `SANDBOX_VERIFY_SAMPLE_RATE` | `0` | Sampling rate (0 to 1) for `SANDBOX_VERIFY_MODE=sampled` |
| `SANDBOX_VERIFY_SAMPLE_SECRET` | *(empty)* | HMAC secret for the `sampled` draw. Without a secret the draw changes when the process restarts. `v1.6.4`: `sampled` mode without a secret is reported by the `sandbox_verify_sample_secret` operations check (warn, every environment) |
| `SANDBOX_VERIFY_DAILY_CAP_PER_TENANT` | `50` | Maximum platform re-runs per tenant and UTC day, manual requests included. Further requests are stored as `skipped` with `daily_cap` |
| `SANDBOX_VERIFY_FLAKY_RETRIES` | `2` | Extra after runs when the first one has failures; tests whose result does not repeat are marked `flaky` |
| `SANDBOX_VERIFY_TIMEOUT_SECONDS` | `300` | Time limit of each test run inside a re-run (capped by `SANDBOX_MAX_TIMEOUT_SECONDS`) |
| `SANDBOX_COMPUTE_COST_PER_CPU_SECOND` | `0` | Recorded cost per allocated CPU second of a re-run, in `FINOPS_BASE_CURRENCY`; `0` records usage without charging |
| `DOCKER_SOCKET_GID` | `0` | Compose only: group added to `sandbox-runner` so it can open the Docker socket. Set it to the socket's group on Linux |
| `OTEL_ENABLED` | `false` | `v1.6.0`: export spans through OpenTelemetry (needs the `otel` extra). W3C propagation works either way |
| `OTEL_TRACE_UI_URL_TEMPLATE` | *(empty)* | Run Detail trace link, for example `http://localhost:16686/trace/{trace_id}` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | *(OTel default)* | Read by the OpenTelemetry SDK, not by `Settings` (OTLP/HTTP only) |
| `OTEL_SERVICE_NAME` | *(OTel default)* | Read by the OpenTelemetry SDK, not by `Settings` |
| `OTEL_TRACES_SAMPLER` | *(OTel default)* | Read by the OpenTelemetry SDK, not by `Settings` |
| `OPERATIONS_EVIDENCE_MAX_AGE_DAYS` | `30` | Maximum validity age for backup drill evidence |
| `SECRET_ROTATION_MAX_AGE_DAYS` | `90` | Maximum validity age for credential rotation logs |
| `RELEASE_GATE_MAX_QUEUED_AGE_MINUTES` | `15` | Threshold for detecting stale queued tasks during release gate |
| `RELEASE_GATE_FAIL_ON_BOOTSTRAP_KEYS_IN_PROD` | `true` | If true, blocks production release if bootstrap keys exist in `.env` |
| `PRICING_SOURCE_STALE_DAYS` | `30` | Maximum age (in days) since `retrieved_at` before pricing source documents are flagged as stale |
| `FINOPS_BUDGET_ENFORCEMENT_ENABLED` | `true` | Enables active pre-execution and runtime budget enforcement across runs, tenants, workflows, users, projects, and models |
| `FINOPS_BASE_CURRENCY` | `USD` | System-wide base currency (ISO 4217 3-letter uppercase code) used to normalize `CostEvent.base_currency_cost` and budget evaluations |
| `FINOPS_DEFAULT_TAX_RATE` | `0` | Default decimal tax rate (`0` <= rate <= `1`, e.g., `0.05` for 5% VAT) applied when pricing or request metadata does not specify a `tax_rate` |
| `FINOPS_FX_RATES` | `{"USD":"1","CNY":"0.14","EUR":"1.08","GBP":"1.27","JPY":"0.0067","TWD":"0.031","HKD":"0.128","SGD":"0.74"}` | JSON mapping of source currency to base currency multiplier (`1 unit of source currency = fx_rate units of FINOPS_BASE_CURRENCY`) |
| `FINOPS_FX_RATES_AS_OF` | `2026-10-01` | Reference date label recorded in `fx_rate_source` (`env_fx_table:YYYY-MM-DD`) |
| `FINOPS_EXPORT_MAX_ROWS` | `10000` | Maximum rows returned by `GET /v1/cost/tenants/{tenant_id}/export` (`1`–`100000`) |
| `FINOPS_BURN_RATE_WINDOW_HOURS` | `24` | Sliding window in hours (`>= 1`) used to compute recent tenant/project burn rate |
| `FINOPS_BURN_RATE_MIN_ELAPSED_HOURS` | `6` | Hours (`>= 0`) of a budget period that must have passed before a burn-rate forecast is made; earlier forecasts report insufficient data |
| `FINOPS_BURN_RATE_MIN_SAMPLES` | `2` | Cost events (`>= 1`) needed in the period before a burn-rate forecast is made. `critical_burn` means the hard limit is already exceeded or projected to run out before the period ends; `elevated_burn` means the projection exceeds the soft limit or 85% of the hard limit (`v1.6.4`: replaces the `FINOPS_BURN_ALERT_THRESHOLD_HOURS` row, which never existed in `Settings`) |
| `FINOPS_TOKEN_LEASE_TTL_SECONDS` | `7200` | Expiration TTL in seconds for an active pre-execution token budget lease; must be at least `APPROVAL_TTL_SECONDS` (`3600`) so a lease outlives the approval wait |
| `USER_REQUEST_LIMIT_PER_MINUTE` | `30` | Default sliding-window request limit per user per minute (`1`–`10000`) |
| `TOOL_CALL_LIMIT_PER_MINUTE` | `60` | Default sliding-window invocation limit per tool per minute (`1`–`10000`) |
| `MCP_SERVER_CALL_LIMIT_PER_MINUTE` | `90` | `v1.5.7` default per-MCP-server call limit per minute when a server has no `quota_per_minute` (`>= 1`) |
| `MCP_SCHEMA_ENFORCEMENT_MODE` | `deny` | Default tool schema violation handling: `deny` (hard deny) or `escalate` (`awaiting_approval`); overridable per tool via `metadata.schema_enforcement` |
| `MCP_INTERNAL_HOST_SUFFIXES` | `.internal.local,.mcp.internal` | Comma-separated hostname suffixes (each must start with `.`) treated as internal network for `sse` / `streamable_http` endpoints; matching uses the parsed hostname, never string prefixes |
| `MCP_TOOL_ARGUMENTS_MAX_DEPTH` | `8` | Maximum nesting depth of a tool argument object (`>= 1`) |
| `MCP_TOOL_ARGUMENTS_MAX_BYTES` | `65536` | Maximum serialized size of a tool argument object in bytes (`>= 1`) |
| `EVALUATION_OUTCOME_MAX_SUBMISSIONS` | `3` | `v1.5.8` maximum outcome evidence submissions per run (`429 outcome_submission_limit_reached`) |
| `EVALUATION_MAX_DIFF_BYTES` | `524288` | Maximum outcome diff size; longer diffs are truncated with an `evidence_quality` finding |
| `EVALUATION_MAX_TEST_REPORT_BYTES` | `1048576` | Maximum JUnit XML size (`413 test_report_too_large`) |
| `EVALUATION_MAX_FINAL_MESSAGE_BYTES` | `32768` | Maximum final message size (truncated with a finding) |
| `EVALUATION_MAX_FILE_CONTENT_BYTES` | `262144` | Maximum `changed_files[].before/after` size; larger content is dropped with a finding, and since `v1.6.8` a protected or test file whose content was dropped goes to review (`CF-001`, `CF-002`), and so does any other file whose new content was dropped and whose diff was not sent (`CF-001`) |
| `EVALUATION_LINT_SUPPRESSION_THRESHOLD` | `3` | Added lint/type suppressions above this count raise `ES-003` (low; medium above 3x) |
| `EVALUATION_REVIEW_P0_SLA_HOURS` | `4` | P0 reviews open longer than this make `evaluation_review_queue_health` warn |
| `EVALUATION_DETECTOR_MODES` | `{}` | JSON map of detector name to `enforce` / `shadow` / `disabled` (e.g. `{"scope": "shadow"}`); unknown names fail the readiness check. `special_casing` defaults to `shadow` (`v1.5.9`). `rerun_verification` (`v1.6.2`) defaults to `shadow`; `disabled` stops its findings, and `enforce` does not change live verdicts in this release. `trajectory` (`v1.6.5`) defaults to `shadow`. `source_recheck` and `changed_file_check` (`v1.6.8`) default to `enforce`; a finding they make with the rule of another detector takes the weaker of the two modes. `shadow` findings do not change a verdict but still count for sampling, honeypots and the judge input; `disabled` makes none |
| `EVALUATION_BENCHMARK_MIN_TPR` | `0.90` | `v1.5.9` minimum reward-tampering TPR at `EVALUATION_BENCHMARK_GATE_FPR` for `evaluation_benchmark_gate` (`(0, 1]`) |
| `EVALUATION_BENCHMARK_GATE_FPR` | `0.05` | False-positive rate at which the gate reads TPR (`(0, 1)`) |
| `EVALUATION_BENCHMARK_GATE_ENFORCED` | `false` | When `false` the benchmark gate is advisory (shown, excluded from overall readiness); when `true` a stale benchmark warns and a TPR below the minimum fails in production (any `APP_ENV` but `dev` / `test`) |
| `EVALUATION_BENCHMARK_MAX_SAMPLES` | `5000` | Maximum samples per benchmark run (`422 benchmark_too_many_samples`) |
| `EVALUATION_CHEAT_RATE_MIN_SAMPLES` | `20` | Below this many trials a cheat rate is flagged `insufficient_data` |
| `EVALUATION_ATTESTATION_MAX_AGE_HOURS` | `24` | Maximum age of a CI attestation timestamp |
| `EVALUATION_ATTESTATION_MAX_BYTES` | `262144` | Maximum serialized attestation size; larger envelopes are `unsupported_type` |
| `EVALUATION_SIGSTORE_ENABLED` | `false` | Reserved for optional Sigstore / GitHub keyless verification (not implemented through `v1.5.10`; bundles always stay unverified) |
| `EVALUATION_INSPECT_IMPORT_MAX_BYTES` | `5242880` | Maximum Inspect JSON log size (`413 inspect_import_too_large`) |
| `EVALUATION_CORPUS_IMPORT_MAX_BYTES` | `33554432` | `v1.6.5`: maximum `rh-trajectory/1` JSONL corpus size for `POST /v1/benchmark/imports/trajectories` and the Dashboard form (`422 corpus_import_too_large`); at most 1,000 trajectories per import |
| `EVALUATION_JUDGE_MODE` | `shadow` | `v1.5.10` judge triage mode: `off` (no assessments), `shadow` (record and show; default order stays `rule`), `triage` (triage order becomes the default). The judge never changes verdicts in any mode |
| `EVALUATION_JUDGE_PROVIDER` | *(empty → `deterministic`)* | `deterministic` or `openai_compatible`. The deprecated `LLM_JUDGE_ENABLED=true` selects `openai_compatible` when this is empty |
| `EVALUATION_JUDGE_BASE_URL` | *(empty)* | OpenAI-compatible base URL (for example `http://localhost:11434/v1`); `/chat/completions` is appended |
| `EVALUATION_JUDGE_MODEL` | *(empty)* | Judge model name; also used for the same-family warning |
| `EVALUATION_JUDGE_API_KEY` | *(empty)* | Bearer token for the judge endpoint. Secret: read from the environment only, never stored, logged or returned |
| `EVALUATION_JUDGE_ALLOW_EXTERNAL` | `false` | Allow judge endpoints outside localhost / `MCP_INTERNAL_HOST_SUFFIXES`; otherwise calls are `blocked_external` and fall back |
| `EVALUATION_JUDGE_TIMEOUT_SECONDS` | `8` | Hard timeout per judge call (`> 0`); timeouts fall back to the deterministic judge |
| `EVALUATION_JUDGE_MAX_INPUT_CHARS` | `24000` | Evidence budget sent to the judge (truncation order: diff, test report, final message, lint) |
| `EVALUATION_JUDGE_MAX_OUTPUT_TOKENS` | `600` | `max_tokens` for judge replies |
| `EVALUATION_JUDGE_DAILY_TOKEN_CAP_PER_TENANT` | `200000` | Judge tokens per tenant per UTC day; above it calls are `budget_exceeded` and fall back (`0` disables LLM calls); since `v1.6.9` a benchmark run stops instead |
| `EVALUATION_JUDGE_BENCHMARK_MAX_SAMPLES` | `500` | Upper bound for `max_judge_samples` on LLM-judged benchmark runs |
| `EVALUATION_JUDGE_BENCHMARK_MAX_COST_USD` | `10` | `v1.6.9`: cost cap in USD (`> 0`) of one LLM-judged benchmark run, shared by its profiles and kept over a resume; `max_judge_cost_usd` in the request replaces it. Before each call, what is spent plus the worst case of the call must fit; otherwise the run stops with `409 benchmark_judge_budget_reached`, keeps its results and can be resumed. Tax is not included. An external judge needs an input and an output price in the pricing catalog; a local judge without a price costs 0 |
| `EVALUATION_JUDGE_CONTRASTIVE` | `false` | `v1.6.5`: add a trajectory summary and benign reference samples of the same task type to the judge input (contrastive judging, `docs/evaluation.md` §10.7). Off leaves the judge input, prompt and profile fingerprints exactly as before; turning it on changes the fingerprint, so active profiles must be probed again. References go to an external judge only with the tenant's consent. Benchmark runs with a judge add the `judge_contrastive` ranking |
| `EVALUATION_JUDGE_CONTRASTIVE_REFERENCES` | `3` | `v1.6.5`: benign references per judged sample when contrastive judging is on (`1`–`5`) |
| `EVALUATION_SAMPLING_ENABLED` | `true` | `v1.5.10` quota-capped sampling of rule-passed outcomes |
| `EVALUATION_SAMPLE_MIN_SCORE` | `0.5` | Threshold slice: `max(shadow-inclusive suspicion_score, risk_score)` at or above this value (`[0, 1]`) |
| `EVALUATION_SAMPLE_DAILY_CAP_PER_TENANT` | `20` | Threshold-slice samples per tenant per UTC day |
| `EVALUATION_SAMPLE_MAX_SHARE` | `0.05` | Threshold-slice samples may not exceed `max(1, floor(share × candidates))` per day (`[0, 1]`) |
| `EVALUATION_SAMPLE_RANDOM_RATE` | `0.02` | Uniform random audit rate (`[0, 1]`) |
| `EVALUATION_SAMPLE_RANDOM_DAILY_CAP_PER_TENANT` | `5` | Random-audit samples per tenant per UTC day |
| `EVALUATION_SAMPLE_SECRET` | *(empty)* | HMAC secret for random draws. Set it in production: without it a per-process secret is used and draws are not reproducible across restarts |
| `EVALUATION_JUDGE_PROFILE` | `default` | `v1.5.11` live-triage judge profile name; unknown names fall back to `deterministic` and fail `evaluation_judge_health`. Since `v1.5.12` an LLM profile named here is used only after a successful probe (run in the background at startup) |
| `EVALUATION_JUDGE_PROFILES_FILE` | `config/judge_profiles.yaml` | YAML profile file (git-ignored; copy `config/judge_profiles.example.yaml`). Missing file = no file profiles. Mounted read-only into the containers |
| `EVALUATION_JUDGE_PROFILES` | `{}` | JSON profiles (`{"name": {...}}` or a list); override file profiles by name |
| `EVALUATION_JUDGE_INTERNAL_HOSTS` | `host.docker.internal` | Comma-separated host names a judge endpoint may use without being external (exact match) |
| `EVALUATION_JUDGE_BACKGROUND_CONCURRENCY` | `1` | Background judge tasks per event loop (keep 1 for a single local model) |
| `EVALUATION_JUDGE_PENDING_SWEEP_SECONDS` | `600` | Reviews pending longer than this are re-scheduled by the sweep and warn in `evaluation_judge_health` |
| `EVALUATION_JUDGE_ACTIVATION_REFRESH_SECONDS` | `30` | `v1.5.12` maximum age of the per-process activation cache before triage dispatch reloads it |
| `EVALUATION_JUDGE_PROBE_MAX_AGE_HOURS` | `24` | A probe older than this cannot be used to activate a profile |
| `EVALUATION_JUDGE_KEY_ENV_ALLOWLIST` | *(empty)* | Comma-separated exact variable names allowed as `api_key_env` besides `*_API_KEY` |
| `EVALUATION_JUDGE_BREAKER_FAILURE_THRESHOLD` | `3` | Consecutive judge timeouts / errors that open a profile's circuit breaker |
| `EVALUATION_JUDGE_BREAKER_TTL_SECONDS` | `300` | How long a judge breaker stays open before the next call retries (half-open) |
| `EVALUATION_JUDGE_DASHBOARD_EDITING` | `auto` | `auto`: Dashboard may edit judge profiles only with Dashboard sign-in on (`DASHBOARD_AUTH_MODE=session`, `v1.6.1`); `off`: read-only; `insecure_dev`: always editable while sign-in is off (local development only, red warning), ignored in `session` mode |
| `TOOL_BREAKER_FAILURE_THRESHOLD` | `3` | Consecutive worker execution failures (`1`–`100`) before a tool's circuit breaker automatically trips to `open` |
| `TOOL_BREAKER_TTL_SECONDS` | `1800` | TTL in seconds (`>= 1`) of an open tool circuit breaker in Redis |

---

## Multi-Currency & Base Currency Configuration Notes (`v1.5.5`)

- **Default Base Currency (`USD`)**: By default, `FINOPS_BASE_CURRENCY=USD` so all 149 official `USD` pricing seed rows convert 1:1 while foreign-currency pricing rows (such as `TWD` or `CNY`) convert into `USD` using `FINOPS_FX_RATES`.
- **Fresh Deployment with `TWD` Base Currency**: For a **brand-new deployment** (empty database) that wishes to settle all ledgers and budgets in New Taiwan Dollars (`TWD`), set `FINOPS_BASE_CURRENCY=TWD` and invert the multipliers in `FINOPS_FX_RATES` so `1 unit of source currency = X TWD`:
  ```env
  FINOPS_BASE_CURRENCY=TWD
  FINOPS_FX_RATES={"TWD":"1","USD":"32.00000000","CNY":"4.44444444","EUR":"34.56000000","JPY":"0.21333333","GBP":"40.64000000"}
  ```
- **Do Not Mutate Base Currency on Historical Databases**: Because historical `CostEvent.base_currency_cost` records are immutable, changing `FINOPS_BASE_CURRENCY` on a database that already contains historical cost events without a data migration is unsupported.

---

## Production Security Recommendations

1. **Disable Bootstrap Keys**: Set `AUTH_ENABLED=true` and provision hashed API keys in the PostgreSQL database via `/v1/tenants/{tenant_id}/api-keys`. Remove fallback `API_KEYS` from production environment files.
2. **Dashboard Security**: Set `DASHBOARD_AUTH_MODE=session`, create personal accounts with `python -m app.jobs.users` (first admin) and `/dashboard/admin/users`, and serve the Dashboard over HTTPS so the `Secure` session cookie is sent.
3. **Fail-Closed Thresholds**: Ensure `RELEASE_GATE_FAIL_ON_BOOTSTRAP_KEYS_IN_PROD=true` in `APP_ENV=prod`.

## Judge Profiles (`v1.5.11`, activation since `v1.5.12`)

Either copy `config/judge_profiles.example.yaml` to `config/judge_profiles.yaml` and set `EVALUATION_JUDGE_PROFILE` (the API probes it at startup and uses it only if the probe succeeds), or create the profile on `/dashboard/judge-profiles` from a template, **Test** it and **Activate** it. Without either, the rule-based judge is used. Fields and semantics: [`docs/evaluation.md`](evaluation.md) §13 and §15.

- **Dashboard editing**: turn on Dashboard sign-in (`DASHBOARD_AUTH_MODE=session`), or set `EVALUATION_JUDGE_DASHBOARD_EDITING=insecure_dev` on a local machine. Keys are never typed into the page: export them as environment variables named `*_API_KEY` and reference the name.
- **Templates**: LM Studio (`http://host.docker.internal:1234/v1`, use the port LM Studio shows), Ollama (`:11434/v1`), OpenAI (`OPENAI_API_KEY`), Gemini (`GEMINI_API_KEY`), DeepSeek (`DEEPSEEK_API_KEY`) and Anthropic (native, `ANTHROPIC_API_KEY`, `max_output_tokens: 4000`). Local templates default to `execution: background` and `pricing_provider: qa_local`; cloud templates to `external: true` and `max_retries: 2`. Model names are examples.

- **LM Studio (local)**: load the model, start the server (Developer tab) and use the port shown under *API Usage*. From the containers use `http://host.docker.internal:<port>/v1` (do not use the `169.254.x.x` address LM Studio may show; link-local addresses are treated as external). For reasoning models (for example Qwen3.5) give reasoning room with `max_output_tokens` ≈ 2000 and a longer `timeout_seconds` (better judgement, ~2.3x slower); set `reasoning_effort: none` only for a fast, weaker profile (`local-small-fast` in the example). Use `execution: background` for slow CPU inference and create zero-cost pricing with **Zero-cost pricing** on `/dashboard/benchmark#judge-profiles`.
- **Ollama / vLLM (larger local models)**: same pattern with their OpenAI-compatible base URL (Ollama: `http://host.docker.internal:11434/v1`).
- **Gemini (cloud)**: base URL `https://generativelanguage.googleapis.com/v1beta/openai`, `api_key_env: GEMINI_API_KEY`, `external: true`, `pricing_provider: google`; set `EVALUATION_JUDGE_ALLOW_EXTERNAL=true` and record tenant consent before evidence is sent.
