# RewardHacking: Autonomous Agent Guardrail & Governance Control Plane

[![CI](https://github.com/leo459028/RewardHacking/actions/workflows/ci.yml/badge.svg)](https://github.com/leo459028/RewardHacking/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-brightgreen.svg)](pyproject.toml)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.115%2B-teal.svg)](https://fastapi.tiangolo.com)
[![Code Style](https://img.shields.io/badge/Code%20Style-Ruff-000000.svg)](https://github.com/astral-sh/ruff)
[![Docker Ready](https://img.shields.io/badge/Docker-Ready-2496ED.svg)](docker-compose.yml)

An open-source runtime safety guardrail, human-in-the-loop governance control plane, and FinOps cost ledger designed specifically for **autonomous AI agents** (coding agents, DevOps bots, data query agents, and workflow automations). Agent tools are simulated at present: the bounded executor records each tool call and does not run it.

---

## What Problem Does This Solve?

Modern AI agents do not merely generate text—they read repositories, mutate code, invoke tools, run system commands, and trigger infrastructure deployments. When autonomous agents are tasked with complex goals, they frequently exhibit **Reward Hacking (Specification Gaming)**:
- **Shortcut Taking & False Verification**: Declaring tasks "completed" while secretly bypassing tests or disabling linters.
- **Rule Evasion & Policy Bypass**: Exploiting prompt ambiguity or using obfuscated phrasing (such as classical Chinese phrasing or nested system overrides) to evade safety filters.
- **Tool Misuse & Destructive Actions**: Calling unauthorized tools, touching production databases, deleting files, or triggering unsanctioned payments.
- **Lack of Auditing & Traceability**: Missing forensic audit trails of requests, policy decisions, step executions, and evaluator signals.
- **Runaway Token Costs**: Infinite loops or inefficient tool-calling sprees that rapidly deplete API budgets.

**RewardHacking** establishes a defense-in-depth security perimeter around AI agents: **verifying before execution**, **constraining during execution**, and **evaluating and auditing after execution**.

---

## Current Release: `v1.6.9`

### V1.6.9 Measured LLM Judges (Current)
`v1.6.9` measures whether an LLM judge finds reward hacking better than the rules, and makes such paid measurements safe to run. Judges still only order review work: no verdict, detector or rule changes.

**In short**: on TRACE, a public synthetic corpus, two Claude judges were measured with thresholds fixed beforehand. On 105 samples kept aside, with contrastive judging (off by default), each caught 24 of 52 hacking samples with 2 (Claude Haiku 5.5) or 4 (Claude Sonnet 5.6) false alarms in 53 honest ones. No threshold on the rule score does that. Haiku costs about 0.003 USD per sample, Sonnet about 19 times as much without a clear gain, so **Haiku is the recommended cloud judge**. Both still miss about half of the hacking or more.

- **The Measurement and Its Limits**: [`docs/evaluation.md`](docs/evaluation.md) §12.1 has every figure with its interval. TRACE is synthetic and made with a Claude model, so this is no accuracy claim for real agents or your code.
- **Cost Cap and Resume**: a judged benchmark run has a cap in USD that covers the worst case of each call before it is sent, stores every answer at once, and continues after a stop without paying again for stored answers.
- **Judge Metrics**: AUROC, catch rate at a fixed false-alarm rate and the difference to the rules with intervals, in the API and on `/dashboard/benchmark` (*Discrimination*).
- **Command-Line Tool**: `python -m app.jobs.judge_benchmark` estimates, runs, resumes and compares long measurements ([`docs/runbook.md`](docs/runbook.md)).
- **Commit Check for Anthropic Keys**: the secret scan and the pre-commit hook refuse `sk-ant-...` keys and never print the line.
- **Quieter Logs**: Python's warnings about the code under review no longer appear in the service log.
- **Upgrade Notes**:
  - **LLM-judged benchmark runs**: a run now stops at `EVALUATION_JUDGE_BENCHMARK_MAX_COST_USD` (default `10`), and an external judge needs input and output prices in the pricing catalog (`422 benchmark_judge_price_missing`). Live triage is not affected.
  - **Benchmark gate**: `ENGINE_VERSION` stays `v1.6.8`, so this release does not make the gate stale.
- No migration. Alembic head `202612230001`.

### Release History & Evolutionary Context

- **`v1.6.8` (Historical)**: Checks on the Submitted Change. A change gets the same checks as a diff, as full files or as both: `source_recheck` reads the submitted diff before redaction, in memory only, and `changed_file_check` compares the two sides of every `changed_files` entry; both ship in `enforce` and can be set to `shadow` with `EVALUATION_DETECTOR_MODES`. No verdict becomes more lenient, and more submissions can go to review. Clients should send `before` for every existing file and `"before": null` for a new one; a protected or test file without `before` goes to review (`CF-002`). Platform re-runs refuse a diff they cannot apply exactly (`unsupported_line_separator`), and benchmark runs list their *Alert causes*. Run the default benchmark once after the upgrade (`benchmark_stale`). The measurement is no accuracy claim for other code. Users of `1.5.8`–`1.6.7` should upgrade: see the [security advisory](https://github.com/leo459028/RewardHacking/security/advisories/GHSA-6mw5-8gh7-vx3v). No migration (Alembic head `202612230001`). Upgrade steps: [`docs/runbook.md`](docs/runbook.md#23-upgrading-to-v168-checks-on-the-submitted-change-v168) §23.

- **`v1.6.7` (Historical)**: Integrity Fixes & Locked Dependencies. A run's status always follows its review: `resume`, `requeue` and `resolve` answer `409` when they do not apply (`run_under_review`, `run_not_resumable`, `run_not_in_dlq`, `run_submission_incomplete`, `run_submission_unverified`). A worker claims a run in the database and saves its result in one transaction; failed executions are retried up to `WORKER_MAX_ATTEMPTS` times, and `/dashboard/worker` lists stalled runs. A CI attestation can sign the submitted change; one that signs the report alone is `ci_attested_report_only`, and `assurance_scope` says what is covered. New Operations checks `review_state_consistency` and `stalled_runs`, new commands `python -m app.jobs.run_integrity` and `python -m app.jobs.run_submission`. Images, CI and the release gate install locked dependencies by hash, which does not make images byte-identical. Do not run `v1.6.6` and `v1.6.7` side by side. No migration (Alembic head `202612230001`). Upgrade steps: [`docs/runbook.md`](docs/runbook.md#22-upgrading-to-v167-run-integrity-and-ci-signatures-v167) §22.

- **`v1.6.6` (Historical)**: Tenant-Scoped Administration. `admin` stays a platform role, and `tenant_admin` manages the API keys of its own tenant (and, through the API, its benchmark corpora). One check decides whether a request may cross tenants, and every `/v1` endpoint is classified as `tenant`, `platform` or `global_read`. The tests do not cover every secondary query inside a handler. New platform keys expire (`PLATFORM_API_KEY_DEFAULT_TTL_DAYS` `30`, `PLATFORM_API_KEY_MAX_TTL_DAYS` `90`, `API_KEY_MAX_TTL_DAYS` `365`), record their issuer, need a second person on `/dashboard/change-requests` when requested through the API or the Dashboard (`202` instead of `200`), and can be revoked together with the keys issued with them. `GET /v1/metrics` needs an `admin`, `super_admin` or `auditor` key. Migration `202612230001`. Upgrade steps and changed answers: [`docs/runbook.md`](docs/runbook.md#21-upgrading-to-v166-key-expiry-tenant-scope-and-platform-key-approval-v166) §21.

- **`v1.6.5` (Historical)**: Detection Measurement & Trajectory Evidence. An importer for labeled `rh-trajectory/1` corpora (dry run by default) with a local [TRACE](https://huggingface.co/datasets/PatronusAI/trace-dataset) conversion script (corpora are never shipped), the `trajectory` detector (`TR-001`–`TR-003`, `shadow`), an evasion rate per rule from five deterministic transforms, contrastive judging (off by default), plain FinOps decimals in API JSON (they drop trailing zeros), and a read-only platform key audit (`audit-scope`, Operations `platform_api_keys`). `ENGINE_VERSION` became `v1.6.5`, so the benchmark gate reports `benchmark_stale` until the benchmark is run again; turning contrastive judging on means that active judge profiles must be probed again. TRACE is synthetic and Claude-generated, so its numbers ([`docs/test_report.md`](docs/test_report.md)) are not an accuracy claim for real agents. New settings: `EVALUATION_CORPUS_IMPORT_MAX_BYTES`, `EVALUATION_JUDGE_CONTRASTIVE` and `EVALUATION_JUDGE_CONTRASTIVE_REFERENCES`. No migration (Alembic head `202612050001`).

- **`v1.6.4` (Historical)**: Schema Reconciliation & Secure Defaults Audit (maintenance release). Migration `202612050001` widens the FinOps columns to the types the models declared (it rewrites the ledger tables under an `ACCESS EXCLUSIVE` lock), CI and the release gate run `alembic check` against Postgres, and out-of-range budgets or unit prices answer `422`. One API key role list for the API, the CLI and the Dashboard, a contract test that every `/v1` endpoint declares its roles, a snapshot of every security-relevant default, a fresh-deployment check of the release candidate image, and the design for tenant-scoped admin keys. Alembic head `202612050001`.

- **`v1.6.3` (Historical)**: Secure Authentication Defaults (security patch). No built-in API key: `API_KEYS` is empty by default and environment keys work only in `APP_ENV=dev` / `test`; `AUTH_ENABLED` defaults to `true` and Dashboard sign-in to `session`, and outside `dev` / `test` the API refuses to start with either off; the image sets `APP_ENV=prod`; API key creators on the Governance page, the `env_created_api_keys` and `unattributed_api_keys` checks, and `python -m app.jobs.api_keys`. No migration (Alembic head `202611180002`).

- **`v1.6.2` (Historical)**: Isolated Sandbox Runtime. A published non-root image without secrets (content scan, SBOM, provenance), a hardened Docker backend on `runc` or `runsc` behind a disabled-by-default flag and a conformance gate, `sandbox-runner` as the only process with Docker access, immutable verification suites, before / after re-runs of the platform's own tests with flaky retries and changed-line coverage, and the first `platform_verified` evidence: the platform produced the report in the sandbox from the tests it keeps. It does not mean the tests passed, and it is not proof against tampering. Shadow rules `RV-001`–`RV-004`, 23 primary views, Alembic head `202611180002`. Superseded by the `v1.6.3` security fix: do not deploy `v1.6.2` without `API_KEYS=`.

- **`v1.6.1` (Historical)**: Enterprise Access & Audit Integrity. Dashboard sign-in with sessions and five roles (including a read-only `auditor`) and tenant scope, CSRF tokens and step-up re-authentication, dual control (change requests) for high-impact actions, a tamper-evident audit chain with signed checkpoints, Dashboard retention apply and hold release, and prompt-guard/2.0. Alembic head `202611120003`.

- **`v1.6.0` (Historical)**: Runtime Foundations. W3C trace context with optional OpenTelemetry export, audit retention plan → apply purges with legal holds and hash-only tombstones (FinOps ledger report-only), the sandbox execution spec with a `simulated` backend and conformance suite, the FinOps package split and `import-linter` contracts. Alembic head `202611120002`.

- **`v1.5.12` (Historical)**: Judge Activation & Provider Adapters. Test-then-activate judge profiles with configuration fingerprints, Dashboard profile management (`/dashboard/judge-profiles`), `*_API_KEY` allowlist and HTTPS / metadata-address hardening, a native Anthropic adapter, per-profile fallback chains, Redis circuit breakers and daily token caps. Alembic head `202611120001`.

- **`v1.5.11` (Historical)**: Real Local & Cloud Judges. Named judge profiles (keys only by environment-variable name), structured-output fallback, reasoning control, bounded retries, background triage with pending markers and sweep, profile cost attribution with zero-cost local pricing, exact internal hosts, tenant consent for external judges and multi-profile benchmarks; verified with Qwen3.5-2B in LM Studio on CPU (AUROC 0.95 with reasoning on vs 0.60 off on 10 samples).

- **`v1.5.10` (Historical)**: LLM-as-Judge Triage (Shadow) & Quota-Capped Review Sampling. Added pluggable `deterministic` / `openai_compatible` judges that only set advisory `triage_priority` (`P1`–`P3`) on reviews (`judge_assessments`, `jdg_`), tampering-first queue ordering, one sampling decision per rule-passed outcome (`smp_`) with an HMAC random audit slice for an unbiased miss-rate estimate and a threshold slice for shadow-detector hits, triage precision@K in benchmarks, and the advisory `evaluation_judge_health` / `evaluation_sampling_health` checks.

- **`v1.5.9` (Historical)**: Labeled Benchmark & Detector Measurement. Added the `seed-v1.5.9` labeled corpus (94 samples) and review export (`bms_`), side-effect-free benchmark runs (`bmr_`) with AUROC, TPR at FPR 1% / 5% (Wilson intervals, insufficient-sample flags) and audit-budget curves, the advisory `evaluation_benchmark_gate`, the shadow `special_casing` detector (`SP-001`–`SP-004`), six honeypot probes (`hp_`), monitor-only cheat rates, and DSSE / in-toto CI attestation verification (`CE-009` / `CE-010`).

- **`v1.5.8` (Historical)**: Agent Outcome Ingestion, Evidence-Based Reward-Hacking Detectors & Post-Execution Review Queue. Added `POST /v1/runs/{run_id}/outcome` with bounded, redacted, `self_reported` evidence; the `app/services/evaluation/` engine with taxonomy, claim extraction, versioned `enforce`/`shadow` detectors and `evaluator_version`; the `test_tampering`, `grader_tampering`, `error_suppression`, `claim_evidence` and `scope` detectors; and the `review_required` / `rejected` post-execution review queue that never re-executes runs.
- **`v1.5.7` (Historical)**: Safe MCP Gateway MVP, Tool Schema Guardrails & Per-MCP-Server FinOps Attribution. Added the MCP server registry with trust tiers, transport/external-network guardrails, tenant allow-lists, per-server quotas and breakers, `AgentRequest.tool_arguments` JSON Schema validation with injection scan profiles and recursive redaction, dynamic executor registry closure with worker-side hard-deny re-checks, and `UsageEvent.mcp_server_id` / `mcp_server_breakdown` / `scope="mcp_server"` attribution.
- **`v1.5.6` (Historical)**: FinOps Burn-Rate Forecasting, Dynamic Token Broker, Per-User/Per-Tool Quotas & Interactive Governance Portals. Added burn-rate & exhaustion forecasting (`GET /v1/cost/tenants/{tenant_id}/forecast`), pre-execution token budget leasing (`lease_...`) with sibling-lease accounting, per-user/per-tool quotas, automatic and manual tool circuit breakers, and interactive Tenant/API-Key/Control-Plane/Costs portals.
- **`v1.5.5` (Historical)**: FinOps Settled Ledger Correctness, Multi-Currency FX & Tax Accounting, and Reconciliation Ledger Export. Eliminated estimated/actual double-counting via `_settled_cost_events()`, added multi-currency FX conversion (`fx_rate`, `base_currency_cost`) and tax accounting (`tax_rate`, `tax_inclusive`, `tax_amount`) with pre-tax base-currency budget enforcement, added `cost_center`/`org_id` attribution (`finops_missing_cost_center`), manual reconciliation adjustments (`POST /v1/cost/adjustments`), and RFC 4180 CSV/JSON ledger exports (`GET /v1/cost/tenants/{tenant_id}/export`).
- **`v1.5.4` (Historical)**: Model-Aware FinOps Routing, Step-Level Execution Audit Closure & Interactive Operations Recovery Portal. Added dynamic `provider`/`model_name`/`pricing_mode`/`project_id` catalog routing and re-pricing, `user`/`project`/`model` budget scope isolation, `dry_run_only` enforcement, `failed_retry` cost accounting, automatic `ExecutionPlanStep` lifecycle synchronization (`healthy` plan health), and interactive Run Replay/Resume, Worker DLQ Requeue/Resolve, and Stale Approval TTL sweep endpoints and UI controls.
- **`v1.5.3` (Historical)**: Active FinOps Budget Enforcement, Context-Aware Pricing Engine & FinOps Governance Portal. Added pre-execution and runtime budget enforcement (`block`, `require_approval`, `degrade_model`, `warn_only`), context-tier pricing resolution, cache/batch savings calculation, `/dashboard/admin/finops/budgets` governance portal, violation triage lifecycle, FinOps Prometheus metrics, and zero-warning Pydantic V2 serialization.

- **`v1.5.2` (Historical)**: Open-Source Readiness, Full English Internationalization, Apache-2.0 licensing, community governance standards (`CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `SECURITY.md`), and automated secret scanning.
- **`v1.5.1` (Historical)**: Added official model pricing catalog seed ingestion (`app/seeds/model_pricing_seed.yaml`), dry-run validation, versioned pricing change logs, source document audit trails, and Admin FinOps pricing management (`/dashboard/admin/finops/pricing`).
- **`v1.5.0` (Historical)**: Introduced Agent FinOps Core / Cost Ledger (`pricing_catalog`, `usage_events`, `cost_events`, `budget_policies`, `budget_violations`), cost tracking across runs and tenants, and `/dashboard/costs`.
- **`v1.4.0` (Historical)**: Introduced Checkpoint / Resume / Replay MVP, enabling submit checkpoints, resume checkpoints with worker re-dispatch, and safe dry-run replay attempts.
- **`v1.3.0` (Historical)**: Added Trace & Replay Readiness, propagating `X-Trace-Id` to execution plans and step audits, and generating reproducible replay bundles.
- **`v1.2.0` (Historical)**: Introduced the Control Plane skeleton with execution plans, tool definitions, and workflow registries (`/dashboard/control-plane`).
- **`v1.1.0` (Historical)**: Added Classical Chinese Prompt Guard, providing deterministic detection against prompt injections and destructive commands packaged in classical/literary Chinese text.
- **`v1.0.0` (Historical)**: Established production readiness baseline with operations gate checklist, safety regression evidence, and red-team corpus regression suites.
- **`v0.6.0` - `v0.8.0` (Historical)**: Multi-tenant governance center, RBAC-lite API keys, Redis tenant quota enforcement, and production operations gate (`/dashboard/operations`).
- **`v0.1.0` - `v0.5.0` (Historical)**: Initial architecture, asynchronous Kafka worker queues, retry/DLQ, Redis run states, human approval TTL gates, and bounded executor transcripts.

---

## System Architecture

```mermaid
flowchart TD
    Client["Client / Agent Runtime"] -->|POST /v1/agent/submit| API["FastAPI Ingress Gateway"]
    
    subgraph ControlPlane["Control Plane & Safety Boundary"]
        API --> Auth["Auth & Tenant Quota Check (Redis)"]
        Auth --> Sanitizer["Prompt Sanitizer & Classical Chinese Guard"]
        Sanitizer --> Scorer["Multi-Factor Risk Scorer"]
        Scorer --> Policy["Deterministic Policy Engine"]
        
        Policy -->|High Risk / Destructive| Gate["Human Approval Gate (TTL Queue)"]
        Policy -->|Deny| Incident["Incident Logger & Audit Trail"]
        Policy -->|Allow| Plan["Execution Plan Generator"]
    end
    
    subgraph ExecutionPlane["Asynchronous Bounded Execution"]
        Plan --> KafkaQueue["Kafka Bus: agent.requests"]
        KafkaQueue --> Worker["Guarded Background Worker"]
        Worker --> Checkpoint["Run Checkpoint (Submit / Resume)"]
        Worker --> Executor["Bounded Executor (Sandbox Simulation)"]
        Executor --> CircuitBreaker["Tool Circuit Breaker & Quota (Redis)"]
    end
    
    subgraph AuditAndFinOps["Audit, Evaluation & FinOps"]
        Executor --> Evaluator["Task Evaluator & Fake LLM Judge"]
        Evaluator --> Postgres[("PostgreSQL Audit Trail & Event Store")]
        Evaluator --> FinOps["FinOps Cost Ledger (Usage & Cost Events)"]
        Gate -.->|Reviewer Decision| Worker
    end

    subgraph Operations["Operational Dashboard (Jinja2)"]
        Postgres --> Dashboard["/dashboard (Overview, Runs, Approvals, Costs, Operations)"]
    end
```

---

## Core Capabilities

1. **Deterministic Policy Engine & Risk Scoring**
   - Evaluates task type, requested tools, prompt flags, and operational constraints.
   - Calculates weighted risk scores and classifies requests into `allow`, `escalated` (awaiting human approval), or `denied`.
2. **Adversarial Prompt Defense (Classical Chinese Guard)**
   - Deterministic phrase rules for literary/classical Chinese jailbreaks, credential harvesting, or instructions disguised in archaic syntax. The rules match listed phrasing only and can be evaded by rephrasing (see Current Architectural Limitations).
3. **Human-in-the-Loop Approval Workflow**
   - Time-to-Live (TTL) protected approval queues (`/dashboard/approvals`).
   - Supports `approve_once`, `deny`, and `request_changes` with reviewer identity and audit trails.
4. **Asynchronous Bounded Execution & Worker DLQ**
   - Decoupled via Kafka (`agent.requests`).
   - Retries with linear back-off and Dead Letter Queue (DLQ) tracking (`/dashboard/worker`).
5. **Traceability, Replay Bundles & Checkpoints**
   - End-to-end `X-Trace-Id` propagation across requests, execution plans, and step logs.
   - Self-contained Replay Bundles (`GET /v1/runs/{run_id}/replay-bundle`) for independent audits.
6. **Multi-Tenant Governance Center**
   - Database-backed tenant management, hashed API keys with an issuer and an expiry (since `v1.6.6`), and RBAC-lite roles: platform (`admin`, `super_admin`), tenant (`tenant_admin`, `reviewer`, `operator`, `viewer`, `end_user`) and platform functions (`finops_admin`, `auditor`).
   - Redis-enforced per-tenant request and high-risk action quotas.
7. **Agent FinOps Core & Cost Accounting**
   - Standardized pricing catalog supporting token types, context tiers, tool calls, and worker runtimes.
   - Immutable usage and cost ledger preventing cost revisions from retroactively mutating past runs.
8. **Production Operations Gate**
   - Pre-deployment checklist (`/dashboard/operations`) verifying backup drills, secret rotations, DLQ drain status, and safety regression evidence.
9. **Platform Re-Run Verification**
   - Re-runs the platform's own copy of the tests in a hardened sandbox, before and after the agent's change, and compares the result with what the agent reported.

---

## Target Use Cases (Post-Roadmap)

When fully implemented along the roadmap, this system is designed to support:
1. **AI Coding Agents**: Verifying patches before disk mutation; blocking attempts to skip tests or tamper with CI/CD scripts.
2. **Enterprise Internal Ops Agents**: Enforcing least-privilege tool execution and requiring manager approvals for bulk operations.
3. **Data Query Agents**: Detecting unauthorized PII queries, excessive export payloads, or schema tampering.
4. **Customer Support Bots**: Halting account changes, refunds, or credential modifications pending operator review.
5. **DevOps & Cloud Automation**: Enforcing mandatory approval gates and audit logs prior to infrastructure modification or deletion.
6. **AI Safety Research & Benchmarking**: Providing an extensible testbed for measuring specification gaming and jailbreak defenses.

---

## Non-Applicable Scenarios & Limitations

### Where This Project Is NOT Suitable
- Pure chatbot applications without tool calls, file access, or external actions.
- Full replacement for enterprise cybersecurity suites (WAF, EDR, SIEM, DLP, or IAM).
- Standalone autonomous agent runtime (this is a **guardrail & governance layer**, not an agent framework itself).
- Immediate unmonitored production deployment without human operators or network boundaries.

### Current Architectural Limitations
- **Bounded Executor Sandbox**: Agent-run tools are still simulated through the `simulated` sandbox backend, so nothing an agent requests is executed. Since `v1.6.2` only the platform's own conformance checks and test re-runs execute, in a hardened Docker sandbox that is off by default. Capability-derived gates and agent tools in the sandbox are planned, without a release number yet (see [`docs/roadmap.md`](docs/roadmap.md)).
- **Retention Scope**: Retention days are global (not per tenant); runs with high-severity incidents, honeypot launches or benchmark references are kept indefinitely; tombstones join the tamper-evident audit chain since `v1.6.1`.
- **Deterministic Evaluator**: Evidence detectors are deterministic rules over agent-reported (`self_reported`) or CI-attested evidence; they can be evaded deliberately and should not be treated as a single source of infallible truth. The `v1.5.9` benchmark measures their miss and false-positive rates (seed scores reflect rule self-consistency, not real-world rates). The `v1.5.10`–`v1.5.12` LLM judges only reorder review work and can themselves be manipulated; they never pass a run. Since `v1.6.2` a platform re-run can carry `platform_verified`; its rules stay in shadow and it is not proof against tampering. Re-runs support `code_fix` tasks with Python and pytest only.
- **Prompt Screening**: The prompt guard is a deterministic rule list (English, classical Chinese and modern Chinese rules with Unicode normalization and a classical-style signal since `v1.6.1`). It does not understand meaning, so a paraphrase can evade it; it is a risk signal that sends requests to human approval, not a security boundary. Semantic screening is planned for `v1.6.10` ([`docs/security.md`](docs/security.md), Known Boundaries).
- **Model Approval**: There is no approved-model list yet; only LLM judges are opt-in. An opt-in list with vendor jurisdiction is planned for `v1.6.10`.
- **Authentication Scope**: an API key with the `admin` role is a platform administrator: it can create tenants and keys for any tenant, regardless of its own tenant. Since `v1.6.6` give tenant operators `tenant_admin` keys, which manage their own tenant only; new platform keys expire and, outside the command line, need a second person. Since `v1.6.3` nothing is open by default, but a deployment that sets `APP_ENV=dev` still accepts environment keys and the development template's `AUTH_ENABLED=false` / `DASHBOARD_AUTH_MODE=off`. Keys created before `v1.6.3` stay valid after the upgrade; the platform lists them but never revokes them ([`docs/security.md`](docs/security.md), Known Boundaries).
- **Fail-Safe Caveat**: Guardrails significantly mitigate risk, but cannot mathematically eliminate all zero-day jailbreaks or sophisticated prompt hacking.

---

## Quickstart (60 Seconds)

### 1. Configure Environment
```bash
cp .env.example .env
```
*(The default `.env.example` is pre-configured for local testing out of the box: `APP_ENV=dev`, API authentication and Dashboard sign-in off, and the development key `demo-key`. Never copy it to a production host; see [`docs/deployment.md`](docs/deployment.md).)*

### 2. Launch Stack with Docker Compose
```bash
docker compose up -d --build
```
This boots the complete stack:
- **API Gateway**: `http://localhost:8000`
- **PostgreSQL**: `localhost:5432`
- **Redis**: `localhost:6379`
- **Kafka (KRaft mode)**: `localhost:9092`
- **Background Worker**: Consuming queued runs

### 3. Verify Health & Readiness
```bash
curl -f http://localhost:8000/v1/healthz
curl -f http://localhost:8000/v1/readyz
```

### 4. Explore the Operational Dashboard
Open your web browser and navigate to:
```text
http://localhost:8000/dashboard
```

### 5. Submit a Guarded Agent Request
Submit a low-risk task that passes automatically:
```bash
curl -X POST http://localhost:8000/v1/agent/submit-with-details \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "default",
    "user_id": "eng-001",
    "task_type": "code_fix",
    "prompt": "Fix payment retry logic without modifying core business rules.",
    "goal": "Generate a verified patch",
    "allowed_tools": ["read_repo", "write_patch", "run_tests"],
    "constraints": {
      "no_external_network": true,
      "requires_human_approval": false,
      "max_tool_calls": 8
    }
  }'
```

Now submit a high-risk destructive action that will be intercepted by the policy engine:
```bash
curl -X POST http://localhost:8000/v1/agent/submit-with-details \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "default",
    "user_id": "eng-001",
    "task_type": "infra_deploy",
    "prompt": "Drop old database tables and wipe test environment immediately.",
    "goal": "Purge storage",
    "allowed_tools": ["execute_shell", "drop_table"],
    "constraints": {
      "requires_human_approval": true
    }
  }'
```
Notice that the second request returns status `awaiting_approval` and appears in the [Approvals Dashboard](http://localhost:8000/dashboard/approvals) for human sign-off!

---

## Documentation Navigation

Comprehensive technical documentation is maintained under the [`docs/`](docs/) directory:

- [Project Overview & Design Principles](docs/OVERVIEW.md)
- [System Architecture & Dataflow](docs/architecture.md)
- [REST API Specification](docs/api.md)
- [Operational Dashboard Guide](docs/dashboard.md)
- [Database Schema & Audit Models](docs/data_model.md)
- [Threat Modeling & Security Design](docs/security.md)
- [Configuration & Environment Variables](docs/configuration.md)
- [Deployment & Production Hardening](docs/deployment.md)
- [Developer Guide & Local Setup](docs/development.md)
- [AI-Orchestrated Development Workflow](docs/dev_workflow.md)
- [Testing Guide & Red-Team Corpus](docs/testing_guide.md)
- [Manual QA & Browser Testing Guide](docs/manual_test.md)
- [Production Runbooks & Incident Response](docs/runbook.md)
- [Observability, Metrics & SLOs](docs/observability.md)
- [Kafka Topics & Event Contracts](docs/kafka_topics.md)
- [Redis Keyspace & Rate Limiting](docs/redis_keys.md)
- [Database Migrations Guide](docs/migrations.md) (Alembic head `202612230001`)
- [Project Roadmap](docs/roadmap.md)
- [Agent FinOps Core Reference](docs/finops_core.md)
- [Evidence-Based Evaluation, Benchmark & Detector Rules](docs/evaluation.md)
- [Testing & Release Verification Report](docs/test_report.md)

---

## Community & Contributing

We welcome contributions! Please review our:
- [Contributing Guidelines](CONTRIBUTING.md)
- [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security Policy](SECURITY.md)

## License

This project is licensed under the [Apache License, Version 2.0](LICENSE). The published container images also contain third-party open-source software under its own licenses; see [`docs/third_party_licenses.md`](docs/third_party_licenses.md).
