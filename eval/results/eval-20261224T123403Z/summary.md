# Frozen Agent Evaluation Summary (`gemini-3.5-flash-lite`)

### Headline: 15 Unseen Scenarios (`valid=15/15`, `invalid=0`, `reruns=0`)

| Metric | Frozen Agent | Logs-Only Baseline |
| --- | --- | --- |
| Exact `root_cause` | 9/15 | 7/15 |
| Normalized `safe_action` | 15/15 | 15/15 |
| Avg Time to Diagnose (s) | 13.28 | 2.35 |
| Avg Tool Calls | 7.0 | 0.0 |
| Avg LLM Calls | 3.53 | 1.0 |
| Total Tokens | 330836 | 160456 |
| Estimated Cost (USD) | $0.036310 | $0.016358 |

### Dev Set: 6 Scenarios (used during tuning) (`valid=6/6`, `invalid=0`, `reruns=0`)

| Metric | Frozen Agent | Logs-Only Baseline |
| --- | --- | --- |
| Exact `root_cause` | 6/6 | 3/6 |
| Normalized `safe_action` | 5/6 | 6/6 |
| Avg Time to Diagnose (s) | 13.83 | 1.73 |
| Avg Tool Calls | 7.33 | 0.0 |
| Avg LLM Calls | 4.0 | 1.0 |
| Total Tokens | 153049 | 63214 |
| Estimated Cost (USD) | $0.016796 | $0.006430 |

### Per-Scenario Results

| Set | Scenario | Status | True RC | Agent RC | Agent OK | Base RC | Base OK | Base Lines | Agent Calls (T/L) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| unseen | `02_postgres_latency` | `valid` | `postgres_latency` | `healthy` | N | `healthy` | N | 95 | 7/3 |
| unseen | `03_table_lock` | `valid` | `postgres_table_lock` | `postgres_table_lock` | Y | `healthy` | N | 2 | 7/3 |
| unseen | `04_db_pool_exhaustion` | `valid` | `db_pool_exhaustion` | `schema_drift` | N | `db_pool_exhaustion` | Y | 4 | 7/3 |
| unseen | `06_disk_full` | `valid` | `postgres_disk_full` | `postgres_disk_full` | Y | `postgres_disk_full` | Y | 6 | 7/4 |
| unseen | `07_schema_drift` | `valid` | `schema_drift` | `schema_drift` | Y | `schema_drift` | Y | 6 | 7/4 |
| unseen | `08_db_readonly` | `valid` | `db_readonly` | `db_readonly` | Y | `db_readonly` | Y | 8 | 7/4 |
| unseen | `09_valkey_stopped` | `valid` | `valkey_stopped` | `valkey_stopped` | Y | `valkey_stopped` | Y | 95 | 7/3 |
| unseen | `10_valkey_latency` | `valid` | `valkey_latency` | `gateway_timeout_spike` | N | `healthy` | N | 96 | 7/4 |
| unseen | `12_gateway_high_latency` | `valid` | `gateway_high_latency` | `gateway_decline_spike` | N | `healthy` | N | 97 | 7/3 |
| unseen | `13_gateway_timeout_spike` | `valid` | `gateway_timeout_spike` | `gateway_timeout_spike` | Y | `gateway_timeout_spike` | Y | 97 | 7/4 |
| unseen | `14_gateway_bad_api_key` | `valid` | `gateway_bad_api_key` | `gateway_bad_api_key` | Y | `gateway_bad_api_key` | Y | 95 | 7/4 |
| unseen | `15_gateway_decline_spike` | `valid` | `gateway_decline_spike` | `gateway_decline_spike` | Y | `healthy` | N | 94 | 7/4 |
| unseen | `17_cpu_starvation` | `valid` | `app_cpu_starvation` | `gateway_decline_spike` | N | `healthy` | N | 97 | 7/2 |
| unseen | `18_retry_storm` | `valid` | `retry_storm` | `gateway_timeout_spike` | N | `gateway_timeout_spike` | N | 100 | 7/3 |
| unseen | `19_rate_limit_too_low` | `valid` | `rate_limit_too_low` | `rate_limit_too_low` | Y | `healthy` | N | 111 | 7/5 |
| dev | `00_healthy` | `valid` | `healthy` | `healthy` | Y | `gateway_timeout_spike` | N | 97 | 7/4 |
| dev | `01_postgres_stopped` | `valid` | `postgres_stopped` | `postgres_stopped` | Y | `postgres_stopped` | Y | 3 | 8/4 |
| dev | `05_wrong_db_password` | `valid` | `wrong_db_password` | `wrong_db_password` | Y | `wrong_db_password` | Y | 2 | 7/3 |
| dev | `11_valkey_maxmemory` | `valid` | `valkey_maxmemory` | `valkey_maxmemory` | Y | `valkey_maxmemory` | Y | 96 | 7/5 |
| dev | `16_oomkill` | `valid` | `app_oomkill` | `app_oomkill` | Y | `gateway_timeout_spike` | N | 96 | 7/4 |
| dev | `20_ledger_imbalance` | `valid` | `ledger_imbalance` | `ledger_imbalance` | Y | `healthy` | N | 96 | 8/4 |
