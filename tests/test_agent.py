from __future__ import annotations

import json
from pathlib import Path
import signal
import subprocess
import sys
from unittest.mock import patch

from langgraph.types import Command
import pytest

from agent.audit import AuditLogger
from agent.executor import execute_action
from agent.graph import (
    DEFAULT_ALERT,
    ERROR_COUNTERS_PROMQL,
    MAX_TOOL_CALLS,
    PAYMENTS_AND_HTTP_PROMQL,
    build_agent_graph,
)
from agent.llm import LLMResponse
from agent.taxonomy import ROOT_CAUSE_TAXONOMY
from scripts import scenario as scenario_mod


class FakeLLM:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = list(responses)
        self.calls = 0

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        payload = self._responses[self.calls]
        self.calls += 1
        return LLMResponse(
            text=json.dumps(payload),
            prompt_tokens=100,
            output_tokens=25,
            total_tokens=125,
        )


def test_taxonomy_has_healthy_unknown_and_distractors():
    assert "healthy" in ROOT_CAUSE_TAXONOMY
    assert "unknown" in ROOT_CAUSE_TAXONOMY
    assert "dns_resolution_failure" in ROOT_CAUSE_TAXONOMY
    assert "tls_certificate_expired" in ROOT_CAUSE_TAXONOMY


def test_promql_labels_each_counter_separately():
    for label in ("db_errors", "redis_errors", "redis_fallback", "rate_limited", "idempotency_replays"):
        assert f'"counter", "{label}"' in ERROR_COUNTERS_PROMQL
        assert "label_replace" in ERROR_COUNTERS_PROMQL
    assert '"kind", "payments"' in PAYMENTS_AND_HTTP_PROMQL
    assert '"kind", "http"' in PAYMENTS_AND_HTTP_PROMQL


def test_agent_interrupts_and_rejects_without_running_action(tmp_path: Path):
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditLogger(audit_path)
    executed: list[tuple[str, bool]] = []

    def fake_executor(action, *, approved, project):
        executed.append((action, approved))
        return {"action": action, "status": "rejected" if not approved else "succeeded", "executed": approved, "detail": "fake"}

    llm = FakeLLM(
        [
            {
                "competing_hypotheses": ["postgres_stopped", "wrong_db_password"],
                "hypothesis_root_cause": "postgres_stopped",
                "reasoning": "postgres container exited",
                "done": False,
                "next_tool": "query_logs",
                "next_args": {"service": "postgres", "since_minutes": 5, "limit": 10},
            },
            {
                "competing_hypotheses": ["postgres_stopped", "wrong_db_password"],
                "hypothesis_root_cause": "postgres_stopped",
                "reasoning": "confirmed in logs",
                "done": True,
                "next_tool": None,
                "next_args": {},
            },
            {
                "summary": "PostgreSQL is stopped.",
                "timeline": ["Detected postgres down", "Confirmed container exited"],
                "root_cause": "postgres_stopped",
                "evidence": ["postgres state=exited"],
                "impact": "Payments returning 500",
                "fix": "Start postgres container",
                "confidence": "high",
                "proposed_action": "start_postgres",
            },
        ]
    )

    graph = build_agent_graph(
        llm=llm,
        tool_runner=lambda name, args: {"ok": True, "tool": name},
        audit=audit,
        action_executor=fake_executor,
    )
    cfg = {"configurable": {"thread_id": "t-reject"}}
    state = {
        "incident_id": "inc-test-reject",
        "alert": DEFAULT_ALERT,
        "project": "payment_lab",
        "tool_calls": 0,
        "llm_calls": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "evidence_log": [],
        "llm_chosen_calls": [],
    }

    graph.invoke(state, cfg)
    snap = graph.get_state(cfg)
    assert snap.next
    assert executed == []

    final = graph.invoke(Command(resume="no"), cfg)
    assert final["approval"] == "rejected"
    assert final["approved"] is False
    assert executed == [("start_postgres", False)]
    assert final["report"]["llm_chosen_calls"] == [
        {"tool": "query_logs", "args": {"service": "postgres", "since_minutes": 5, "limit": 10}}
    ]

    audit_lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines()]
    types = [ln["type"] for ln in audit_lines]
    assert "tool_call" in types
    assert "proposal" in types
    assert "approval" in types
    assert "action_result" in types


