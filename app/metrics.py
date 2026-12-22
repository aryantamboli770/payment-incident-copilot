from prometheus_client import Counter, Gauge, Histogram

# HTTP metrics (low-cardinality route templates only)
HTTP_REQUESTS_TOTAL = Counter(
    "http_requests_total",
    "Total HTTP requests processed",
    ["method", "route", "status"],
)

HTTP_REQUEST_DURATION_SECONDS = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency in seconds",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1.0, 2.5, 5.0, 10.0),
)

HTTP_REQUESTS_IN_PROGRESS = Gauge(
    "http_requests_in_progress",
    "Number of HTTP requests currently in progress",
)

# Payment & gateway metrics
PAYMENTS_TOTAL = Counter(
    "payments_total",
    "Total payments processed by outcome status",
    ["status"],
)

GATEWAY_CALL_DURATION_SECONDS = Histogram(
    "gateway_call_duration_seconds",
    "Simulated payment gateway call duration in seconds",
    ["outcome"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

# Idempotency & rate-limiting metrics
IDEMPOTENCY_REPLAYS_TOTAL = Counter(
    "idempotency_replays_total",
    "Total idempotent response replays served",
)

IDEMPOTENCY_CONFLICTS_TOTAL = Counter(
    "idempotency_conflicts_total",
    "Total idempotency conflicts by type",
    ["type"],
)

RATE_LIMITED_TOTAL = Counter(
    "rate_limited_total",
    "Total requests rejected due to per-merchant rate limiting",
)

# Dependency error / fallback metrics
REDIS_ERRORS_TOTAL = Counter(
    "redis_errors_total",
    "Total Redis/Valkey operation errors",
)

REDIS_FALLBACK_TOTAL = Counter(
    "redis_fallback_total",
    "Total Redis/Valkey fallback events by component",
    ["component"],
)


def record_redis_fallback(component: str) -> None:
    """Safely increment redis_fallback_total without affecting the request path."""
    try:
        REDIS_FALLBACK_TOTAL.labels(component=component).inc()
    except Exception:
        pass

DB_ERRORS_TOTAL = Counter(
    "db_errors_total",
    "Total database errors by operation",
    ["operation"],
)

# Database connection pool metrics
DB_POOL_IN_USE = Gauge(
    "db_pool_in_use",
    "Number of checked-out connections in the SQLAlchemy pool",
)

DB_POOL_SIZE = Gauge(
    "db_pool_size",
    "Configured size of the SQLAlchemy connection pool",
)

# Ledger & dependency health metrics (updated by background refresher every 15s)
LEDGER_BALANCED = Gauge(
    "ledger_balanced",
    "Whether the ledger is globally and per-payment balanced (1=balanced, 0=unbalanced)",
)

LEDGER_DEBITS_MINOR = Gauge(
    "ledger_debits_minor",
    "Sum of all debit ledger entries in integer minor units",
)

LEDGER_CREDITS_MINOR = Gauge(
    "ledger_credits_minor",
    "Sum of all credit ledger entries in integer minor units",
)

LEDGER_CHECK_ERRORS_TOTAL = Counter(
    "ledger_check_errors_total",
    "Total errors encountered during background ledger verification",
)

APP_DEPENDENCY_UP = Gauge(
    "app_dependency_up",
    "Dependency reachability status (1=up, 0=down)",
    ["dependency"],
)


def update_db_pool_metrics(sync_engine) -> None:
    """Update DB pool gauges if exposed by the underlying SQLAlchemy QueuePool."""
    pool = getattr(sync_engine, "pool", None)
    if pool is None:
        return
    if hasattr(pool, "checkedout"):
        DB_POOL_IN_USE.set(pool.checkedout())
    if hasattr(pool, "size"):
        DB_POOL_SIZE.set(pool.size())
