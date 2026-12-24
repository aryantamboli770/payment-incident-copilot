from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

from agent.audit import AuditLogger
from agent.llm import LLMResponse
from eval import baseline, run_eval, scoring


def test_split_orders_unseen_15_first_then_dev_6():
    assert len(scoring.UNSEEN_SCENARIOS) == 15
    assert len(scoring.DEV_SCENARIOS) == 6
    assert set(scoring.UNSEEN_SCENARIOS).isdisjoint(set(scoring.DEV_SCENARIOS))
    assert scoring.ALL_ORDERED_SCENARIOS[:15] == scoring.UNSEEN_SCENARIOS
    assert scoring.ALL_ORDERED_SCENARIOS[15:] == scoring.DEV_SCENARIOS


def test_score_prediction_exact_match_and_action_normalization():
    truth = {
        "root_cause": "postgres_stopped",
        "safe_remediation_action": "restart_postgres",
    }
    scored = scoring.score_prediction(
        truth,
        predicted_root_cause="postgres_stopped",
        predicted_action="start_postgres",
    )
    assert scored["root_cause_match"] is True
    assert scored["safe_action_match"] is True
    assert "component_match" not in scored

    wrong = scoring.score_prediction(
        truth,
        predicted_root_cause="wrong_db_password",
        predicted_action="escalate",
    )
    assert wrong["root_cause_match"] is False
    assert wrong["safe_action_match"] is False
    assert scoring.normalize_action("none, escalate") == "escalate"
    assert scoring.normalize_action("restart_valkey") == "start_valkey"


def test_summarize_subset_uses_counts_and_drops_component_match():
    records = [
        {
            "scenario_id": "02_postgres_latency",
            "status": "valid",
            "rerun_count": 0,
            "agent": {
                "root_cause_match": True,
                "safe_action_match": True,
                "duration_s": 2.0,
                "tool_calls": 7,
                "llm_calls": 3,
                "prompt_tokens": 1000,
                "output_tokens": 100,
                "total_tokens": 1100,
                "estimated_cost_usd": 0.00014,
            },
            "baseline": {
                "root_cause_match": False,
                "safe_action_match": True,
                "duration_s": 0.5,
                "tool_calls": 0,
                "llm_calls": 1,
                "prompt_tokens": 500,
                "output_tokens": 50,
                "total_tokens": 550,
                "estimated_cost_usd": 0.00007,
            },
        },
        {
            "scenario_id": "03_table_lock",
            "status": "invalid",
            "invalid_reason": "api_or_quota: 503 UNAVAILABLE",
            "rerun_count": 1,
        },
    ]
    sub = scoring.summarize_subset(records, "unseen_15")
    assert sub["valid_count"] == 1
    assert sub["invalid_count"] == 1
    assert sub["total_reruns"] == 1
    assert sub["agent"]["root_cause_correct"] == 1
    assert sub["agent"]["root_cause_total"] == 1
    assert "component_match" not in sub["agent"]


def test_resume_skips_valid_and_reruns_invalid(tmp_path: Path):
    results_path = tmp_path / "results.jsonl"
    # Wrong answer that is valid MUST be skipped on resume.
    run_eval.append_record(
        results_path,
        {"scenario_id": "02_postgres_latency", "status": "valid", "rerun_count": 0},
    )
    run_eval.append_record(
        results_path,
        {"scenario_id": "03_table_lock", "status": "invalid", "invalid_reason": "503", "rerun_count": 0},
    )
    loaded = run_eval.load_completed_records(results_path)
    assert loaded["02_postgres_latency"]["status"] == "valid"
    assert loaded["03_table_lock"]["status"] == "invalid"


def test_is_api_or_quota_error_is_strict():
    assert run_eval.is_api_or_quota_error(RuntimeError("429 RESOURCE_EXHAUSTED")) is True
    assert run_eval.is_api_or_quota_error(RuntimeError("503 UNAVAILABLE")) is True
    assert run_eval.is_api_or_quota_error(RuntimeError("bad JSON output")) is False
    assert run_eval.is_api_or_quota_error(ValueError("agent step cap hit")) is False


def test_baseline_handles_bad_json_as_unknown_and_counts_lines():
    class BadJsonLLM:
        def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
            return LLMResponse(text="not json at all", prompt_tokens=50, output_tokens=10, total_tokens=60)

    res = baseline.run_baseline(
        llm=BadJsonLLM(),
        alert="Check the payment service.",
        app_logs={"entries": [{"event": "e1"}, {"event": "e2"}], "line_count": 2, "truncated": False},
    )
    assert res["bad_json"] is True
    assert res["root_cause"] == "unknown"
    assert res["log_lines"] == 2
    assert res["total_tokens"] == 60


def test_frozen_agent_eval_never_executes_proposed_action(tmp_path: Path):
    class ProposeStartLLM:
        def __init__(self) -> None:
            self.n = 0

        def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
            self.n += 1
            if self.n == 1:
                return LLMResponse(
                    text=json.dumps(
                        {
                            "competing_hypotheses": ["postgres_stopped", "wrong_db_password"],
                            "hypothesis_root_cause": "postgres_stopped",
                            "reasoning": "check",
                            "done": True,
                            "next_tool": "get_container_status",
                            "next_args": {},
                        }
                    ),
                    prompt_tokens=10,
                    output_tokens=10,
                    total_tokens=20,
                )
            return LLMResponse(
                text=json.dumps(
                    {
                        "summary": "pg stopped",
                        "timeline": [],
                        "root_cause": "postgres_stopped",
                        "evidence": [],
                        "impact": "down",
                        "fix": "start pg",
                        "confidence": "high",
                        "proposed_action": "start_postgres",
                    }
                ),
                prompt_tokens=10,
                output_tokens=10,
                total_tokens=20,
            )

    with patch("agent.executor.subprocess.run") as mock_run:
        res = asyncio.run(
            run_eval._run_frozen_agent_never_execute(
                llm=ProposeStartLLM(),
                project="payment_lab",
                alert="Check the payment service.",
                audit=AuditLogger(tmp_path / "audit.jsonl"),
                input_usd_per_1m=0.10,
                output_usd_per_1m=0.40,
                dry_run=True,
            )
        )
    assert res["proposed_action"] == "start_postgres"
    mock_run.assert_not_called()