def test_agent_executes_only_after_yes_approval(tmp_path: Path):
    audit = AuditLogger(tmp_path / "audit.jsonl")
    executed: list[tuple[str, bool]] = []

    def fake_executor(action, *, approved, project):
        executed.append((action, approved))
        return {"action": action, "status": "succeeded", "executed": True, "detail": "started"}

    llm = FakeLLM(
        [
            {
                "competing_hypotheses": ["valkey_stopped", "valkey_maxmemory"],
                "hypothesis_root_cause": "valkey_stopped",
                "reasoning": "valkey down",
                "done": False,
                "next_tool": "query_logs",
                "next_args": {"service": "valkey", "since_minutes": 5, "limit": 5},
            },
            {
                "competing_hypotheses": ["valkey_stopped", "valkey_maxmemory"],
                "hypothesis_root_cause": "valkey_stopped",
                "reasoning": "confirmed",
                "done": True,
                "next_tool": None,
                "next_args": {},
            },
            {
                "summary": "Valkey is stopped.",
                "timeline": ["Detected valkey down"],
                "root_cause": "valkey_stopped",
                "evidence": ["valkey exited"],
                "impact": "Falling back to Postgres",
                "fix": "Start valkey",
                "confidence": "high",
                "proposed_action": "start_valkey",
            },
        ]
    )

    graph = build_agent_graph(
        llm=llm,
        tool_runner=lambda name, args: {"ok": True},
        audit=audit,
        action_executor=fake_executor,
    )
    cfg = {"configurable": {"thread_id": "t-approve"}}
    graph.invoke(
        {
            "incident_id": "inc-test-approve",
            "alert": DEFAULT_ALERT,
            "project": "payment_lab",
            "tool_calls": 0,
            "llm_calls": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "evidence_log": [],
            "llm_chosen_calls": [],
        },
        cfg,
    )
    assert executed == []

    final = graph.invoke(Command(resume="yes"), cfg)
    assert final["approval"] == "approved"
    assert executed == [("start_valkey", True)]


def test_tool_call_cap_is_enforced(tmp_path: Path):
    audit_path = tmp_path / "audit.jsonl"
    audit = AuditLogger(audit_path)
    calls = 0

    def counting_tool(name, args):
        nonlocal calls
        calls += 1
        return {"ok": True}

    llm = FakeLLM(
        [
            {
                "hypothesis_root_cause": "unknown",
                "reasoning": "checking",
                "done": False,
                "next_tool": "get_container_status",
                "next_args": {},
            },
            {
                "summary": "Weak evidence.",
                "timeline": [],
                "root_cause": "not_in_taxonomy",
                "evidence": [],
                "impact": "Unknown",
                "fix": "Escalate",
                "confidence": "low",
                "proposed_action": "drop_database",
            },
        ]
    )
    graph = build_agent_graph(
        llm=llm,
        tool_runner=counting_tool,
        audit=audit,
    )
    cfg = {"configurable": {"thread_id": "t-cap"}}
    final = graph.invoke(
        {
            "incident_id": "inc-test-cap",
            "alert": DEFAULT_ALERT,
            "project": "payment_lab",
            "tool_calls": MAX_TOOL_CALLS - 1,
            "llm_calls": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "evidence_log": [],
            "llm_chosen_calls": [],
        },
        cfg,
    )
    assert calls == 1
    assert final["tool_calls"] == MAX_TOOL_CALLS
    assert final["report"]["root_cause"] == "unknown"
    assert final["proposed_action"] == "escalate"
    assert final["action_result"]["status"] == "escalated"

    audit_lines = [json.loads(ln) for ln in audit_path.read_text(encoding="utf-8").splitlines()]
    assert any(ln["type"] == "tool_call_blocked" for ln in audit_lines)


def test_executor_uses_docker_start_never_compose_up():
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid_pg\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="cid_pg\n", stderr="")

    with patch("agent.executor.subprocess.run", side_effect=fake_run):
        res = execute_action("start_postgres", approved=True, project="payment_lab")

    assert res["status"] == "succeeded"
    assert calls[1] == ["docker", "start", "cid_pg"]
    assert all(c[:2] != ["docker", "compose"] for c in calls)


