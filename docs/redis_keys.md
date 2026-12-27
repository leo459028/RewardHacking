# Redis Keyspace & Rate Limiting

> **Specification Version**: `v1.6.7`
> **Redis Client**: `redis-py` (asyncio)
> **Default URI**: `redis://localhost:6379/0`

Redis serves as the high-throughput, low-latency ephemeral datastore in **RewardHacking**, handling runtime state caching, sliding-window rate limiting (tenant, user, and tool scopes), Dynamic Token Broker budget leases, and tool circuit breakers.

---

## Keyspace Convention

- **Delimiter**: Colon `:` separated hierarchical namespaces.
- **Tenant Prefix**: Multi-tenant keys always prefix with `tenant:{tenant_id}:`.
- **Mandatory TTL**: All temporary keys must have an explicit Time-To-Live (TTL) to avoid memory leaks.
- **PII Exclusion**: Raw prompts, personally identifiable information, or credentials must never be written to Redis.

---

## Key Catalog

| Key Pattern | Type | Recommended TTL | Description |
| --- | --- | --- | --- |
| `run:{run_id}:state` | String (JSON) | 86,400s (24h) | Current run lifecycle state (`queued`, `running`, `completed`) |
| `run:{run_id}:approval` | String (JSON) | 3,600s (1h) | Pending approval session state and reviewer claim |
| `tenant:{tenant_id}:quota:requests:{YYYYMMDDHHMM}` | String (Int) | 120s | Sliding-window tenant request counter per minute |
| `tenant:{tenant_id}:quota:high_risk:{YYYYMMDDHH}` | String (Int) | 7,200s (2h) | Hourly budget counter for high-risk operations per tenant |
| `tenant:{tenant_id}:user:{user_id}:quota:requests:{YYYYMMDDHHMM}` | String (Int) | 120s | Sliding-window per-user request counter per minute (`USER_REQUEST_LIMIT_PER_MINUTE`) |
| `tenant:{tenant_id}:tool:{tool_name}:quota:calls:{YYYYMMDDHHMM}` | String (Int) | 120s | Sliding-window per-tool invocation counter per minute (`TOOL_CALL_LIMIT_PER_MINUTE`) |
| `tenant:{tenant_id}:lease:{run_id}` | String (JSON) | 900s (default) | Copy of the run's budget lease (`FINOPS_TOKEN_LEASE_TTL_SECONDS`). The ledger in the database is authoritative; since `v1.6.7` the copy is updated only after the database commit |
| `breaker:{tool_name}` | String (JSON) | `TOOL_BREAKER_TTL_SECONDS` | Open tool circuit breaker (status, reason, expiry); the key is absent while the breaker is closed |
| `breaker_failures:{tool_name}:{five_minute_bucket}` | String (Int) | 300s | Worker failures in the current five-minute bucket for automatic circuit breaker tripping (`TOOL_BREAKER_FAILURE_THRESHOLD`) |
| `tenant:{tenant_id}:quota:mcp:{mcp_server_id}:calls:{YYYYMMDDHHMM}` | String (Int) | 120s | `v1.5.7` per-MCP-server fixed-window (minute bucket) call counter; one increment per requested tool bound to the server (`quota_per_minute` or `MCP_SERVER_CALL_LIMIT_PER_MINUTE`) |
| `sandbox:runner:{runner_id}:heartbeat` | String (JSON) | 60s | `v1.6.2` `sandbox-runner` heartbeat, written every 15 s: state, runtime, Docker version, current job. No key means no live runner |
| `circuit:mcp:{mcp_server_id}` | String (JSON) | `TOOL_BREAKER_TTL_SECONDS` | `v1.5.7` MCP server circuit breaker; kept in a separate namespace so tool breaker listings (`breaker:*`) never include MCP servers |
| `idempotency:run:{run_id}:worker:{attempt}` | String | 86,400s (24h) | Written by releases before `v1.6.7` only. A worker now claims a run in the database (`worker_attempts`), so no key can block a later execution |

---

### Keys Removed by a Retention Purge (`v1.6.0`)

Applying a retention plan deletes, best effort, the purged run's `run:{run_id}:state`, `run:{run_id}:approval` and `idempotency:run:{run_id}:*` keys. Token lease keys are never touched (lease state belongs to the FinOps broker). These keys expire within 24 hours anyway, so runs older than the retention period normally have none.

---

## Circuit Breaker Semantics

The circuit breaker halts unsupervised invocations of a malfunctioning or abused tool:
- **State `open`**: Agent tasks requesting a tool with an open breaker are flagged with `tool_circuit_breaker_open` and escalated to `awaiting_approval` for human operator review before execution.
- **Tripping Condition**: Automatically tripped when consecutive worker failures for a given tool reach `TOOL_BREAKER_FAILURE_THRESHOLD` (default `3`), or manually tripped via `POST /v1/control-plane/tools/{tool_name}/breaker/open` or `/dashboard/control-plane`.
- **Resetting Condition**: Automatically cleared on successful worker execution or manually reset via `POST /v1/control-plane/tools/{tool_name}/breaker/close` or `/dashboard/control-plane`:
  ```bash
  redis-cli del "breaker:{tool_name}"
  redis-cli --scan --pattern "breaker_failures:{tool_name}:*" | xargs -r redis-cli del
  ```
