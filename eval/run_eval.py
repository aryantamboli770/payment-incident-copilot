from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from langgraph.types import Command
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent.audit import AuditLogger
from agent.graph import DEFAULT_ALERT, build_agent_graph
from agent.llm import GeminiClient, LLMClient, LLMResponse
from eval.baseline import collect_baseline_app_logs, run_baseline
from eval.scoring import (
    ALL_ORDERED_SCENARIOS,
    DEFAULT_INPUT_USD_PER_1M,
    DEFAULT_OUTPUT_USD_PER_1M,
    DEV_SCENARIOS,
    UNSEEN_SCENARIOS,
    estimate_cost_usd,
    format_action_mapping_table,
    format_ground_truth_table,
    load_ground_truth,
    score_prediction,
    summarize_subset,
)
from scripts.scenario import find_existing_lab_processes

ROOT_DIR = Path(__file__).resolve().parent.parent
RESULTS_ROOT = ROOT_DIR / "eval" / "results"
TOOL_TIMEOUT_S = 15.0


class FakeEvalLLM:
    """Deterministic fake LLM for --dry-run (zero API quota)."""

    model = "fake-llm-dry-run"

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        if "competing_hypotheses" in user_prompt and "next_tool" in user_prompt:
            return LLMResponse(
                text=json.dumps(
                    {
                        "competing_hypotheses": ["postgres_stopped", "wrong_db_password"],
                        "hypothesis_root_cause": "unknown",
                        "reasoning": "dry-run fake hypothesis",
                        "done": True,
                        "next_tool": "get_container_status",
                        "next_args": {},
                    }
                ),
                prompt_tokens=150,
                output_tokens=40,
                total_tokens=190,
            )
        return LLMResponse(
            text=json.dumps(
                {
                    "summary": "dry-run fake conclusion",
                    "timeline": ["dry-run"],
                    "root_cause": "unknown",
                    "evidence": ["dry-run"],
                    "impact": "dry-run",
                    "fix": "escalate",
                    "confidence": "low",
                    "proposed_action": "escalate",
                }
            ),
            prompt_tokens=120,
            output_tokens=30,
            total_tokens=150,
        )


def is_api_or_quota_error(exc: Exception) -> bool:
    """Return True strictly for upstream API/quota/availability failures."""
    msg = str(exc).upper()
    return any(
        token in msg
        for token in (
            "429",
            "RESOURCE_EXHAUSTED",
            "503",
            "UNAVAILABLE",
            "QUOTA",
            "RATE LIMIT",
            "APIKEY",
            "API_KEY_INVALID",
            "DEADLINE_EXCEEDED",
            "CONNECTIONERROR",
            "CONNECTERROR",
        )
    )


def load_completed_records(results_path: Path) -> dict[str, dict[str, Any]]:
    """Return latest record per scenario_id from results.jsonl."""
    latest: dict[str, dict[str, Any]] = {}
    if not results_path.exists():
        return latest
    for line in results_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        sid = rec.get("scenario_id")
        if sid:
            latest[sid] = rec
    return latest


def append_record(results_path: Path, record: dict[str, Any]) -> None:
    results_path.parent.mkdir(parents=True, exist_ok=True)
    with open(results_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str) + "\n")