def test_executor_blocks_unapproved_and_non_allowlisted():
    with patch("agent.executor.subprocess.run") as mock_run:
        r1 = execute_action("start_postgres", approved=False, project="payment_lab")
        r2 = execute_action("restart_postgres", approved=True, project="payment_lab")
    assert r1["status"] == "rejected"
    assert r1["executed"] is False
    assert r2["status"] == "escalated"
    assert r2["executed"] is False
    mock_run.assert_not_called()


def test_scenario_preflight_blocks_when_existing_process_found():
    fake_ps = subprocess.CompletedProcess(
        ["ps", "-eo", "pid,command"],
        0,
        stdout="  PID COMMAND\n99999 python3 scripts/traffic.py --rps 5\n",
        stderr="",
    )
    with patch("scripts.scenario.subprocess.run", return_value=fake_ps):
        hits = scenario_mod.find_existing_lab_processes(self_pid=1)
        assert len(hits) == 1
        assert "scripts/traffic.py" in hits[0]
        with pytest.raises(SystemExit) as exc:
            scenario_mod.preflight_no_stray_processes()
        assert exc.value.code == 2


def test_scenario_registers_sigint_and_sigterm_handlers():
    registered = {}

    def fake_signal(sig, handler):
        registered[sig] = handler

    with (
        patch("scripts.scenario.preflight_no_stray_processes"),
        patch("scripts.scenario.run_scenario", return_value={"scenario_id": "00_healthy", "passed": True}),
        patch("scripts.scenario.signal.signal", side_effect=fake_signal),
        patch.object(sys, "argv", ["scenario.py", "run", "00_healthy"]),
    ):
        scenario_mod.main()

    assert signal.SIGINT in registered
    assert signal.SIGTERM in registered
    with pytest.raises(KeyboardInterrupt):
        registered[signal.SIGTERM](signal.SIGTERM, None)


def test_graph_blocks_early_conclude_until_two_hypotheses_and_followup_call(tmp_path: Path):
    audit = AuditLogger(tmp_path / "audit.jsonl")
    llm = FakeLLM(
        [
            # Attempt 1: tries to stop early with only 1 hypothesis and no tool call
            {
                "competing_hypotheses": ["unknown"],
                "hypothesis_root_cause": "unknown",
                "reasoning": "only one guess",
                "done": True,
                "next_tool": None,
                "next_args": {},
            },
            # Attempt 2: lists 2 competing hypotheses, still tries done=True without a follow-up call
            {
                "competing_hypotheses": ["hypothesis_a", "hypothesis_b"],
                "hypothesis_root_cause": "unknown",
                "reasoning": "still no follow-up",
                "done": True,
                "next_tool": None,
                "next_args": {},
            },
            # Attempt 3: lists 2 competing hypotheses and runs 1 separating tool call
            {
                "competing_hypotheses": ["hypothesis_a", "hypothesis_b"],
                "hypothesis_root_cause": "unknown",
                "reasoning": "separating hypotheses",
                "done": True,
                "next_tool": "query_logs",
                "next_args": {"service": "postgres", "since_minutes": 5, "limit": 10},
            },
            # Final conclude
            {
                "summary": "Concluded after separating hypotheses.",
                "timeline": [],
                "root_cause": "unknown",
                "evidence": [],
                "impact": "Unknown",
                "fix": "Escalate",
                "confidence": "low",
                "proposed_action": "escalate",
            },
        ]
    )

    graph = build_agent_graph(
        llm=llm,
        tool_runner=lambda name, args: {"ok": True, "tool": name},
        audit=audit,
    )
    cfg = {"configurable": {"thread_id": "t-gate"}}
    final = graph.invoke(
        {
            "incident_id": "inc-test-gate",
            "alert": DEFAULT_ALERT,
            "project": "payment_lab",
            "tool_calls": 0,
            "llm_calls": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "evidence_log": [],
            "llm_chosen_calls": [],
        },
        cfg,
    )
    # 3 investigate LLM calls + 1 conclude LLM call = 4
    assert final["llm_calls"] == 4
    assert len(final["report"]["competing_hypotheses"]) == 2
    assert len(final["report"]["llm_chosen_calls"]) == 1
    assert final["report"]["llm_chosen_calls"][0]["tool"] == "query_logs"
    assert final["tool_calls"] == 7
