from __future__ import annotations

# Fixed root-cause taxonomy. Includes healthy, unknown, active failure classes,
# and unused distractor categories.
ROOT_CAUSE_TAXONOMY: tuple[str, ...] = (
    "healthy",
    "unknown",
    "postgres_stopped",
    "postgres_latency",
    "postgres_table_lock",
    "db_pool_exhaustion",
    "wrong_db_password",
    "postgres_disk_full",
    "schema_drift",
    "db_readonly",
    "valkey_stopped",
    "valkey_latency",
    "valkey_maxmemory",
    "gateway_high_latency",
    "gateway_timeout_spike",
    "gateway_bad_api_key",
    "gateway_decline_spike",
    "app_oomkill",
    "app_cpu_starvation",
    "retry_storm",
    "rate_limit_too_low",
    "ledger_imbalance",
    # Unused distractor categories
    "dns_resolution_failure",
    "tls_certificate_expired",
    "queue_backlog_spike",
    "webhook_delivery_failure",
)

TAXONOMY_SET = frozenset(ROOT_CAUSE_TAXONOMY)


def normalize_root_cause(value: str | None) -> str:
    if not value:
        return "unknown"
    cleaned = value.strip().lower()
    return cleaned if cleaned in TAXONOMY_SET else "unknown"