async def _run_frozen_agent_never_execute(
    *,
    llm: LLMClient,
    project: str,
    alert: str,
    audit: AuditLogger,
    input_usd_per_1m: float,
    output_usd_per_1m: float,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run the frozen LangGraph agent; auto-reject any interrupt so nothing executes."""
    incident_id = f"eval-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    start = time.perf_counter()

    initial_state = {
        "incident_id": incident_id,
        "alert": alert,
        "project": project,
        "tool_calls": 0,
        "llm_calls": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "evidence_log": [],
        "llm_chosen_calls": [],
    }
    config = {"configurable": {"thread_id": incident_id}}

    if dry_run:
        graph = build_agent_graph(
            llm=llm,
            tool_runner=lambda name, args: {"dry_run": True, "tool": name},
            audit=audit,
        )
        state_out = await asyncio.to_thread(graph.invoke, initial_state, config)
        snap = await asyncio.to_thread(graph.get_state, config)
        if snap.next:
            state_out = await asyncio.to_thread(graph.invoke, Command(resume="no"), config)
    else:
        mcp_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "LAB_COMPOSE_PROJECT": project,
            "PROMETHEUS_URL": os.getenv("PROMETHEUS_URL", "http://localhost:9090"),
            "APP_URL": os.getenv("APP_URL", "http://localhost:8000"),
            "PYTHONPATH": str(ROOT_DIR),
        }
        server_params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mcp_server.server"],
            env=mcp_env,
        )
        async with stdio_client(server_params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                loop = asyncio.get_running_loop()

                def tool_runner(name: str, args: dict[str, Any]) -> dict[str, Any]:
                    async def _invoke() -> dict[str, Any]:
                        res = await asyncio.wait_for(
                            session.call_tool(name, arguments=args),
                            timeout=TOOL_TIMEOUT_S,
                        )
                        if res.content:
                            text = getattr(res.content[0], "text", None)
                            if text:
                                try:
                                    return json.loads(text)
                                except json.JSONDecodeError:
                                    return {"raw": text[:2000]}
                        return {"raw": str(res)}

                    fut = asyncio.run_coroutine_threadsafe(_invoke(), loop)
                    return fut.result(timeout=TOOL_TIMEOUT_S + 2.0)

                graph = build_agent_graph(llm=llm, tool_runner=tool_runner, audit=audit)
                state_out = await asyncio.to_thread(graph.invoke, initial_state, config)
                snap = await asyncio.to_thread(graph.get_state, config)
                if snap.next:
                    # Never execute proposed actions during evaluation.
                    state_out = await asyncio.to_thread(graph.invoke, Command(resume="no"), config)

    duration_s = round(time.perf_counter() - start, 2)
    report = state_out.get("report") or {}
    usage = report.get("usage") or {}
    p_tok = int(usage.get("prompt_tokens", 0))
    o_tok = int(usage.get("output_tokens", 0))
    t_tok = int(usage.get("total_tokens", 0))

    return {
        "root_cause": str(report.get("root_cause") or "unknown"),
        "proposed_action": str(state_out.get("proposed_action") or "escalate"),
        "confidence": str(report.get("confidence") or "low"),
        "summary": str(report.get("summary") or ""),
        "competing_hypotheses": list(report.get("competing_hypotheses") or []),
        "llm_chosen_calls": list(report.get("llm_chosen_calls") or []),
        "tool_calls": int(usage.get("tool_calls", 0)),
        "llm_calls": int(usage.get("llm_calls", 0)),
        "prompt_tokens": p_tok,
        "output_tokens": o_tok,
        "total_tokens": t_tok,
        "estimated_cost_usd": estimate_cost_usd(
            p_tok,
            o_tok,
            input_usd_per_1m=input_usd_per_1m,
            output_usd_per_1m=output_usd_per_1m,
        ),
        "duration_s": duration_s,
    }


def write_summary(out_dir: Path, records: list[dict[str, Any]], model_name: str, dry_run: bool) -> dict[str, Any]:
    unseen_set = set(UNSEEN_SCENARIOS)
    dev_set = set(DEV_SCENARIOS)

    unseen_recs = [r for r in records if r.get("scenario_id") in unseen_set]
    dev_recs = [r for r in records if r.get("scenario_id") in dev_set]

    summary = {
        "model": model_name,
        "dry_run": dry_run,
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "unseen": summarize_subset(unseen_recs, "unseen_15"),
        "dev": summarize_subset(dev_recs, "dev_6"),
    }
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    def _subset_md(sub: dict[str, Any], title: str) -> str:
        a = sub["agent"]
        b = sub["baseline"]
        return (
            f"### {title} (`valid={sub['valid_count']}/{sub['total_scenarios']}`, "
            f"`invalid={sub['invalid_count']}`, `reruns={sub['total_reruns']}`)\n\n"
            "| Metric | Frozen Agent | Logs-Only Baseline |\n"
            "| --- | --- | --- |\n"
            f"| Exact `root_cause` | {a['root_cause_correct']}/{a['root_cause_total']} | {b['root_cause_correct']}/{b['root_cause_total']} |\n"
            f"| Normalized `safe_action` | {a['safe_action_correct']}/{a['safe_action_total']} | {b['safe_action_correct']}/{b['safe_action_total']} |\n"
            f"| Avg Time to Diagnose (s) | {a['avg_duration_s']} | {b['avg_duration_s']} |\n"
            f"| Avg Tool Calls | {a['avg_tool_calls']} | {b['avg_tool_calls']} |\n"
            f"| Avg LLM Calls | {a['avg_llm_calls']} | {b['avg_llm_calls']} |\n"
            f"| Total Tokens | {a['total_tokens']} | {b['total_tokens']} |\n"
            f"| Estimated Cost (USD) | ${a['total_estimated_cost_usd']:.6f} | ${b['total_estimated_cost_usd']:.6f} |\n"
        )

    case_rows = [
        "| Set | Scenario | Status | True RC | Agent RC | Agent OK | Base RC | Base OK | Base Lines | Agent Calls (T/L) |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in records:
        if r.get("status") != "valid":
            case_rows.append(
                f"| {r.get('split')} | `{r.get('scenario_id')}` | `invalid` ({r.get('invalid_reason')}) | "
                f"- | - | - | - | - | - | - |"
            )
            continue
        a = r["agent"]
        b = r["baseline"]
        case_rows.append(
            f"| {r.get('split')} | `{r['scenario_id']}` | `valid` | `{a['true_root_cause']}` | "
            f"`{a['predicted_root_cause']}` | {'Y' if a['root_cause_match'] else 'N'} | "
            f"`{b['predicted_root_cause']}` | {'Y' if b['root_cause_match'] else 'N'} | "
            f"{b.get('log_lines', 0)} | {a.get('tool_calls', 0)}/{a.get('llm_calls', 0)} |"
        )

    md = (
        f"# Frozen Agent Evaluation Summary (`{model_name}`{' — DRY RUN' if dry_run else ''})\n\n"
        + _subset_md(summary["unseen"], "Headline: 15 Unseen Scenarios")
        + "\n"
        + _subset_md(summary["dev"], "Dev Set: 6 Scenarios (used during tuning)")
        + "\n### Per-Scenario Results\n\n"
        + "\n".join(case_rows)
        + "\n"
    )
    (out_dir / "summary.md").write_text(md, encoding="utf-8")
    return summary


def run_evaluation(
    *,
    run_id: str,
    dry_run: bool,
    project: str,
    input_usd_per_1m: float,
    output_usd_per_1m: float,
) -> Path:
    truth = load_ground_truth()
    out_dir = RESULTS_ROOT / run_id
    results_path = out_dir / "results.jsonl"
    out_dir.mkdir(parents=True, exist_ok=True)

    if dry_run:
        llm: LLMClient = FakeEvalLLM()
        model_name = "fake-llm-dry-run"
        print("=== GROUND-TRUTH TABLE (ALL 21 SCENARIOS, UNSEEN FIRST) ===")
        print(format_ground_truth_table(truth))
        print("\n=== ACTION NORMALIZATION MAPPING ===")
        print(format_action_mapping_table())
        print()
    else:
        llm = GeminiClient(env_file=str(ROOT_DIR / ".env.agent"))
        model_name = llm.model  # type: ignore[attr-defined]
        strays = find_existing_lab_processes()
        if strays:
            raise RuntimeError(f"Stray lab processes running: {strays}")

    existing = load_completed_records(results_path)
    unseen_set = set(UNSEEN_SCENARIOS)
    audit = AuditLogger(out_dir / "audit.jsonl")

    for sid in ALL_ORDERED_SCENARIOS:
        prev = existing.get(sid)
        if prev and prev.get("status") == "valid":
            print(f"[SKIP valid] {sid}", flush=True)
            continue

        rerun_count = (int(prev.get("rerun_count", 0)) + 1) if prev else 0
        split = "unseen" if sid in unseen_set else "dev"
        gt = truth[sid]

        if dry_run:
            fake_logs = {
                "entries": [{"event": "http_request", "route": "/payments", "status": 201}],
                "line_count": 1,
                "truncated": False,
            }
            agent_raw = asyncio.run(
                _run_frozen_agent_never_execute(
                    llm=llm,
                    project=project,
                    alert=DEFAULT_ALERT,
                    audit=audit,
                    input_usd_per_1m=input_usd_per_1m,
                    output_usd_per_1m=output_usd_per_1m,
                    dry_run=True,
                )
            )
            base_raw = run_baseline(
                llm=llm,
                alert=DEFAULT_ALERT,
                app_logs=fake_logs,
                input_usd_per_1m=input_usd_per_1m,
                output_usd_per_1m=output_usd_per_1m,
            )
            agent_raw.update(
                score_prediction(
                    gt,
                    predicted_root_cause=agent_raw["root_cause"],
                    predicted_action=agent_raw["proposed_action"],
                )
            )
            base_raw.update(
                score_prediction(
                    gt,
                    predicted_root_cause=base_raw["root_cause"],
                    predicted_action=base_raw["proposed_action"],
                )
            )
            record = {
                "scenario_id": sid,
                "split": split,
                "model": model_name,
                "status": "valid",
                "rerun_count": rerun_count,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "agent": agent_raw,
                "baseline": base_raw,
            }
            append_record(results_path, record)
            existing[sid] = record
            continue

        # Real live run against payment_lab
        print(f"\n=== EVAL [{split}] {sid} (rerun={rerun_count}) ===", flush=True)
        strays = find_existing_lab_processes()
        if strays:
            rec = {
                "scenario_id": sid,
                "split": split,
                "model": model_name,
                "status": "invalid",
                "invalid_reason": f"infra: stray lab processes detected: {strays}",
                "rerun_count": rerun_count,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            append_record(results_path, rec)
            existing[sid] = rec
            continue

        hold = subprocess.Popen(
            [".venv/bin/python", "-u", "scripts/scenario.py", "run", sid, "--hold"],
            cwd=str(ROOT_DIR),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            ready = False
            deadline = time.time() + 240
            while time.time() < deadline:
                line = hold.stdout.readline()  # type: ignore[union-attr]
                if not line:
                    break
                if "HOLDING" in line:
                    ready = True
                    break
            if not ready or hold.poll() is not None:
                rec = {
                    "scenario_id": sid,
                    "split": split,
                    "model": model_name,
                    "status": "invalid",
                    "invalid_reason": "infra: scenario did not reach HOLDING state",
                    "rerun_count": rerun_count,
                    "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                }
                append_record(results_path, rec)
                existing[sid] = rec
                continue

            time.sleep(20)
            # Fair baseline: capture generous app logs BEFORE the agent runs.
            baseline_logs = collect_baseline_app_logs(project=project)

            try:
                agent_raw = asyncio.run(
                    _run_frozen_agent_never_execute(
                        llm=llm,
                        project=project,
                        alert=DEFAULT_ALERT,
                        audit=audit,
                        input_usd_per_1m=input_usd_per_1m,
                        output_usd_per_1m=output_usd_per_1m,
                        dry_run=False,
                    )
                )
            except Exception as exc:
                if is_api_or_quota_error(exc):
                    rec = {
                        "scenario_id": sid,
                        "split": split,
                        "model": model_name,
                        "status": "invalid",
                        "invalid_reason": f"api_or_quota: {type(exc).__name__}: {str(exc)[:200]}",
                        "rerun_count": rerun_count,
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    }
                    append_record(results_path, rec)
                    existing[sid] = rec
                    print(f"[INVALID] {sid}: {rec['invalid_reason']}", flush=True)
                    continue
                # Agent self-timeout / internal failure counts as a wrong valid answer.
                agent_raw = {
                    "root_cause": "unknown",
                    "proposed_action": "escalate",
                    "confidence": "low",
                    "summary": f"agent_error: {type(exc).__name__}: {str(exc)[:200]}",
                    "competing_hypotheses": [],
                    "llm_chosen_calls": [],
                    "tool_calls": 0,
                    "llm_calls": 0,
                    "prompt_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                    "duration_s": 0.0,
                }

            try:
                base_raw = run_baseline(
                    llm=llm,
                    alert=DEFAULT_ALERT,
                    app_logs=baseline_logs,
                    input_usd_per_1m=input_usd_per_1m,
                    output_usd_per_1m=output_usd_per_1m,
                )
            except Exception as exc:
                if is_api_or_quota_error(exc):
                    rec = {
                        "scenario_id": sid,
                        "split": split,
                        "model": model_name,
                        "status": "invalid",
                        "invalid_reason": f"api_or_quota_baseline: {type(exc).__name__}: {str(exc)[:200]}",
                        "rerun_count": rerun_count,
                        "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                    }
                    append_record(results_path, rec)
                    existing[sid] = rec
                    print(f"[INVALID] {sid}: {rec['invalid_reason']}", flush=True)
                    continue
                base_raw = {
                    "root_cause": "unknown",
                    "proposed_action": "escalate",
                    "confidence": "low",
                    "summary": f"baseline_error: {type(exc).__name__}: {str(exc)[:200]}",
                    "bad_json": True,
                    "log_lines": int(baseline_logs.get("line_count", 0)),
                    "log_truncated": bool(baseline_logs.get("truncated", False)),
                    "tool_calls": 0,
                    "llm_calls": 1,
                    "prompt_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "estimated_cost_usd": 0.0,
                    "duration_s": 0.0,
                }

            agent_raw.update(
                score_prediction(
                    gt,
                    predicted_root_cause=agent_raw["root_cause"],
                    predicted_action=agent_raw["proposed_action"],
                )
            )
            base_raw.update(
                score_prediction(
                    gt,
                    predicted_root_cause=base_raw["root_cause"],
                    predicted_action=base_raw["proposed_action"],
                )
            )
            record = {
                "scenario_id": sid,
                "split": split,
                "model": model_name,
                "status": "valid",
                "rerun_count": rerun_count,
                "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "agent": agent_raw,
                "baseline": base_raw,
            }
            append_record(results_path, record)
            existing[sid] = record
            print(
                f"[VALID] {sid} | true={gt['root_cause']} | "
                f"agent={agent_raw['predicted_root_cause']} ({agent_raw['root_cause_match']}) | "
                f"base={base_raw['predicted_root_cause']} ({base_raw['root_cause_match']}, {base_raw['log_lines']} lines)",
                flush=True,
            )
        finally:
            try:
                if hold.stdin:
                    hold.stdin.write("\n")
                    hold.stdin.flush()
            except Exception:
                pass
            try:
                hold.wait(timeout=120)
            except subprocess.TimeoutExpired:
                hold.terminate()
                hold.wait(timeout=30)

    ordered_records = [existing[sid] for sid in ALL_ORDERED_SCENARIOS if sid in existing]
    write_summary(out_dir, ordered_records, model_name, dry_run)
    return out_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="Frozen agent evaluation harness")
    parser.add_argument("--dry-run", action="store_true", help="Run with fake LLM (zero API quota)")
    parser.add_argument("--resume", type=str, default=None, help="Existing run ID under eval/results/ to resume")
    parser.add_argument("--project", type=str, default=os.getenv("LAB_COMPOSE_PROJECT", "payment_lab"))
    parser.add_argument("--input-usd-per-1m", type=float, default=DEFAULT_INPUT_USD_PER_1M)
    parser.add_argument("--output-usd-per-1m", type=float, default=DEFAULT_OUTPUT_USD_PER_1M)
    args = parser.parse_args()

    run_id = args.resume or datetime.now(timezone.utc).strftime("eval-%Y%m%dT%H%M%SZ")
    out_dir = run_evaluation(
        run_id=run_id,
        dry_run=args.dry_run,
        project=args.project,
        input_usd_per_1m=args.input_usd_per_1m,
        output_usd_per_1m=args.output_usd_per_1m,
    )
    print((out_dir / "summary.md").read_text(encoding="utf-8"))
    print(f"Saved results under: {out_dir}")


if __name__ == "__main__":
    main()
