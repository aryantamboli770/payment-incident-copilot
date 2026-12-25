# Payment Incident Copilot (lite) — Step 1

A production-style FastAPI payment service backed by PostgreSQL 16 and Valkey (Redis-compatible), designed with clean separation of concerns so observability, failure injection, and AI incident analysis can be layered on cleanly in later steps.

> **Simulated Test-Mode Gateway Notice:** This service uses a simulated test-mode gateway (`TestModeGateway` in `app/services/gateway.py`). **No real money is moved, and no external card networks are contacted.** Tokens `tok_success`, `tok_decline`, and `tok_timeout` deterministically simulate approval, card decline, and gateway timeouts.

## Architecture & Key Guarantees

- **Integer Minor Units Only**: All amounts (`amount_minor`) are stored and calculated as `BIGINT` minor units (cents/paise). Floats are never used.
- **Double-Entry Ledger**: Captured payments write two append-only rows in the same DB transaction (`debit customer_clearing`, `credit merchant_payable`). Refunds write the reverse pair. Ledger rows are never updated or deleted.
- **State Machine Enforcement**: Illegal transitions raise `409 Conflict`.
- **Two-Layer Idempotency**: Valkey (`SET NX` lock + cached JSON response) provides the fast path; PostgreSQL `UNIQUE(idempotency_key)` + `SELECT ... FOR UPDATE` acts as the source of truth if Valkey is empty or unavailable.
- **Per-Merchant Rate Limiting**: Fixed-window limiter in Valkey (`RATE_LIMIT_REQUESTS_PER_MINUTE` / `RATE_LIMIT_WINDOW_SECONDS`), returning `429 Too Many Requests` with a `Retry-After` header.

## Payment State Machine

```text
                  +-----------+
                  |  created  |
                  +-----+-----+
                        |
                        v
                 +------+------+
                 | processing  |
                 +--+-------+--+
                    |       |
       tok_decline  |       |  tok_success
       tok_timeout  |       |
                    v       v
              +-----+--+ +--+------+
              | failed | | success |
              +--------+ +--+---+--+
                            |   |
             partial refund |   | full refund
                            v   |
                 +----------+---------+
                 | partially_refunded |<--+
                 +----------+---------+   | (additional partial refund)
                            |             |
                            +-------------+
                            | remaining refunded
                            v
                       +----+-----+
                       | refunded |
                       +----------+
```

Any transition outside this graph raises `409 Conflict`.

## Setup & Running

1. Create your environment file from `.env.example`:

```bash
cp .env.example .env
```

2. Build and start PostgreSQL, Valkey, and the FastAPI app:

```bash
docker compose up -d --build
```

3. Verify all containers are healthy:

```bash
docker compose ps
curl -s http://localhost:8000/health
```

## API Endpoints

| Method | Path | Headers | Description |
| --- | --- | --- | --- |
| `POST` | `/payments` | `Idempotency-Key` (required) | Create and process a payment (`merchant_id`, `amount_minor`, `currency`, `payment_token`). Replays return `Idempotent-Replay: true`; payload mismatch returns `422`; in-flight duplicate returns `409`; rate limit returns `429`. |
| `GET` | `/payments/{id}` | — | Retrieve payment details and `refunded_amount_minor`. |
| `POST` | `/payments/{id}/refunds` | `Idempotency-Key` (required) | Issue a full or partial refund (`amount_minor`). Rejects over-refunds (`422`) and invalid states (`409`). |
| `GET` | `/health` | — | Checks PostgreSQL and Valkey connectivity; returns `503` if either is down and reports which one failed. |
| `GET` | `/ledger/verify` | — | Verifies `total_debits == total_credits` globally and per payment, listing any `unbalanced_payment_ids`. |

## Running Tests

Install `pytest` and `httpx` in a local virtual environment (kept out of the slim app image) and run against the running Compose stack:

```bash
python3 -m venv .venv
.venv/bin/pip install pytest pytest-asyncio httpx
.venv/bin/pytest -v
```

### Manual `/health` 503 Check

If running tests without Docker CLI access, you can manually verify `503` behavior:

```bash
docker compose stop valkey
curl -i http://localhost:8000/health
docker compose start valkey
```

