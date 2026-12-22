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
