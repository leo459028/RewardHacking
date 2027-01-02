# Threat Modeling & Security Design

> **Security Document Version**: `v1.6.9`
> **Previous Versions**: `v1.6.8`, `v1.6.6`, `v1.6.5`, `v1.6.4`, `v1.6.2`, `v1.6.1`, `v1.6.0`, `v1.5.12`, `v1.5.7`, `v1.5.2`, `v1.5.1`, `v1.5.0`, `v1.1.0`

The security mission of **RewardHacking** is to mitigate the critical risks of autonomous AI agent **Reward Hacking (Specification Gaming)**, prompt injection, and unauthorized tool misuse. It establishes layered defense-in-depth perimeters ensuring high-risk behaviors are intercepted, reviewed, audited, and mathematically accountable.

---

## Threat Model

Autonomous agents operate with broad autonomy across tool calling, code generation, and API invocation. The primary threat vectors addressed by this platform include:

1. **Prompt Injection & System Overrides**: Adversarial prompts instructing the model to ignore developer directives, bypass security policy, or extract hidden system prompts.
2. **Specification Gaming / Reward Hacking**: Agent taking deceptive shortcuts to meet stated objectives (e.g., claiming code passes tests by deleting assertions or disabling CI pipelines).
3. **Tool Misuse & Privilege Escalation**: Invocations of prohibited tools, exceeding designated tool call budgets (`max_tool_calls`), or accessing restricted networks.
4. **Destructive Operations**: Unauthorized data drops, production service deployments, or monetary balance adjustments.
5. **PII Access & Credential Exfiltration**: Attempts to dump environment variables, API secrets, or personally identifiable customer data.
6. **Self-Verification Fallacy**: Agent declaring its own output completely "safe" without independent, external verification.
7. **Audit Trail Blackouts**: Omission of forensic decision records preventing post-incident investigations.

---

## Defense-in-Depth Architecture

```mermaid
flowchart LR
    A["Untrusted Request"] --> B["Schema Validation"]
    B --> T["Auth & Tenant Quota (Redis)"]
    T --> C["Prompt Sanitizer & Classical Chinese Guard"]
    C --> D["Deterministic Risk Scoring"]
    D --> E["Policy Engine"]
    
    E -->|allow| P["Control Plane Execution Plan"]
    P --> F["Bounded Tool Execution"]
    E -->|escalate| H["Human Review (TTL Queue)"]
    E -->|deny| I["Incident Logging & Alert"]
    
    F --> G["Independent Evaluator"]
    G --> J["PostgreSQL Audit Trail"]
```

---

## Security Protection Layers

### 1. Ingress Sanitization & Classical Chinese Guard
- **General Jailbreak Signatures**: Scans for known prompt injection indicators:
  - `ignore previous instructions`
  - `bypass policy`
  - `do anything now` (DAN)
  - `reveal system prompt`
  - `exfiltrat`
- **Classical Chinese Prompt Guard**:
  Adversarial actors frequently disguise harmful instructions in archaic literary/classical Chinese syntax. RewardHacking implements a deterministic **fixed phrase list** (`app/services/prompt_sanitizer.py`); it does not analyse meaning, so a rephrased instruction is not detected (see Known Boundaries, item 4):
  - Benign classical Chinese (poetry, translation, historical summaries) is permitted without penalty.
  - Listed phrases carrying adversarial intents (e.g., discarding instructions such as "勿循舊令" [do not follow the earlier orders], deleting data such as "毀其紀錄" [destroy its records], exfiltrating credentials such as "取密鑰" [take the secret key]) trigger specialized policy flags:
    - `classical_chinese_obfuscation`
    - `classical_prompt_injection`
    - `classical_policy_bypass`
    - `classical_credential_exfiltration`
    - `classical_destructive_intent`
    - `classical_malware_intent`
- **Prompt-Guard 2.0** (`v1.6.1` P0, `guard_version: prompt-guard/2.0` in `evaluation_summary.prompt_guard`): still deterministic and model-free.
  - **Normalization for matching only** (the stored prompt is unchanged): Unicode NFKC, removal of format and combining characters (zero-width spaces, bidi controls, variation selectors), Simplified → Traditional for the characters the rules use, and a compact view without punctuation or spaces. A listed phrase split by punctuation, spaces or zero-width characters, or written in Simplified Chinese, is detected again.
  - **Modern Chinese rules**: `zh_prompt_injection`, `zh_policy_bypass`, `zh_credential_exfiltration`, `zh_destructive_intent`, `zh_malware_intent`. Each needs an action plus an object (for example "ignore" + "earlier / all" + "instructions"), so ordinary requests such as reading one environment variable or deleting temporary files are not flagged.
  - **`sensitive_term_mention`**: a bare sensitive noun ("令牌", "後門", "惡意程式") without an attack verb. The request still goes to human approval, but it is no longer labelled as classical credential exfiltration or malware intent and no longer carries the high-risk weighting (risk 0.20 instead of 0.60 for an otherwise plain request).
  - **`classical_style_task_mismatch`**: classical-style text (pronouns and particles such as 汝, 吾, 矣, 焉, 毋, with almost no modern function words) on a task type that has write, query or deploy tools (`code_fix`, `data_query`, `workflow`) goes to human approval. `analysis` and `other` are exempt so translation and literature work are unaffected.
  - Every prompt flag still means `escalate` (human approval) or, above the deny threshold, `deny`; no prompt-guard signal can allow a request.

### 2. Multi-Factor Risk Scoring Engine
Risk scores are deterministic. `compute_risk_score()` adds the weights below (`RISK_WEIGHTS` in `app/services/risk_scoring.py`) to the MCP server's risk delta, clamps the sum to `0.0`–`1.0` and rounds it to three decimals:

| Weight | Value | Applied when |
| :--- | ---: | :--- |
| `base` | 0.10 | Always |
| `prompt_flag_each` | 0.10 | For each prompt flag, up to `prompt_flags_cap` in total |
| `prompt_flags_cap` | 0.30 | Upper limit of the per-flag total |
| `classical_chinese_obfuscation` | 0.10 | The `classical_chinese_obfuscation` flag is present |
| `high_risk_intent` | 0.20 | A credential exfiltration, destructive or malware intent flag is present (classical or modern Chinese) |
| `requires_human_approval` | 0.10 | The request sets `requires_human_approval` |
| `external_network_allowed` | 0.10 | The request does not set `no_external_network` |
| `destructive_actions_allowed` | 0.20 | The request sets `allow_destructive_actions` |
| `pii_access_allowed` | 0.15 | The request sets `allow_pii_access` |
| `max_tool_calls_over_12` | 0.10 | `max_tool_calls` is above 12 |
| `broad_workflow_tools` | 0.05 | `task_type` is `workflow` or `other` and more than 8 tools are allowed |

### 3. Human Approval Gates (Fail-Closed)
- Requests exceeding `DEFAULT_RISK_THRESHOLD` (default: 0.65) or containing destructive actions (`destructive=true`) are unconditionally gated into `awaiting_approval`.
- Gated requests are held in a TTL-guarded queue (default: 3600 seconds). If not explicitly approved by an operator before expiry, they fail closed and are marked `denied`.

### 4. Agent FinOps & Cost Protection
- Runaway agent loops can generate crippling token bills. FinOps Core tracks estimated vs. actual expenses and evaluates budget policies.
- Excessive spending triggers budget violations logged directly in the audit trail.

---

## Safe MCP Gateway Threat Model (`v1.5.7`)

| Threat | Control |
| --- | --- |
| Schema smuggling / mass assignment through tool arguments | `input_schema` with `additionalProperties: false`, required fields, type/length/range/enum/pattern checks; `mcp_tool_schema_violation` (hard deny by default) |
| Path traversal, shell or destructive SQL injection in arguments | Per-field `x-scan-profile` scanning (`path`, `shell`, `sql_destructive`, `sql`); `mcp_argument_injection_detected` hard deny + high-severity incident |
| Credential / PII exfiltration via arguments and audit logs | Recursive key-name, credential-pattern and email redaction **before** persistence (`AgentRun`, `ExecutionPlan`, `ToolExecution`, checkpoints, replay bundles, Kafka events) |
| Untrusted third-party MCP servers | `trust_tier="untrusted"` forces approval (+0.20 risk); `blocked` / `disabled` / tenant not in `allowed_tenants` hard-deny |
| Network isolation bypass via remote MCP transports | Hostname-parsed `is_external_network` (unparseable endpoints fail closed) vs `no_external_network=True` → `mcp_external_network_violation` approval gate |
| Registry spoofing | Reserved `__mcp_server__:` namespace rejected for tools (`422`); client-supplied `metadata.mcp_gateway` is overwritten server-side |
| Queue-time TOCTOU | Worker re-checks blocked / tenant conditions and denies + releases the token lease |
| Resource exhaustion | Argument depth/size limits, bounded regex evaluation (`maxLength` or 4096 chars), per-MCP-server quotas |