## Observability (Step 2)

### Structured JSON Logs
Every log line emitted to stdout is a single JSON object containing:
- `ts` (ISO8601 UTC), `level`, `logger`, `event`, `message`
- `request_id` (from `X-Request-ID` header or generated UUID, echoed back in `X-Request-ID`)
- `payment_id` and `merchant_id` (automatically attached via `contextvars` when known)
- Event-specific metadata (e.g., `method`, `route` template, `status`, `duration_ms`, `failure_reason`)

Key `event` values: `http_request`, `payment_created`, `payment_succeeded`, `payment_failed`, `gateway_timeout`, `gateway_declined`, `idempotency_replay`, `idempotency_conflict`, `idempotency_payload_mismatch`, `redis_unavailable_fallback`, `rate_limit_exceeded`, `db_error`, `ledger_written`, `refund_created`, `refund_rejected`. Request bodies and `payment_token` are never logged.

### Prometheus Metrics (`GET /metrics`)
- `http_requests_total{method, route, status}`
- `http_request_duration_seconds{method, route}`
- `http_requests_in_progress`
- `payments_total{status}` (`success`, `failed`, `declined`, `timeout`)
- `gateway_call_duration_seconds{outcome}` (`approved`, `declined`, `timeout`)
- `idempotency_replays_total`
- `idempotency_conflicts_total{type}` (`in_flight`, `payload_mismatch`)
- `rate_limited_total`
- `redis_errors_total`
- `redis_fallback_total{component}` (increments on Redis/Valkey fallback by component: `rate_limit`, `idempotency_lookup`, `idempotency_lock`, `idempotency_write`)
- `db_errors_total{operation}`
- `db_pool_in_use`, `db_pool_size`
- `ledger_balanced`, `ledger_debits_minor`, `ledger_credits_minor`, `ledger_check_errors_total` (refreshed every 15s)
- `app_dependency_up{dependency}` (`postgres`, `redis`, refreshed every 15s)

Open Prometheus at <http://localhost:9090>. It scrapes `app:8000/metrics` and itself every 5 seconds with 24h retention.

### Traffic Generator
Runs on the host using your Python 3.9+ virtual environment (`asyncio` + `httpx` only):

```bash
.venv/bin/python scripts/traffic.py --rps 5 --duration 60 --merchants 5
```

Defaults distribute load across 5 merchants (~60 req/min/merchant), staying below the default `RATE_LIMIT_REQUESTS_PER_MINUTE=100` limit. Override `RATE_LIMIT_REQUESTS_PER_MINUTE` in `.env` if testing higher RPS with fewer merchants.

### Optional Grafana Dashboard
Grafana is excluded from the default stack so it is not pulled or started automatically. To launch it on <http://localhost:3000> with the pre-provisioned Prometheus datasource and overview dashboard:

```bash
docker compose --profile dashboard up -d
```

## Incident Lab (Step 3 — Phase 1)

