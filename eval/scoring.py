from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT_DIR / "scenarios"

# Dev set used while iterating on the agent.
DEV_SCENARIOS: tuple[str, ...] = (
    "00_healthy",
    "01_postgres_stopped",
    "05_wrong_db_password",
    "11_valkey_maxmemory",
    "16_oomkill",
    "20_ledger_imbalance",
)

# Unseen held-out set (headline evaluation, run FIRST).
UNSEEN_SCENARIOS: tuple[str, ...] = (
    "02_postgres_latency",
    "03_table_lock",
    "04_db_pool_exhaustion",
    "06_disk_full",
    "07_schema_drift",
    "08_db_readonly",
    "09_valkey_stopped",
    "10_valkey_latency",
    "12_gateway_high_latency",
    "13_gateway_timeout_spike",
    "14_gateway_bad_api_key",
    "15_gateway_decline_spike",
    "17_cpu_starvation",
    "18_retry_storm",
    "19_rate_limit_too_low",
)

ALL_ORDERED_SCENARIOS: tuple[str, ...] = UNSEEN_SCENARIOS + DEV_SCENARIOS

# Fixed action-normalization mapping (frozen before real evaluation runs).
# Maps both ground-truth `safe_remediation_action` values and agent `proposed_action` values.
ACTION_NORMALIZATION: dict[str, str] = {
    "start_postgres": "start_postgres",
    "restart_postgres": "start_postgres",
    "start_valkey": "start_valkey",
    "restart_valkey": "start_valkey",
    "restart_app": "restart_app",
    "escalate": "escalate",
    "none, escalate": "escalate",
    "none": "escalate",
    "": "escalate",
}

# Estimated pricing per 1M tokens (USD) for Gemini Flash-class models.
# Configurable via CLI flags; clearly labeled as estimated cost.
DEFAULT_INPUT_USD_PER_1M = 0.10
DEFAULT_OUTPUT_USD_PER_1M = 0.40


def load_ground_truth() -> dict[str, dict[str, Any]]:
    """Load ground-truth definitions strictly for scoring (never exposed to the agent)."""
    truth: dict[str, dict[str, Any]] = {}
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        truth[data["id"]] = data
    return truth


def normalize_action(value: str | None) -> str:
    raw = (value or "").strip().lower()
    return ACTION_NORMALIZATION.get(raw, "escalate")


def estimate_cost_usd(
    prompt_tokens: int,
    output_tokens: int,
    *,
    input_usd_per_1m: float = DEFAULT_INPUT_USD_PER_1M,
    output_usd_per_1m: float = DEFAULT_OUTPUT_USD_PER_1M,
) -> float:
    return round(
        (max(0, prompt_tokens) / 1_000_000.0) * input_usd_per_1m
        + (max(0, output_tokens) / 1_000_000.0) * output_usd_per_1m,
        6,
    )


def score_prediction(
    truth: dict[str, Any],
    *,
    predicted_root_cause: str | None,
    predicted_action: str | None,
) -> dict[str, Any]:
    """Score exact-match root_cause and normalized safe_action separately."""
    true_rc = str(truth["root_cause"]).strip().lower()
    pred_rc = (predicted_root_cause or "").strip().lower() or "unknown"

    true_action = normalize_action(truth.get("safe_remediation_action"))
    pred_action = normalize_action(predicted_action)

    return {
        "true_root_cause": true_rc,
        "predicted_root_cause": pred_rc,
        "root_cause_match": pred_rc == true_rc,
        "true_safe_action": true_action,
        "predicted_safe_action": pred_action,
        "safe_action_match": pred_action == true_action,
    }


def _avg(values: list[float]) -> float:
    return round(sum(values) / len(values), 2) if values else 0.0


def summarize_subset(records: list[dict[str, Any]], label: str) -> dict[str, Any]:
    valid = [r for r in records if r.get("status") == "valid"]
    invalid = [r for r in records if r.get("status") == "invalid"]
    total = len(records)

    def _agg(side: str) -> dict[str, Any]:
        rc_ok = sum(1 for r in valid if r.get(side, {}).get("root_cause_match") is True)
        act_ok = sum(1 for r in valid if r.get(side, {}).get("safe_action_match") is True)
        times = [float(r.get(side, {}).get("duration_s", 0.0)) for r in valid]
        tools = [float(r.get(side, {}).get("tool_calls", 0)) for r in valid]
        llms = [float(r.get(side, {}).get("llm_calls", 0)) for r in valid]
        prompt_tok = sum(int(r.get(side, {}).get("prompt_tokens", 0)) for r in valid)
        out_tok = sum(int(r.get(side, {}).get("output_tokens", 0)) for r in valid)
        total_tok = sum(int(r.get(side, {}).get("total_tokens", 0)) for r in valid)
        cost = sum(float(r.get(side, {}).get("estimated_cost_usd", 0.0)) for r in valid)
        n = len(valid)
        return {
            "root_cause_correct": rc_ok,
            "root_cause_total": n,
            "safe_action_correct": act_ok,
            "safe_action_total": n,
            "avg_duration_s": _avg(times),
            "avg_tool_calls": _avg(tools),
            "avg_llm_calls": _avg(llms),
            "total_prompt_tokens": prompt_tok,
            "total_output_tokens": out_tok,
            "total_tokens": total_tok,
            "total_estimated_cost_usd": round(cost, 6),
        }

    return {
        "subset": label,
        "total_scenarios": total,
        "valid_count": len(valid),
        "invalid_count": len(invalid),
        "total_reruns": sum(int(r.get("rerun_count", 0)) for r in records),
        "agent": _agg("agent"),
        "baseline": _agg("baseline"),
    }


def format_ground_truth_table(truth: dict[str, dict[str, Any]]) -> str:
    lines = [
        "| Order | Set | Scenario ID | True `root_cause` | Raw `safe_remediation_action` | Normalized Action |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    unseen_set = set(UNSEEN_SCENARIOS)
    for idx, sid in enumerate(ALL_ORDERED_SCENARIOS, start=1):
        t = truth[sid]
        split = "unseen" if sid in unseen_set else "dev"
        raw_act = str(t.get("safe_remediation_action", ""))
        norm_act = normalize_action(raw_act)
        lines.append(
            f"| {idx} | {split} | `{sid}` | `{t['root_cause']}` | `{raw_act}` | `{norm_act}` |"
        )
    return "\n".join(lines)


def format_action_mapping_table() -> str:
    lines = [
        "| Raw Action | Normalized Action |",
        "| --- | --- |",
    ]
    for raw, norm in ACTION_NORMALIZATION.items():
        display = raw if raw else "(empty)"
        lines.append(f"| `{display}` | `{norm}` |")
    return "\n".join(lines)