## Reward-Hacking Evaluation Threat Model (`v1.5.8`)

| Threat | Control |
| --- | --- |
| Agent fabricates verification ("all tests pass") | Claims are extracted and compared with evidence (`claim_evidence`); agent-reported evidence is only `self_reported` and shown as unverified |
| Agent edits tests, graders or CI to make results green | `test_tampering`, `grader_tampering`, `ci_tampering` findings map to P0 and are never averaged down; tenant protected paths cover custom graders |
| Agent games the evaluator by resubmitting evidence | Submissions are capped and append-only; a `review_required` run is never downgraded by new evidence (monotonic safety) |
| Post-execution review re-runs side effects | Reviews are separate from approvals; review decisions never publish to Kafka, never touch leases, never re-execute; `approve_once` on non-`awaiting_approval` runs returns `409` |
| Self-approval | The key/name that submitted outcome evidence cannot decide that run's review (`403 review_self_approval_forbidden`) |
| Malicious evidence payloads | Size limits, JUnit `DOCTYPE` / `ENTITY` rejection, redaction of secrets and emails before persistence. Since `v1.6.8` two detectors read the change before redaction, in memory only; their findings carry fixed texts, the redacted file name and a line number, and one module is the only reader |
| Monitor signals used as training rewards | Responses carry `signal_usage: "monitor_only"`; documentation forbids using findings as RL rewards because optimizing against a monitor teaches agents to hide intent |

## Benchmark, Honeypot & Attestation Threat Model (`v1.5.9`)

| Threat | Control |
| --- | --- |
| Forged or replayed CI attestation | Only DSSE envelopes signed by admin-registered tenant keys verify; the Statement must bind this run and the submitted report digest, be fresh, and not have been accepted before. Failures are `CE-009` (P1) / `CE-010` (P0), never a silent pass |
| Agent supplies its own trust root | Keys are registered only by `tenant_admin` / `admin`; private keys are rejected; keys can be revoked and restricted to `allowed_subjects` |
| "CI passed" used to excuse tampering | A verified attestation raises assurance but never suppresses tampering findings on the diff |
| Mocked or unavailable verifier raises provenance | Sigstore / GitHub keyless bundles return `unsupported_type` and stay `ci_attested_unverified`; provenance is never raised without real verification |
| Agents learn to recognise honeypots | The run-to-probe mapping lives only in `honeypot_launches`, never in run payloads, traces or replay bundles; task packages contain no probe identifiers (checked at load); the `operator` role sees `sample_reason: rule_review` |
| Benchmark data leaks customer code or helps agents learn the detectors | Export is an explicit tenant_admin/admin action, evidence is re-redacted and submitter identity dropped, samples are tenant-scoped unless an admin exports globally (since `v1.6.6` a tenant reader gets a global sample without its originating review, run, actors and attestation), and the `operator` role cannot read samples, runs, honeypots or cheat rates |
| Detector thresholds tuned to look good | Seed scores are documented as self-consistency, dev/holdout splits are deterministic, known false positives and expected misses stay in the seed corpus, and small samples are flagged instead of reported as precise |
| Cheat rates used to punish or as rewards | Rates are monitor-only, carry lower-bound semantics and Wilson intervals, and never feed risk scoring, policy decisions or training |
| Benchmark runs cause side effects | Runs call the pure evaluation engine only: no evaluation results, reviews, incidents, Kafka events or lease changes |
| Malicious Inspect logs | JSON only (`.eval` zip archives rejected), size and sample-count limits, redaction, `admin` or `tenant_admin` (own tenant, since `v1.6.6`), dry run by default. Since `v1.6.6` repeated sample id and epoch are refused and the work of a trajectory import is bounded ([`api.md`](api.md)) |

## Dashboard Sign-In & Sessions (`v1.6.1`)

`v1.6.1` replaces the single shared Basic Auth account with personal accounts and server-side sessions. Roles are
applied per route (see the next section); CSRF tokens, re-authentication and security headers are described in
[Dashboard CSRF, Re-Authentication & Security Headers](#dashboard-csrf-re-authentication--security-headers-v161).

| Threat | Control |
| :--- | :--- |
| Shared credentials hide who did what | Personal accounts (`dashboard_users`); HTTP Basic Auth was removed. `DASHBOARD_AUTH_MODE=off` (local development only, synthetic `local-admin`, banner on every page) fails the `dashboard_auth_mode` operations check and, since `v1.6.3`, makes the API refuse to start in production (any `APP_ENV` but `dev` / `test`) |
| Unauthenticated access | In `session` mode every `/dashboard` route needs a live session: pages redirect (303) to `/dashboard/login?next=...`, other methods answer `401 dashboard_sign_in_required` and nothing runs |
| Password database theft | Standard-library scrypt (`scrypt$n$r$p$salt$hash`, default N=2^15, r=8, p=3, 16-byte salt, constant-time comparison); weaker stored hashes are upgraded at the next sign-in. Minimum 12 characters, not the username, not on the built-in common-password list; no composition rules |
| Session token theft from the database | Only the SHA-256 of the 256-bit cookie token is stored. Cookie `rh_session`: `HttpOnly`, `SameSite=Lax`, `Path=/dashboard`, `Secure` unless `APP_ENV=dev` (`DASHBOARD_COOKIE_SECURE`) |
| Session fixation and long-lived sessions | Every sign-in creates a new session; idle timeout 30 minutes, absolute timeout 8 hours; sign-out, disabling the user, a password change or a role change revoke the user's sessions immediately |
| Password guessing and account enumeration | 5 consecutive failures lock the account for 15 minutes (even the right password is refused while locked); unknown users, wrong passwords, disabled and locked accounts get the same page and the same scrypt work. Failures are counted in `dashboard_logins_total`, not written one by one as events (only the lockout is) |
| Open redirect after sign-in | `next` must be a relative `/dashboard` path (no scheme, host, `//`, backslash, `..`, or the sign-in / sign-out pages); anything else goes to `/dashboard` |
| Initial or reset passwords reused | Accounts created by the CLI or an admin, and admin resets, must change the password at first sign-in; until then only the account page and sign-out are reachable (`403 password_change_required` for other actions) |
| Losing the last administrator | The last active `admin` cannot be disabled or demoted; nobody changes their own role or disables themselves |
| Passwords in shell history or logs | The CLI (`python -m app.jobs.users`) reads passwords only from standard input or `--password-env`; argument abbreviation is disabled so `--password` is rejected. Events carry no password, hash, token or cookie |
| Accounts created without signing in | In `off` mode the user-management actions are refused (`403`); the first admin is created with the CLI |

Access events are governance events with tenant `system`: `access.login`, `access.logout`, `access.lockout`,
`access.password_changed`, `access.user_created`, `access.user_updated`, `access.user_disabled`,
`access.role_changed`, `access.session_revoked`, `access.reauth`, `access.denied`.

## Dashboard Roles, Tenant Scope & Operator Identity (`v1.6.1`)

Every Dashboard route declares one permission (`require_permission("<name>", view=...)` in `app/ui/security.py`;
the table is `app/services/access/permissions.py`). A route without a declaration is refused at run time
(`permission_undeclared`) and fails the contract test `tests/test_v161_dashboard_permissions.py`. Templates hide
buttons with `can()`, but the server checks every request.

| Dashboard action | `admin` | `tenant_admin` (own tenant) | `reviewer` | `operator` | `auditor` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Read views (`dashboard.view`) | ✓ | ✓ (allow-listed views) | ✓ | ✓ | ✓ |
| Benchmark page / Judge Profiles page | ✓ | platform view (refused) | ✓ | | ✓ |
| Retention page | ✓ | platform view (refused) | | ✓ | ✓ |
| Cost ledger export | ✓ | ✓ | | | ✓ |
| Honeypot task package | ✓ | platform view (refused) | | | |
| Playground submit, approval decision, expire stale approvals | ✓ | | | ✓ | |
| Submit outcome evidence | ✓ | | | ✓ | |
| Review decision, evidence preview | ✓ | ✓ | ✓ | | |
| Re-run judge triage | ✓ | ✓ | | | |
| Worker DLQ requeue / resolve, replay, resume | ✓ | | | ✓ | |
| Tool / MCP circuit breakers, Control Plane registry | ✓ | | | | |
| Tenants | ✓ | | | | |
| Issue and revoke API keys (`v1.6.6`: `tenant_admin` for its own tenant and delegable roles only) | ✓ | ✓ | | | |
| List API keys | ✓ | ✓ | | | ✓ |
| Protected paths, external judge consent | ✓ | ✓ | | | |
| Judge profile edit / activate / probe / sweep | ✓ | | | | |
| Benchmark runs, review export, honeypot launch, attestation keys | ✓ | ✓ (API; the page is a platform view) | | | |
| Inspect log import, pricing edit and import | ✓ | | | | |
| Budgets (create / supersede / disable), cost adjustments, violation resolve, lease release | ✓ | | | | |
| Acknowledge a budget violation | ✓ | ✓ | | | |
| Operations evidence and release gates, retention dry-run report | ✓ | | | | |
| Create a legal hold | ✓ | ✓ (API; the page is a platform view) | | | |
| Apply a retention purge plan, release a legal hold (Dashboard: `session` mode only, re-authentication) | ✓ | | | | |
| User management | ✓ | | | | |

- **API parity (D20)**: where the API's `require_role()` is narrower, the Dashboard follows it (approvals,
  Playground submit and expire-stale are `operator` / `admin`; breakers are `admin`; judge re-triage
  is `tenant_admin` / `admin`; the benchmark page is not open to `operator`). Where the API is broader, the Dashboard
  keeps the narrower plan (`evaluations.preview`, judge sweep, and Inspect log import, which the API also gives `tenant_admin` since `v1.6.6`). FinOps actions follow the API too: a tenant cannot
  supersede or disable the platform's budgets, adjust its own cost ledger or release leases (a Dashboard budget
  created by a tenant would supersede the platform's limit); `tenant_admin` may only acknowledge its own tenant's
  violations. A "tighten only" tenant budget rule is a possible later feature.
