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