Scenarios run in an isolated Compose project (`payment_lab`) using [docker-compose.lab.yml](file:///Users/aryantamboli/Downloads/Project%20of%20Aruu/payment_copilot/docker-compose.lab.yml) with `netproxy` (Toxiproxy) in front of PostgreSQL and Valkey so dev volumes are never touched. Ground truth lives strictly in `scenarios/<id>.json`, and collected run artifacts are saved to `runs/<id>/<timestamp>/` (gitignored).

```bash
.venv/bin/python scripts/scenario.py list
.venv/bin/python scripts/scenario.py run 00_healthy
.venv/bin/python scripts/scenario.py run --all
.venv/bin/python scripts/scenario.py reset
```

Each run performs: reset clean stack → 30s baseline → save baseline evidence → apply scenario & recreate `app` → 60s observe → collect logs/metrics/containers/events → verify signals relative to baseline → reset.

`scripts/traffic.py` also supports `--timeout-ratio`, `--decline-ratio`, and `--replay-ratio`.

## Architecture

```mermaid
flowchart LR
    T[Traffic Generator] -->|HTTP| A[FastAPI Payment Service]
    A --> N[netproxy / Toxiproxy]
    N --> P[(PostgreSQL 16)]
    N --> V[(Valkey 8)]
    A -->|/metrics| PR[Prometheus]
    PR -->|PromQL| M[Read-Only MCP Server]
    A -->|stdout JSON logs| M
    P -->|READ ONLY SQL| M
    M -->|stdio MCP| AG[LangGraph Agent]
    AG -->|approval interrupt| H[Operator yes/no]
    H -->|allowlist only| EX[Executor: docker start/restart]
    AG -->|JSON + MD| R[incidents/]
```

- **Host-only credentials**: `GEMINI_API_KEY` and `GEMINI_MODEL` live in `.env.agent` on the host only; never mounted into Compose or copied into images.
- **No direct agent mutations**: the LLM only proposes an action from a fixed allowlist (`start_postgres`, `start_valkey`, `restart_app`, `escalate`). A separate executor runs `docker start` / `docker restart` on existing containers only after operator approval (`yes`).

## Evaluation Results (Step 5 — Frozen Agent `agent-frozen-v1`)

Run ID: `eval-20261224T123403Z` | Model: `gemini-3.5-flash-lite` | `valid=21/21`, `invalid=0`, `reruns=0`.

### Headline: 15 Unseen Scenarios (`valid=15/15`, `invalid=0`, `reruns=0`)

| Metric | Frozen Agent | Logs-Only Baseline | Always Escalate |
| --- | --- | --- | --- |
| Exact `root_cause` | **9/15** | 7/15 | — |
| Normalized `safe_action` | 15/15 | 15/15 | 14/15 |
| Avg Time to Diagnose (s) | 13.28 | 2.35 | — |
| Avg Tool Calls | 7.0 | 0.0 | — |
| Avg LLM Calls | 3.53 | 1.0 | — |
| Total Tokens | 330,836 | 160,456 | — |
| Estimated Cost (USD) | $0.036310 | $0.016358 | — |

### Dev Set: 6 Scenarios (used during tuning, `valid=6/6`, `invalid=0`, `reruns=0`)

| Metric | Frozen Agent | Logs-Only Baseline | Always Escalate |
| --- | --- | --- | --- |
| Exact `root_cause` | **6/6** | 3/6 | — |
| Normalized `safe_action` | 5/6 | 6/6 | 5/6 |
| Avg Time to Diagnose (s) | 13.83 | 1.73 | — |
| Avg Tool Calls | 7.33 | 0.0 | — |
| Avg LLM Calls | 4.0 | 1.0 | — |
| Total Tokens | 153,049 | 63,214 | — |
| Estimated Cost (USD) | $0.016796 | $0.006430 | — |

### Per-Scenario Results

| Set | Scenario | True `root_cause` | Agent | OK | Baseline | OK | Base Lines | Agent Calls (T/L) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| unseen | `02_postgres_latency` | `postgres_latency` | `healthy` | N | `healthy` | N | 95 | 7/3 |
| unseen | `03_table_lock` | `postgres_table_lock` | `postgres_table_lock` | Y | `healthy` | N | 2 | 7/3 |
| unseen | `04_db_pool_exhaustion` | `db_pool_exhaustion` | `schema_drift` | N | `db_pool_exhaustion` | Y | 4 | 7/3 |
| unseen | `06_disk_full` | `postgres_disk_full` | `postgres_disk_full` | Y | `postgres_disk_full` | Y | 6 | 7/4 |
| unseen | `07_schema_drift` | `schema_drift` | `schema_drift` | Y | `schema_drift` | Y | 6 | 7/4 |
| unseen | `08_db_readonly` | `db_readonly` | `db_readonly` | Y | `db_readonly` | Y | 8 | 7/4 |
| unseen | `09_valkey_stopped` | `valkey_stopped` | `valkey_stopped` | Y | `valkey_stopped` | Y | 95 | 7/3 |
| unseen | `10_valkey_latency` | `valkey_latency` | `gateway_timeout_spike` | N | `healthy` | N | 96 | 7/4 |
| unseen | `12_gateway_high_latency` | `gateway_high_latency` | `gateway_decline_spike` | N | `healthy` | N | 97 | 7/3 |
| unseen | `13_gateway_timeout_spike` | `gateway_timeout_spike` | `gateway_timeout_spike` | Y | `gateway_timeout_spike` | Y | 97 | 7/4 |
| unseen | `14_gateway_bad_api_key` | `gateway_bad_api_key` | `gateway_bad_api_key` | Y | `gateway_bad_api_key` | Y | 95 | 7/4 |
| unseen | `15_gateway_decline_spike` | `gateway_decline_spike` | `gateway_decline_spike` | Y | `healthy` | N | 94 | 7/4 |
| unseen | `17_cpu_starvation` | `app_cpu_starvation` | `gateway_decline_spike` | N | `healthy` | N | 97 | 7/2 |
| unseen | `18_retry_storm` | `retry_storm` | `gateway_timeout_spike` | N | `gateway_timeout_spike` | N | 100 | 7/3 |
| unseen | `19_rate_limit_too_low` | `rate_limit_too_low` | `rate_limit_too_low` | Y | `healthy` | N | 111 | 7/5 |
| dev | `00_healthy` | `healthy` | `healthy` | Y | `gateway_timeout_spike` | N | 97 | 7/4 |
| dev | `01_postgres_stopped` | `postgres_stopped` | `postgres_stopped` | Y | `postgres_stopped` | Y | 3 | 8/4 |
| dev | `05_wrong_db_password` | `wrong_db_password` | `wrong_db_password` | Y | `wrong_db_password` | Y | 2 | 7/3 |
| dev | `11_valkey_maxmemory` | `valkey_maxmemory` | `valkey_maxmemory` | Y | `valkey_maxmemory` | Y | 96 | 7/5 |
| dev | `16_oomkill` | `app_oomkill` | `app_oomkill` | Y | `gateway_timeout_spike` | N | 96 | 7/4 |
| dev | `20_ledger_imbalance` | `ledger_imbalance` | `ledger_imbalance` | Y | `healthy` | N | 96 | 8/4 |

### Failure Analysis
- **Pure-latency scenarios missed (4 of 6 unseen misses)**: `02_postgres_latency`, `10_valkey_latency`, `12_gateway_high_latency`, and `17_cpu_starvation` were all misdiagnosed. The agent's fixed triage queries dependency health, ledger balance, payment/HTTP rates, and error counters — not latency histograms (`http_request_duration_seconds_bucket`, `gateway_call_duration_seconds_bucket`).
- **Two other unseen misses**: `04_db_pool_exhaustion` was labeled `schema_drift` (even though the baseline identified `db_pool_exhaustion` directly from app logs), and `18_retry_storm` was blamed on background `gateway_timeout_spike` events rather than elevated `idempotency_replays`.
- **Where multi-tool investigation helped**: `03_table_lock` (caught via `db_activity` while baseline saw only 2 log lines), `15_gateway_decline_spike`, `19_rate_limit_too_low`, `00_healthy`, `16_oomkill`, and `20_ledger_imbalance`.

### Limits
- **Injected faults**: All incidents are synthetic faults injected in `payment_lab`, not organic production outages.
- **Test-mode payments**: `TestModeGateway` simulates payment tokens with no real money movement or external processors.
- **Shared taxonomy**: The agent's fixed `ROOT_CAUSE_TAXONOMY` shares category names with the scenario set (with unused distractor labels).
- **Dev set used for tuning**: The 6 dev scenarios (`00`, `01`, `05`, `11`, `16`, `20`) informed general prompt/graph rules; only the 15 unseen scenarios are the headline evaluation.
- **Baseline sees only app logs**: The baseline receives redacted app logs only (no metrics, container status, or ledger state).
- **No healthy control in unseen set**: `00_healthy` is in the dev set; the 15 unseen scenarios are all fault scenarios.
- **Single run per scenario**: Each scenario ran once (`n=1`); variance from LLM non-determinism or traffic randomness is not measured.
- **`safe_action` skew**: 14/15 unseen and 5/6 dev normalize to `escalate`, so an always-escalate policy scores `14/15` and `5/6`.

## CI
[.github/workflows/ci.yml](file:///Users/aryantamboli/Downloads/Project%20of%20Aruu/payment_copilot/.github/workflows/ci.yml) runs the MCP/agent/eval unit tests and builds the FastAPI Docker image on push and pull request to `main` (no API key required).