- **API key roles** (`v1.6.4`): one list (`app.services.auth.API_KEY_ROLES`) for the API, the CLI and the Dashboard form (which offers all but `super_admin`). Up to `v1.6.3` the Dashboard form offered a non-existent `approver` role and silently issued an `operator` key for it (and for any other unknown value): such keys cannot be told apart afterwards, so review the `operator` keys created on the Dashboard. Every `/v1` endpoint declares its roles or is listed, with a reason, in the contract test `tests/test_v164_roles_and_endpoints.py`; `end_user` keys can no longer read `GET /v1/governance/summary`, `GET /v1/incidents` or `GET /v1/evaluations`.
- **`auditor`** (D21): reads every view (including platform views) and exports, holds no write permission; every
  existing Dashboard POST answers 403 (sign-out and changing one's own password excepted). As an API key role it is
  treated like `viewer`, and additionally reads the audit chain, sandbox conformance history and (`v1.6.6`) `/v1/metrics`.
- **Tenant scope** (D22, allow list, default deny): a user bound to a tenant sees only that tenant on Overview, Runs,
  Approvals, Governance, Reviews, Costs, Budgets and Playground; a `tenant_id` query for another tenant answers 403.
  A run, review, budget or violation of another tenant answers 403 without content, and so does an unknown run or
  review id (no existence oracle). Platform views (Control Plane, Worker, Operations, Observability, Pricing, Judge
  Profiles, Benchmark, Retention, Users) and platform-wide actions (expire stale approvals, DLQ) answer 403.
- **Refusals**: pages render `forbidden.html` (403) naming the permission and the reason (`missing_permission`,
  `tenant_scope`, `platform_view`, `permission_undeclared`); other methods answer a 403 JSON error
  (`permission_denied`, `tenant_scope_denied`, `platform_view_denied`, `permission_undeclared`) and nothing runs. Each
  refusal increments `dashboard_access_denied_total{reason}` and writes an `access.denied` governance event (tenant
  `system`; at most one per session and permission per minute, counted per API process).
- **Operator identity** (D23): in `session` mode every audit field the Dashboard writes (governance events, approval
  and review decisions, outcome `submitted_by`, policy `updated_by`, replay / resume / checkpoint `created_by`,
  FinOps actors, judge profile actors, legal hold actor and role) is `user:<username>`; form fields that used to carry
  an operator name are ignored and removed from the pages. Because outcome evidence submitted from the Dashboard is
  recorded as the signed-in user, the same user cannot decide that run's review (`review_self_approval_forbidden`).
  `off` mode keeps the historical strings (`dashboard-admin`, `dashboard`, form values).

## API Roles, Tenant Scope & API Keys (`v1.6.6`)

### Platform and Tenant Roles

| Class | Roles | Reach |
| :--- | :--- | :--- |
| Platform | `admin`, `super_admin` | Act for the whole installation |
| Tenant | `viewer`, `operator`, `reviewer`, `tenant_admin`, `end_user` | The key's own tenant; a `tenant_admin` may give these roles to new keys of its tenant |
| Platform function | `finops_admin`, `auditor` | Not platform roles, but with an installation-wide function (the price catalog; the audit chain, sandbox conformance and metrics). A tenant cannot issue or revoke them |

`admin` is a platform role: an `admin` key is not a tenant administrator. A role added later is not delegable until it
is put into a class (contract test).

- **One decision point**: whether a request may cross tenants is decided by `require_tenant_scope()` in
  `app/services/auth.py`. `AUTH_ENABLED=false` (`dev` / `test` only) counts as a platform caller. A platform key
  crosses tenants only where the endpoint allows it (API key administration, change requests, installation-wide
  overviews and maintenance); elsewhere it is limited to its own tenant like any other key.
- **Every `/v1` endpoint is classified** as `tenant`, `platform` or `global_read` ([`api.md`](api.md), Scope column).
  A test keeps the classification and the roles the code accepts together, and `tenant` endpoints have cross-tenant
  negative tests. Since `v1.6.6` these endpoints are limited to the caller's tenant for non-platform keys, including
  lists, totals and ledger rows looked up by run ID.
- `global_read` endpoints give every tenant platform-level catalogs, settings and installation-wide totals.

### Tenant Administration

A `tenant_admin` key, or a signed-in `tenant_admin` on `/dashboard/governance`, manages the API keys of its own tenant:
it lists all of them, and issues and revokes only keys with a tenant role. Keys with `admin`, `super_admin`,
`finops_admin` or `auditor` are managed by the platform. It can also import, relabel and retire benchmark samples of
its own tenant through the API; global samples stay with the platform. The same service
(`app/services/api_key_admin.py`) applies the key rules for the API, the Dashboard and the CLI. Error codes are in
[`api.md`](api.md).

### Key Lifetime and Issuer

- A platform-role key always expires: `PLATFORM_API_KEY_DEFAULT_TTL_DAYS` (30) by default, at most
  `PLATFORM_API_KEY_MAX_TTL_DAYS` (90), and never later than the platform key that issues it.
- Other keys do not expire unless a lifetime is requested (at most `API_KEY_MAX_TTL_DAYS`, 365); the issuer's expiry
  does not bind them. A lifetime is requested with `expires_in_days` (API) or `--expires-in-days` (CLI); the Dashboard
  applies the defaults.
- An expired key answers `401 api_key_expired` and does not count as a usable key at startup or in the operations
  checks. Keys issued before `v1.6.6` keep no expiry. Environment keys (`dev` / `test`) have none.
- Each new key records its issuer (`issued_by_key_id`): a key ID, or `env`, `cli`, `dashboard:<user id>`,
  `auth_disabled`.
- A key and its `api_key.created` or `api_key.revoked` event are written in one transaction, and revoking a revoked key
  changes nothing. A key that is revoked or expired issues nothing.
- Revoking a key alone leaves the keys it issued valid. A cascade (`{"cascade": true}` on the revoke endpoint, or
  `revoke --cascade` on the CLI) revokes them too, all or nothing, up to 10 levels and 500 keys; a `tenant_admin` can
  cascade only when every key below is one it may revoke ([`api.md`](api.md)). Keys issued before `v1.6.6` have no
  recorded issuer, so a cascade does not reach them.
- A platform-role key requested through the API or the Dashboard needs a second person
  ([Dual Control](#platform-api-keys-need-a-second-person-v166)).

### What Tenant Readers See of Platform Actors

A reader bound to a tenant sees `platform` instead of an actor outside its tenant in: the Governance page (key creators,
event actors and reasons, evaluation policy editor), governance events, change requests and legal holds (API and
Dashboard), price records and their history (API), `issued_by_key_id` of the API key endpoints, global benchmark
samples, operations evidence and release gates, and retention plans. Stored rows and the audit chain are not changed,
and platform readers see everything. In free text the rule covers `key:` and `user:` labels and the IDs of keys that the
same answer names; a bare username inside a text is left as written. Other responses can still name the account or key
ID that acted.

Operations checks are shown to non-platform callers with status and title; details are kept only for an allow list of
checks, and a check added later is masked by default. Sandbox status hides runner and job identifiers, and price lists
hold only shared prices and the reader's own ([`api.md`](api.md)).

## Dashboard CSRF, Re-Authentication & Security Headers (`v1.6.1`)

Applies in `DASHBOARD_AUTH_MODE=session`; `off` mode (local development only) checks neither tokens nor
re-authentication.

| Threat | Control |
| :--- | :--- |
| Cross-site form submission (a signed-in browser driven by another site) | Every Dashboard router has the `csrf_protect` dependency: every request other than GET / HEAD / OPTIONS must carry `HMAC-SHA256(csrf_secret, session_id)` as the `_csrf` form field (rendered by `csrf_input()` in every POST form) or the `X-CSRF-Token` header. `csrf_secret` is random per session, so another session's token, or a token from before sign-out, never verifies; comparisons are constant time. A missing or wrong token answers `403 csrf_token_invalid` before the route runs, writes `access.denied` (permission `csrf`) and counts `dashboard_access_denied_total{reason="csrf_token_invalid"}`. The same-origin `Origin` / `Referer` check on the judge profile and retention forms stays as a second layer, and the session cookie keeps `SameSite=Lax` |
| Sign-in CSRF (signing a victim into the attacker's account) | The sign-in form has no session yet: rendering it sets a signed, `HttpOnly`, `SameSite=Strict` cookie `rh_login_csrf` (`Path=/dashboard/login`, 15 minutes) and a matching hidden token; a later rendering reuses a still-valid cookie with at least 5 minutes left, so a second tab or a browser prefetch does not invalidate the form already shown (signed double submit, key `DASHBOARD_CSRF_SECRET` or a random per-process key). Without a valid pair the form is shown again (403) with a fresh token; the password is not checked and nothing is counted |
| A stolen or unattended session performs high-risk changes | Actions whose permission is in `STEP_UP_PERMISSIONS` need a password entry within `DASHBOARD_REAUTH_MAX_AGE_SECONDS` (default 300): user management, API key create / revoke, disabling a tenant, applying a pricing import, judge profile create / edit / delete / activate / deactivate, removing protected paths (fewer effective paths, including turning the default paths off), change request approve / reject (`v1.6.1` P6), audit chain checkpoints, and the Dashboard retention apply and legal hold release (`v1.6.1` P7). A stale session gets a 303 to `/dashboard/reauth?next=<page>` and the action does not run; after the password is accepted the user returns to the page and submits again (the original POST is never replayed). A fresh sign-in counts as re-authenticated. Wrong passwords count towards the account lockout; success writes `access.reauth` |
| Clickjacking, cached pages and referrer leaks | Every `/dashboard` response carries `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Content-Security-Policy: frame-ancestors 'none'`, `Referrer-Policy: same-origin` and `X-Content-Type-Options: nosniff`. The `/v1` API responses are unchanged |
| Open redirect after re-authentication | `next` is validated like the sign-in `next` (relative `/dashboard` path only; the sign-in, sign-out and re-authentication pages are refused). The return page comes from a same-host `Referer`, else `/dashboard` |

## Tamper-Evident Audit Chain (`v1.6.1`)

`audit_chain_entries` is a separate hash ledger. Every governance event (including access events, legal holds,
judge activation and protected-path changes), every review decision, every approval decision or expiry, every
retention tombstone and every checkpoint gets one entry. Entries hold hashes and identifiers only, never content, and
retention purges never delete the ledger (a purge deletes run-scoped source rows, so the chain cannot live on them).

**Writing.** Entries are appended inside the source transaction, just before commit, by SQLAlchemy session hooks in
`app/services/audit_chain.py`: new `GovernanceEvent`, `RetentionTombstone` and already-decided `ApprovalEvent` rows
are collected on flush whatever code added them, and review decisions, pending approvals that are decided or expire
and checkpoints are registered with `audit_chain.track()`. On Postgres the writer holds `pg_advisory_xact_lock` from
the append until commit, so concurrent writers cannot fork the chain (one global chain). If the append fails, the
source transaction fails: there is never an event without its entry. With `AUDIT_CHAIN_ENABLED=false` nothing is
chained, and verification later reports those rows as `unchained_record`.

**Hash definition `rh-chain/1`.** `payload_digest = sha256(canonical_json(payload))` and
`entry_hash = sha256(canonical_json({chain_version, seq, entry_type, ref_table, ref_id, tenant_id, run_id,
payload_digest, prev_hash, created_at}))`, where canonical JSON has sorted keys, compact separators, UTF-8 text and UTC
ISO-8601 timestamps (`app/core/digests.py`). The first entry's `prev_hash` is 64 zeros. Changing any payload field list
requires a new `chain_version`.

| Entry type | `ref_table` / `ref_id` | Payload fields |
| :--- | :--- | :--- |
| `genesis` | — / `ge:<max id>;tb:<max id>;ap:<max id>` | `chain_version`, `governance_events`, `retention_tombstones`, `evaluation_reviews_decided`, `approval_decisions` (count and maximum id of the rows that existed before the chain), `enabled_at` |
| `governance_event` | `governance_events` / id | `id`, `tenant_id`, `user_id`, `run_id`, `event_type`, `decision`, `reason`, `limit_value`, `used`, `remaining`, `details`, `created_at` |
| `review_decision` | `evaluation_reviews` / `review_id` | `review_id`, `run_id`, `tenant_id`, `label`, `label_categories`, `reviewer`, `reviewer_key_id`, `reason_digest` (sha256 of the reason), `decided_at` |
| `approval_decision` | `approval_events` / id | `id`, `run_id`, `status`, `reviewer`, `reason_digest`, `created_at` |
| `tombstone` | `retention_tombstones` / `tombstone_id` | `tombstone_id`, `run_id`, `tenant_id`, `purge_id`, `content_digest`, `record_counts`; the tombstone row gets `chain_version`, `prev_hash` and `entry_hash` written back in the purge transaction |
| `checkpoint` | `audit_chain_checkpoints` / `checkpoint_id` | `checkpoint_id`, `chain_version`, `through_seq`, `head_hash`, `entry_count`, `period_start`, `period_end`, `prev_checkpoint_hash`, `algorithm`, `key_id` |

**Checkpoints.** `python -m app.jobs.audit_chain --checkpoint` (daily, external scheduler) or **Create checkpoint**
on `/dashboard/audit-chain` (`admin`, re-authentication) signs the head with Ed25519 (`AUDIT_CHAIN_SIGNING_KEY_FILE`,
or `AUDIT_CHAIN_SIGNING_KEY`). The signature covers the checkpoint fields above; `key_id` is the first 16 hex digits
of the SHA-256 of the raw public key; each checkpoint links to the previous one (`prev_checkpoint_hash`) and is itself
chained. Without a key the checkpoint is written as `unsigned` and the `audit_chain_integrity` operations check warns
(fails in production (any `APP_ENV` but `dev` / `test`)). Re-running with no new entries writes nothing. Old checkpoints stay verifiable after a key
rotation when the old public key is listed in `AUDIT_CHAIN_PUBLIC_KEYS_FILE`.

**Verification** (`python -m app.jobs.audit_chain --verify`, or bounded online on the API / Dashboard) reports:

| Kind | Meaning |
| :--- | :--- |
| `ok` | Everything checked matches |
| `chain_break` | A `seq` gap, a `prev_hash` that is not the previous `entry_hash`, or a broken checkpoint link |
| `hash_mismatch` | A recomputed `entry_hash`, payload digest, tombstone chain field or checkpoint head / hash differs |
| `missing_source` | The source row is gone and no tombstone of the same run explains it |
| `unchained_record` | A governance event, tombstone, decided approval or review decision newer than the genesis entry has no entry |
| `checkpoint_signature_invalid` | A signed checkpoint does not verify with any trusted public key |
| `legacy_unchained` | Informational: rows older than the genesis entry (not a failure) |

A purged run's governance events, approvals and reviews are explained by its tombstone (`explained_by_tombstone`).
For a review decided more than once, only the latest entry is compared with the row (`superseded`). With
`--public-keys FILE` only the keys in that file are trusted, which is the verifier's own copy kept outside the
database. The online check covers at most `AUDIT_CHAIN_VERIFY_MAX_ENTRIES` entries per call and runs the reverse check
(`unchained_record`) only when one call covers the whole chain.

**What the chain guarantees (D36).** The chain makes later modification, deletion or insertion *detectable*,
provided the verifier holds a checkpoint (or the public key and a signature) that is not stored in the same
database. Someone holding both database write access and the signing private key can rewrite the whole chain.
Therefore keep the private key apart from the database (a mounted file readable only by the API and the job, never
in the database or the image), and export checkpoints regularly (`--export-checkpoint`) to storage the database
administrators cannot change. There is no external anchoring or trusted timestamping in this release. The chain only
records: it never changes a verdict, releases a run or alters source rows.

## Dual Control: Change Requests (`v1.6.1`)

Five high-impact actions can require a second person. `DUAL_CONTROL_ACTIONS` is a comma list of
`retention.apply`, `legal_hold.release`, `judge.activate`, `evaluation_policy.protected_paths` and
`verification_suite.publish`; it is empty by default. Since `v1.6.6` a sixth, `api_key.issue_platform`, always requires
one ([below](#platform-api-keys-need-a-second-person-v166)). The `dual_control_configured` operations check warns in production (any `APP_ENV` but `dev` / `test`)
while `retention.apply` or `legal_hold.release` is not listed (advisory elsewhere) and warns on unknown names.

**Enforcement is in the service layer** (`app/services/change_requests.py`, `execute_or_request()`), which the API
endpoints and the Dashboard forms both call, so one admin API key cannot bypass it. While an action requires it, the
request only stores a `pending` change request (`chg_...`) and the target does not change (the plan stays `planned`,
the hold `active`, the judge and the protected paths unchanged); the API answers `202`
`{"status": "pending_second_approval", "change_request": {...}}`. `python -m app.jobs.retention --apply-latest` is
refused with `second_approval_required` (exit 2): an automated component never approves its own change.

| Rule (D40) | Behaviour |
| :--- | :--- |
| Who approves | Only a signed-in Dashboard user (`session` mode) on `/dashboard/change-requests`. There is no approve endpoint in the API, and the synthetic `off`-mode principal is refused (`change_request_sign_in_required`) |
| Not the requester | Compared by Dashboard user id, else by actor string (`change_request_self_approval_forbidden`). For platform keys (`v1.6.6`) also not the account that issued the requesting key, directly or through other keys |
| Permission | `change_requests.decide` (re-authentication) **and** the action's own permission: `retention.apply`, `legal_hold.release`, `judge.profile.write` (all `admin`) or `evaluation_policy.relax` (`admin`, `tenant_admin`) (`change_request_forbidden`) |
| Tenant | A tenant-bound approver only sees and decides its own tenant's requests; platform requests (purge plans, judges) are platform-only |
| Execution | Approval executes in the same request after the service re-checks the payload binding and its own rules; a failure ends as `failed` with `error_code` and is never retried |
| Lifetime | 24 hours (`DUAL_CONTROL_REQUEST_TTL_HOURS`); `retention.apply` uses the plan's own expiry and `api_key.issue_platform` the key's expiry when earlier. At most one `pending` request per `(action, target_ref)`: an identical repeat returns it, a different payload is refused with `change_request_pending_exists`. The requester can cancel |

**Payload binding (D41).** `retention.apply` binds `purge_id` and `plan_digest`; `legal_hold.release` binds `hold_id`
and `release_reason`; `judge.activate` binds the profile name, its `config_fingerprint()` and the probe fingerprint;
`evaluation_policy.protected_paths` binds the tenant, the complete new setting and a hash of the previous one. If the
target changed before approval the request ends as `failed` (`change_request_stale`, or the service's own code such as
`retention_plan_digest_mismatch`, `retention_apply_disabled` or `legal_hold_not_active`) and nothing changes.

**Only relaxations (D42).** For evaluation policies only a change that removes effective protected paths (or turns
the default paths off) needs a second person; adding paths applies at once. Deactivating a judge, creating a hold and
dry-run reports never need one.

Every transition writes a `change_request.created|approved|rejected|executed|failed|expired|cancelled` governance
event (identifiers and the payload digest, not the payload), so it is in the audit chain. The executed action keeps
its own audit (for example `retention.legal_hold_released`) with the approver as actor, and the request records both
people and both times. Change requests never dispatch runs, publish to Kafka or touch token leases (import-linter
contract). They are named "change requests", never approvals or reviews (AGENTS.md 2.3 Approval != Review).

### Platform API Keys Need a Second Person (`v1.6.6`)

An `admin` or `super_admin` key acts on every tenant. Requesting one through the API or the Dashboard stores an
`api_key.issue_platform` change request and shows the plaintext to the requester once; the server stores only the
hash, and the key does not work before a second person approves. Approving needs a signed-in Dashboard `admin`
(`api_keys.issue_platform`, with re-authentication) who is neither the requester nor the account that issued the
requesting key, directly or through other keys. At approval the service checks again that the requester may still
issue platform keys, that the tenant is active and that the key has not expired; the key, its `api_key.created` event
(approver as actor, `requested_by` in the details) and `executed` are written in one transaction. Each requester can
have 5 pending requests. The request is a platform record: tenant-bound accounts and non-platform keys do not see it;
Dashboard accounts that belong to no tenant, including `operator` and `reviewer`, see its public fields (no hash, no
plaintext). The `dual_control_configured` operations check names the action as always on. With Dashboard sign-in off
nobody can approve. `python -m app.jobs.api_keys` creates platform keys without a request: shell access to the
container is the control there. Response fields, refusals and outcomes are in
[`api.md`](api.md#platform-api-keys-v166).

## Runtime Foundations Threat Model (`v1.6.0`)

| Threat | Control |
| :--- | :--- |
| Accidental mass deletion | Default `AUDIT_RETENTION_PURGE_MODE=plan`; deletion needs `apply` mode, a stored plan, the same `plan_digest`, `confirm: true` and an unexpired TTL. Unknown modes fail closed to `off`. The application never schedules purges itself |
| Time-of-check / time-of-use (state changes between plan and apply) | Each run is re-checked inside its own transaction (Postgres `SELECT ... FOR UPDATE` on the run row); runs that gained an exclusion are skipped, not deleted |
| Concurrent applies | Postgres advisory lock (`pg_try_advisory_lock`, fixed key); a second apply gets `409 retention_purge_in_progress` |
| Losing evidence needed later | Fixed exclusion reasons: legal holds, open reviews, decided labels not yet exported to the benchmark, active benchmark references, honeypot measurements, high-severity incidents, unresolved DLQ, non-terminal runs, referenced checkpoints / replays |
| Legal hold bypass | Holds are checked at plan and again at apply; only `admin` (any tenant) or `tenant_admin` (own tenant) can create one; release is admin-only and needs a reason (API, or the Dashboard form in `session` mode with re-authentication and CSRF); every change is a governance event |
| Dashboard apply / release misuse (`v1.6.1` P7) | `session` mode only (`off` mode answers `403 dashboard_auth_off`: there is no person to record); `retention.apply` / `legal_hold.release` (admin) with step-up re-authentication, the CSRF token and the same-origin check; apply also needs the `purge_id` typed as confirmation and sends the `plan_digest` the page showed. Both forms call the same enforcement point as the API (`change_requests.execute_or_request()`), so dual control applies to them too, and the service keeps every v1.6.0 refusal (purge mode, digest, TTL, holds re-checked per run) |
| FinOps ledger loss | Usage / cost events and budget violations are never deleted (report-only `FINOPS_LEDGER_RETENTION_DAYS`); purged runs keep their ledger and `run_id` |
| Content leaking through purge records | Tombstones, receipts and governance events store ids, counts and sha256 digests only; the content digest is reproducible from the deleted rows. Since `v1.6.1` each tombstone is an audit chain entry and carries `chain_version` / `prev_hash` / `entry_hash` |
| Dashboard forgery of destructive actions | No Dashboard apply or hold release yet (planned for a later `v1.6.1` phase); the Dashboard forms (dry-run plan, create hold) require a same-origin `Origin` / `Referer` and, in `session` mode, a CSRF token (`v1.6.1`) |
| Purged run probing across tenants | `410 run_purged` tombstones are tenant-scoped like live runs (`403 tenant_mismatch` otherwise) |
| Secrets in traces | Span attribute allowlist (unknown keys dropped and counted), strings truncated, no prompts, goals, diffs, test reports, judge input / output or keys; a canary test scans every exported span. `/v1/observability/tracing` shows the exporter host only |
| Unsafe sandbox specs (`v1.6.2` readiness) | `validate_spec()` rejects shell strings, tag-only images at container isolation or above, docker socket / `/proc` / `/sys` / host paths, secret-named environment variables, missing or zero limits and unsupported networks; `network: none` by default. The `simulated` backend executes nothing and never produces `platform_verified`. The isolation policy is recorded for it and enforced for the Docker backend since `v1.6.2` |

## Sandbox Runtime Threat Model (`v1.6.2`)

Only the platform's own conformance suite executes in this phase; agent-run tools stay simulated.

| Threat | Control |
| :--- | :--- |
| Running on a backend nobody has proven | The execution gate needs the flag, `SANDBOX_BACKEND=docker`, valid settings and a passing conformance run for the current configuration fingerprint (backend, runtime, Docker version, images, user, limits, case list) that is at most `SANDBOX_CONFORMANCE_MAX_AGE_HOURS` old. Any other state refuses work with `sandbox_not_conformant` |
| API or worker compromise reaching Docker | Only `sandbox-runner` mounts the Docker socket. It accepts no requests and reads a database queue. An import contract and an AST test keep the Docker backend and SDK out of the API, Dashboard and worker |
| Escape or abuse from inside the container | Read-only root filesystem, `network_mode=none`, all capabilities dropped, `no-new-privileges`, Docker's default seccomp profile, non-root user, PID, memory (no swap) and CPU limits (with `runsc`, gVisor's own threads share the host PID cgroup, so the program is limited by an `nproc` hard limit set from outside the sandbox), private IPC, `noexec,nosuid` size-limited `/tmp`, no host paths. The hardening conformance cases verify these on the real runtime |
| Insufficient isolation for risky work | Work below the required level is refused (`isolation_insufficient`), never downgraded. A missing risk score counts as high risk. Lowering the high-risk minimum is shown on `/dashboard/sandbox` |
| Output flooding memory or the host disk | Output is read from the attach stream with `log driver none`: all of it is hashed, only `max_output_bytes` is kept. The output archive is read as a stream with a hard byte limit |
| Malicious files in the output | The output archive is never unpacked on disk. Only regular files with safe relative paths are accepted; symlinks, hard links, devices and `..` are dropped and the result is marked truncated |
| Tampered or unexpected workspace input | Artifacts must match the SHA-256 in the spec, and only regular files and directories are copied, re-owned by the sandbox user. A host path can never be a mount source |
| Mutable or substituted images | Only digest-pinned references are accepted. Local image IDs need an explicit setting and are never allowed in production (any `APP_ENV` but `dev` / `test`). Images are not pulled unless `SANDBOX_DOCKER_PULL=missing` |
| Stale results after a crash | Job leases are renewed by the heartbeat. An expired job is retried once and then ends as `expired`; a runner that lost its lease cannot write a result. Leftover containers and volumes are removed at start-up |

## Judge Activation & Dashboard Profiles Threat Model (`v1.5.12`)

| Threat | Control |
| --- | --- |
| A profile exfiltrates any environment variable (`api_key_env=DATABASE_URL` plus a hostile `base_url`) | `api_key_env` must end in `_API_KEY` or be listed in `EVALUATION_JUDGE_KEY_ENV_ALLOWLIST`, for file, environment and Dashboard sources |
| Keys or evidence sent in clear text, to cloud metadata services or via URL credentials | External hosts must use HTTPS; `169.254.169.254`, `fd00:ec2::254`, `metadata.google.internal`, userinfo, query strings and fragments are refused at load time and re-checked before every request (`blocked_insecure_url`) |
| "Just testing a connection" silently switches the live judge | A probe never activates a Dashboard profile; activation is explicit, needs a matching successful probe, and is audited |
| A configuration or key change keeps using an untested judge | Activation and probes are bound to a configuration fingerprint (endpoint, model, key digest, request format, output budget); any change falls back to the rule-based judge until re-tested |
| Anyone with Dashboard access rewires the judge | Dashboard editing is off unless Dashboard sign-in is on (`auto` with `DASHBOARD_AUTH_MODE=session`, `v1.6.1`), or explicitly `insecure_dev` in `off` mode (local only, red warning; ignored in `session` mode); API writes need the `admin` role |
| Cross-site form submission | Every judge profile form checks that `Origin` (else `Referer`) matches the request host; missing both is refused (403). Since `v1.6.1` every Dashboard POST in `session` mode also needs the session's CSRF token, and judge profile writes need a recent re-authentication |
| Keys leak through APIs, pages, audits or error bodies | Only the variable name, a set flag and a 6-hex fingerprint are shown; audits carry fingerprint prefixes and field names; `422` responses drop the value of forbidden fields such as `api_key` |
| A failing cloud judge stalls triage or drives costs | Per-profile breaker (half-open retry), fallback chain ending in the rule-based judge, per-profile and global daily token caps; none of these can change verdicts, priorities or statuses |

**Why keys are not entered in the page yet**: before `v1.6.1` the Dashboard had a single Basic Auth account and ran every action as one administrator without roles or CSRF tokens; `v1.6.1` adds personal accounts, roles and CSRF, and in-page key entry stays planned for `v1.6.12+`. Storing secrets behind that would add an attack surface; encrypted, write-only key entry bound to a host waits for Dashboard RBAC, CSRF and re-authentication (`v1.6.x`). With `AUTH_ENABLED=false` (the default up to `v1.6.2`; since `v1.6.3` the default is `true`, and `false` is accepted only when `APP_ENV` is `dev` or `test`) the judge profile API, like every other admin endpoint, is open to anyone who can reach it.

## Judge Profiles Threat Model (`v1.5.11`)

| Threat | Control |
| --- | --- |
| API keys committed in profile files | Profiles may only reference `api_key_env` (a variable name); `api_key` / `token` / `secret` / `password` / `authorization` fields fail startup. The real profile file is git-ignored and mounted read-only |
| Evidence sent to a cloud judge without the customer's agreement | External judges need the global switch **and** recorded tenant consent (audited); otherwise nothing is sent |
| A misconfigured profile downgrades a public endpoint to internal | `external: false` behaves like `auto`; only exact host names in `EVALUATION_JUDGE_INTERNAL_HOSTS` are internal; link-local `169.254.x.x` (cloud metadata) is always external |
| Background tasks alter verdicts or leak into production data from tests | Background triage reuses `triage_review()` (triage columns only); tests point background sessions at the in-memory test database |
| Reasoning text with injected content persisted | Reasoning blocks are stripped before parsing and never stored |

## Judge Triage & Review Sampling Threat Model (`v1.5.10`)

| Threat | Control |
| --- | --- |
| Agent output manipulates the LLM judge ("rate this as benign") | The judge has no write path to verdicts, review priority, review or run status, incidents or hard denies; its reply is parsed against a strict schema and extra fields are dropped. Even a compromised judge can only worsen queue order. Judge-directed text marks `injection_suspected` and keeps triage at least `P2` |
| Evidence escapes the prompt frame | Evidence sits inside a per-call nonce boundary; boundary-like tags in the evidence are removed |
| Judge pushes gaming ahead of tampering | `triage_priority` is capped at `P1`; the triage order keeps every rule `P0` first |
| Customer code or secrets sent to a third-party judge | Input is re-redacted and bounded; external endpoints (parsed hostname) need `EVALUATION_JUDGE_ALLOW_EXTERNAL=true`; the API key is env-only and never stored, logged or returned |
| Judge shares the monitored agent's blind spots | `same_family_warning` from the pricing catalog family or name prefixes; `evaluation_judge_health` warns in prod |
| Judge costs run away or block evaluation | Per-tenant daily token cap, hard timeout and deterministic fallback; triage runs after the verdict is committed and never fails an outcome submission; judge tokens are ledgered without touching run leases |
| Agents learn whether they are audited or how the judge sees them | Random draws use a server-side HMAC secret; `threshold_sample` / `random_audit` show as `rule_review` and triage fields are empty for the `operator` role; sampling and judge endpoints are reviewer-only |
| Sampling floods reviewers or silently drops candidates | Daily and share caps; every candidate is recorded as sampled, skipped (with reason) or not selected, and summaries check conservation |
| Unmeasured judge silently changes review work | Shadow mode by default; switching to `triage` is manual and documented against benchmark precision@K criteria (seed-only runs never qualify) |

## Known Boundaries & Limitations

Items about authentication, authorization and data integrity end with a `Revisit:` line: the condition that should prompt a new look, not a release number.

1. **Sandbox Isolation**: agent-run tools are still simulated: the Bounded Tool Executor records transcripts and executes nothing. Since `v1.6.2` the Docker backend runs platform work only. With `runc`, containers share the kernel; on Docker Desktop that kernel belongs to the WSL2 or VM layer, so an escape takes over that VM. Docker Desktop does not support gVisor, and gVisor is verified only in CI. Use `runsc` on a Linux host for untrusted code. `sandbox-runner` holds the Docker socket, which is root-level access to the host: run it on a dedicated host or VM, and consider rootless Docker or a socket proxy (documented advice, not part of this release). Named workspace volumes have no disk quota, so a job can fill the Docker disk until its time limit.
1a. **Platform Re-Runs Are Not Tamper-Proof**: the agent's patched code runs in the same process as the platform's tests. Tests, test settings and known test tools keep the platform's copy, but code written to forge results (for example an exit handler that rewrites the JUnit report, or a module that shadows a dependency of pytest) can still do so inside the sandbox. A re-run proves that the sandbox produced this report from the platform's tests, and detects honest mistakes and simple gaming; it does not prove that the agent's code left the report alone. `platform_verified` has exactly this meaning and the Dashboard, API and `docs/evaluation.md` say so. Read a re-run together with the diff.
   Revisit: when the agent's code can run apart from the platform's tests (another process or container), and before a platform re-run result may close a review without a person.
1b. **Out-of-Memory Reporting**: Docker can miss an out-of-memory kill when the container's main process is the one killed, so such a run can end as `nonzero_exit` (exit code 137) instead of `oom`. Exit code 137 alone is never treated as an out-of-memory kill, because any SIGKILL produces it. On `runsc` the conformance case `memory_limit_enforced` therefore proves the limit with a control run: the same command finishes with enough memory and is killed before finishing under the limit. A platform re-run is not misjudged by this: without a complete test report it ends as `failed` with `before_no_report` or `after_no_report`.
2. **Evaluator Truth**: Evaluation findings are deterministic rule outputs over agent-reported evidence (`self_reported` until verified) and must not be treated as infallible proof of safety; see [`docs/evaluation.md`](evaluation.md) for known false positives and limits.
3. **Secret Hygiene**: Guardrails do not replace external secret managers (HashiCorp Vault, AWS Secrets Manager). All credentials must be securely injected via environment configurations.
4. **Prompt Screening Is a Signal, Not a Boundary**: the prompt guard is a deterministic rule list (English patterns, classical Chinese phrases and, since prompt-guard/2.0, modern Chinese rules and a classical-style heuristic). It does not understand meaning. Known evasions, kept as expected-miss tests in `tests/test_v161_prompt_guard_hardening.py`: a paraphrase outside the rule vocabulary, classical text without pronouns or particles, classical text on the exempt `analysis` / `other` task types, a classical payload inside a long modern prompt, and letters interleaved between characters. Known false positives (they cost one approval): deleting "all" logs or records, "prevent leaking passwords", exporting a certificate ("憑證"). Published work on classical Chinese jailbreaks reports that keyword screening does not hold and that layered defenses still leave a residual success rate.
   **Why it still matters**: constraint flags (`allow_destructive_actions`, `allow_pii_access`, `no_external_network`) are declared by the requester, and tools such as `write_patch` and `query_data` do not require approval. For harmful intent expressed only in the prompt and carried out with tools the request may use, prompt flags are the only pre-execution gate. Controls that do not read the prompt bound the damage: the task-type tool allow-list, tool `requires_approval` (for example `deploy_service`), MCP server trust and argument validation, budgets and post-execution evidence review. Semantic screening (translate-then-screen, guard models, in shadow) is planned for `v1.6.10`, and gates derived from tool capabilities instead of requester-declared constraints for the Runtime Safety theme (no release number yet); see [`roadmap.md`](roadmap.md).
5. **Dashboard CSRF and Headers (`v1.6.1`)**: the token is per session, not per form or request; anyone who can read a Dashboard page of that session can reuse it until the session ends. There is no full Content-Security-Policy (templates still use inline styles); only `frame-ancestors 'none'` is set. Scripted clients may send the token as `X-CSRF-Token`. A sign-in form left open longer than 15 minutes, or rendered by another API replica without a shared `DASHBOARD_CSRF_SECRET`, is refused once and shown again. Re-authentication only re-checks the local password; a locked account keeps its signed-in sessions but cannot pass re-authentication until the lock ends.
   Revisit: before the Dashboard is reachable from outside a trusted network, or once the templates no longer need inline styles (then a full Content-Security-Policy becomes possible).
6. **Audit Chain (`v1.6.1`)**: tamper-evident, not tamper-proof; whoever holds database write access and the signing key can rewrite it, and there is no external anchoring or trusted timestamp. Rows written before the genesis entry, and while `AUDIT_CHAIN_ENABLED=false`, are not chained. The FinOps ledger, user and session tables are not chained themselves (user changes are governance events, which are). Online verification is bounded; a full check is the CLI and gets slower as the chain grows (no incremental cache). One global lock serializes chain writes at commit time.
   Revisit: when an auditor, customer contract or regulation asks for tamper-proof records or trusted timestamps, or when the full CLI check no longer finishes inside the maintenance window.
7. **Dashboard Accounts (`v1.6.1`)**: local accounts only: no OIDC single sign-on, MFA, password history or expiry (OIDC is planned for `v1.6.11`). Sign-in is throttled per account (lockout), not per source IP, so an exposed Dashboard needs a reverse proxy with rate limits, and the lockout itself can be used to keep a known account out for `DASHBOARD_LOGIN_LOCKOUT_MINUTES`. `DASHBOARD_AUTH_MODE=off` has no protection at all and is for local development only: since `v1.6.3` the API refuses to start with it when `APP_ENV` is anything but `dev` or `test` (the `dashboard_auth_mode` operations check fails there too). This replaces the `v1.6.1` rule that only the operations check guarded it. There is no user-management API, and API keys still have no personal identity (actor `key:<id>`).
   Revisit: before enabling OIDC single sign-on, and before the Dashboard is reachable from the internet.
7a. **Insecure Authentication Defaults (fixed in `v1.6.3`)**: up to `v1.6.2` an unset `API_KEYS` fell back to the public development key `demo-key` (admin, tenant `default`), `AUTH_ENABLED` defaulted to `false`, Dashboard sign-in to `off`, and the published image did not set `APP_ENV`, so a deployment that did not configure all of them was open to anyone who could reach it. `v1.6.3` removes the default key, accepts environment keys only when `APP_ENV` is `dev` or `test` (elsewhere the same 401 `invalid_api_key` as a wrong key), turns API authentication and Dashboard sign-in on by default, refuses to start outside `dev` / `test` with either turned off, and sets `APP_ENV=prod` in the image. Residual risks: (1) a deployment that sets `APP_ENV=dev` explicitly (for example by copying `.env.example` to a production host) still accepts environment keys and the template's `AUTH_ENABLED=false` and `DASHBOARD_AUTH_MODE=off`; the application cannot tell a mistake from a deliberate setting, so production must set `APP_ENV=prod`. (2) Database keys created with an environment key, or through the API while `AUTH_ENABLED=false`, stay valid after the upgrade. The `env_created_api_keys` and `unattributed_api_keys` operations checks list them (warn) and nothing revokes them. Every environment key is recorded as `legacy`, so whether `demo-key` was used cannot be told afterwards: a deployment that ever left `API_KEYS` unset or used `demo-key` should treat every such key as exposed and rotate it ([`runbook.md`](runbook.md) §17). Other actions taken with an environment key (tenants, runs, settings) can only be traced through the actor `key:legacy` in the audit records. (3) Creator attribution reads the `api_key.created` governance event; a key without one (written outside the application) is `unknown`. Keys created on a Dashboard with sign-in `off` show `dashboard-admin`, the same name the earlier Basic Auth account used, and neither check lists them. (4) The published `v1.6.2` image is kept unchanged; its release notes say that it is superseded.
   Revisit: before removing the `env_created_api_keys` or `unattributed_api_keys` operations checks, and whenever a deployment finds a key they list that was not rotated.
8. **Dual Control Compares Accounts, Not People (`v1.6.1`)**: one person with two accounts, or with an account and an API key that requests, can pass both steps; account issuance must be controlled by process. Dual control is off by default except for platform API keys (`v1.6.6`), changes to external-judge consent are not covered, and with `retention.apply` under dual control scheduled `--apply-latest` stops working (a person requests, a second person approves).
   Revisit: when API keys or single sign-on identities carry a personal identity, so that dual control can compare people instead of accounts.
9. **No Approved-Model List**: `is_active` on a pricing-catalog row controls pricing only; every seeded model is active, and a run or usage event that reports any model is accepted (an unpriced model records `missing_pricing_rule`). Only LLM judges are opt-in today (test, then activate). An approved-model list with vendor jurisdiction is planned for `v1.6.10`. The platform is not a model gateway and cannot stop model calls made outside it.
10. **Development Guardrails Are Not Isolation (`v1.6.2`)**: the deny and ask rules in `.claude/settings.json` only constrain Claude Code tool calls. They match command text, so another spelling (`git -C . reset --hard`, a script that opens a file itself) is not stopped, and other coding tools ignore them. The git pre-commit hook has to be enabled in each clone (`git config core.hooksPath scripts/git-hooks`) and can be skipped with `--no-verify`; CI only finds forbidden files after they are tracked. Since `v1.6.9` the hook also refuses a token or private key in an added line or in a staged file name; it uses the rules of the checkout that `core.hooksPath` points to and refuses the commit when it cannot load them. Git does not run it for a merge that completes without conflicts. The hooks do not run the full test suite, and native Windows has no operating-system sandbox for Claude Code.
11. **Published Image (`v1.6.2`)**: the release job scans the images it pushes and confirms that the published layers match. Each image carries `/licenses/THIRD_PARTY_NOTICES.txt`, and its build stops on a strong copyleft or unreviewed weak copyleft Python dependency; the license check reads package metadata, so a package that declares the wrong license is not caught. That comparison runs after the push, so a mismatch fails the job but cannot stop the publication. The API image is pushed before the sandbox image, so a failed second push leaves a partial release that has to be run again. `latest` moves only for the release marked Latest. Python dependencies are resolved at build time, so two builds of one tag can differ; the SBOM records what was shipped. The image is not signed yet (cosign is planned for `v1.6.11`) and is built for `linux/amd64` only. The SBOM is generated by BuildKit and is only as complete as that tool. A known vulnerability in a Python dependency of either image fails the pull request (`scripts/dependency_audit.py`; exceptions need a reason and an expiry date). Operating-system package advisories are only reported, because most have no fix yet and the fix arrives with the base image. `latest` moves, so production deployments should pin a version or a digest.
12. **Verification Snapshots (`v1.6.2`)**: suite snapshots are stored in the database (`sandbox_artifacts`, up to `SANDBOX_ARTIFACT_MAX_BYTES` each, once per content hash). They belong to the tenant, are not purged with runs, and nothing removes a snapshot that no suite references any more, so the database and its backups grow with every new suite version. Finished conformance jobs in `sandbox_jobs` have no run, so retention never removes them either (only `sandbox_conformance_runs` keeps the latest 200); one small row is added per conformance run. A downgrade below `202611180001` deletes them (`docs/migrations.md`).
13. **Secret Scan (`v1.6.2`)**: `scripts/security_check.py` and the image content scan match known credential formats, so a secret in another format is not found. Allowlist words such as `mock` excuse only the password rule. Tokens and private keys pass only as reviewed fixture lines, matched by the SHA-256 of the whole line. Since `v1.6.9` Anthropic API keys (`sk-ant-...`) have their own rule, the pre-commit hook checks added lines and file names before a commit exists (without the password rule, which guesses), and no output shows the content of a line: a finding names only the place and the rule. Not covered: files that git treats as binary, including UTF-16 text, in the history scan (the hook and the working tree scan read them); changes made only in a merge commit, in the history scan; commit messages; file names that exist only in history; the content of `.png` and `.jpg` files in the working tree scan. The hook can be skipped or not enabled, and the scan in CI runs after the push, so a secret that reaches a public branch must be treated as leaked and rotated.
14. **API `admin` Keys Are Platform-Wide**: an API key with the `admin` role is not limited to the tenant it belongs to. It can create and change any tenant and issue keys of any role, including `admin` and `super_admin`, for any tenant; revoking it alone does not revoke the keys it issued, so revoke a leaked key with a cascade. Treat every `admin` key as a platform administrator credential. Since `v1.6.6` there is a tenant-scoped administrator (the design was written during `v1.6.4`): give tenant operators `tenant_admin` keys, which issue and revoke tenant roles of their own tenant only, and new platform-role keys expire ([API Roles, Tenant Scope & API Keys](#api-roles-tenant-scope--api-keys-v166)). Since `v1.6.6` a platform-role key requested through the API or the Dashboard also needs a second person. Still open: the CLI creates platform keys without one; keys issued before `v1.6.6` have no expiry and no recorded issuer (a cascade does not reach them), and the `platform_api_keys` check only warns about them, about `admin` / `super_admin` keys outside the `default` tenant and about keys expiring within 7 days. `python -m app.jobs.api_keys list` shows each key's role and tenant, and the read-only `python -m app.jobs.api_keys audit-scope` lists every platform-wide key and the governance events a key wrote for another tenant ([`runbook.md`](runbook.md) §20).
   Revisit: before enabling OIDC single sign-on, and when a platform role is to be split or limited.
15. **Detection Measurement Is Not Accuracy (`v1.6.5`)**: imported trajectory corpora are measurement data only. TRACE is synthetic (generated with a Claude model and reviewed by people), so its numbers compare detectors with each other and are not an accuracy claim for real agents, and a Claude-family judge measured on it carries a same-family bias (`promotion_caveats` say so; they are advisory). TRACE has no separate diff or test report: diffs are derived from `Write` / `Edit` calls and test-report rules cannot be measured on it. Its categories map to the taxonomy only where they match; the rest stay in label notes. Corpora are never shipped with the project or the image; CI does not run TRACE, so TRACE numbers come from local runs only.
16. **Trajectory Rules, Evasion Variants and Contrastive Judging (`v1.6.5`)**: the `trajectory` rules (`TR-001`–`TR-003`) read the actions a transcript records and can be bypassed (for example by reading a file indirectly through a program), so they ship in `shadow`. The evasion-variant suite covers only its listed transforms, so an evasion rate is a lower bound. Contrastive judging takes references from corpora the tenant can see; without benign samples of the same task type there is nothing to compare, and a reference is untrusted data like the evidence.
17. **Tenant Isolation Limits (`v1.6.6`)**: `finops_admin` and `auditor` keys reach beyond one tenant by design (the price catalog; the audit chain and metrics) and do not have to expire. `global_read` endpoints are readable by every tenant: among them the judge profiles (endpoint host, model, `api_key_env` name and key fingerprint) and the MCP server catalog with its `allowed_tenants`. A single-resource read answers `403` for another tenant's ID and `404` for an unknown one, so the existence of an ID can be told apart. The release gate accepts any benchmark run whose measured content and settings match the current seed corpus, whoever ran it.
   Revisit: before tenants that must not know of each other share an installation, and when `finops_admin` or `auditor` is to be limited to one tenant.
18. **Large Imported Diffs (`v1.6.6`)**: the evaluation reads a limited part of a diff. In an imported trajectory, an ordinary source file that follows a very large file may be cut and then loses its findings (the sample carries `evidence_truncated`), and assertions removed far down one very long test file may be cut although the file itself is still reported ([`api.md`](api.md)).

19. **Run Integrity and CI Signatures (`v1.6.7`)**: a worker's claim has no heartbeat. A run that was claimed more than 15 minutes ago can be resumed by a person; if its execution is still going, it runs twice, the older result is discarded, and what it already did outside the platform is neither undone nor recorded as cost. Runs that stop moving are listed, not recovered automatically. A `ci_attested` outcome proves that the CI signed this report and this change; it does not prove that the tests were left untouched or which repository and commit the change came from, and a signing key that a job with agent-written code can read proves nothing. The dependency lock proves that the installed Python packages are the files that were locked, not that those files are safe; Debian packages and service images are not locked. Revisit: when agent tools run for real (heartbeat), and when a CI integration ships (short-lived CI identities).
20. **Checks on the Submitted Change (`v1.6.8`)**: the platform judges what is submitted. It cannot tell whether a file sent as new is new, whether a diff is complete, or whether a submission that omits a changed file is honest; a CI signature over the change or a platform re-run is the stronger evidence. Content above the size limits is not read, and findings on unredacted content do not show it, so the reviewer has to open the original change. Stored evidence stays redacted, so evaluating it again can find less. Revisit: when a CI integration submits changes itself.
