from __future__ import annotations

import json
import re
from typing import Any, Callable, TypedDict

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from agent.audit import AuditLogger
from agent.executor import execute_action, is_allowlisted_action
from agent.llm import LLMClient
from agent.report import write_incident_report
from agent.taxonomy import ROOT_CAUSE_TAXONOMY, normalize_root_cause

MAX_TOOL_CALLS = 10
DEFAULT_ALERT = "Check the payment service."

SYSTEM_PROMPT = f"""You are an SRE incident investigator analyzing a payment service through read-only telemetry tools.

Domain facts:
- Payment declines return HTTP 201 with status="failed", so evaluate payment health using `payments_total` metrics as well as HTTP status codes.
- Valkey/Redis issues can leave HTTP responses mostly healthy because the app falls back to PostgreSQL; always inspect fallback counters, Redis error counters, and WARNING/ERROR logs.
- Ledger integrity is checked via `get_ledger_state`, which also returns a read-only database activity summary (no SQL query text).
- Respond with "unknown" if evidence is weak or inconclusive.
- Only return valid JSON matching the requested schema. No markdown fences.

Allowed `root_cause` taxonomy values:
{", ".join(ROOT_CAUSE_TAXONOMY)}

Allowed automated remediation actions (anything else escalates to an operator):
start_postgres, start_valkey, restart_app, escalate
"""

AVAILABLE_TOOLS_DESC = """Available read-only tools:
1. query_logs(service: "app"|"postgres"|"valkey", since_minutes: int=10, level: str|null=null, event: str|null=null, limit: int=40)
2. query_metrics(promql: str, minutes: int=0)
3. get_container_status()
4. get_ledger_state()"""


class AgentState(TypedDict, total=False):
    incident_id: str
    alert: str
    project: str
    tool_calls: int
    llm_calls: int
    prompt_tokens: int
    output_tokens: int
    total_tokens: int
    evidence_log: list[dict[str, Any]]
    hypothesis: dict[str, Any]
    report: dict[str, Any]
    proposed_action: str
    approval: str
    approved: bool
    action_result: dict[str, Any]
    report_paths: dict[str, str]


def _extract_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                pass
    return {}


def build_agent_graph(
    *,
    llm: LLMClient,
    tool_runner: Callable[[str, dict[str, Any]], dict[str, Any]],
    audit: AuditLogger,
    checkpointer: Any | None = None,
    action_executor: Callable[..., dict[str, Any]] = execute_action,
):
    """Build the LangGraph incident diagnosis & gated-remediation workflow."""

    def _call_tool(state: AgentState, tool_name: str, args: dict[str, Any]) -> tuple[dict[str, Any], int]:
        count = int(state.get("tool_calls", 0))
        if count >= MAX_TOOL_CALLS:
            result = {"error": "tool_call_cap_reached", "cap": MAX_TOOL_CALLS}
            audit.record(
                state["incident_id"],
                "tool_call_blocked",
                {"tool": tool_name, "args": args, "result": result},
            )
            return result, count

        try:
            result = tool_runner(tool_name, args)
        except Exception as exc:
            result = {"error": f"{type(exc).__name__}: {exc}"[:300]}

        new_count = count + 1
        audit.record(
            state["incident_id"],
            "tool_call",
            {"index": new_count, "tool": tool_name, "args": args, "result": result},
        )
        return result, new_count

    def _call_llm(state: AgentState, user_prompt: str) -> tuple[dict[str, Any], int, int, int, int]:
        resp = llm.generate(SYSTEM_PROMPT, user_prompt)
        parsed = _extract_json(resp.text)
        return (
            parsed,
            int(state.get("llm_calls", 0)) + 1,
            int(state.get("prompt_tokens", 0)) + resp.prompt_tokens,
            int(state.get("output_tokens", 0)) + resp.output_tokens,
            int(state.get("total_tokens", 0)) + resp.total_tokens,
        )

    def detect(state: AgentState) -> dict[str, Any]:
        evidence = list(state.get("evidence_log", []))
        tool_calls = int(state.get("tool_calls", 0))

        # Initial triage: container status + core dependency/ledger metrics.
        r1, tool_calls = _call_tool(state, "get_container_status", {})
        evidence.append({"step": "detect", "tool": "get_container_status", "result": r1})

        s2 = {**state, "tool_calls": tool_calls}
        r2, tool_calls = _call_tool(
            s2,
            "query_metrics",
            {"promql": "app_dependency_up or ledger_balanced", "minutes": 0},
        )
        evidence.append({"step": "detect", "tool": "query_metrics", "result": r2})

        return {"evidence_log": evidence, "tool_calls": tool_calls}

    def gather_evidence(state: AgentState) -> dict[str, Any]:
        evidence = list(state.get("evidence_log", []))
        tool_calls = int(state.get("tool_calls", 0))

        # Gather payment outcome rates, error/fallback rates, and recent non-noisy app logs.
        s = {**state, "tool_calls": tool_calls}
        r1, tool_calls = _call_tool(
            s,
            "query_metrics",
            {
                "promql": (
                    "sum by (status) (rate(payments_total[2m])) "
                    "or sum by (status) (rate(http_requests_total[2m]))"
                ),
                "minutes": 0,
            },
        )
        evidence.append({"step": "gather", "tool": "query_metrics", "result": r1})

        s = {**state, "tool_calls": tool_calls}
        r2, tool_calls = _call_tool(
            s,
            "query_metrics",
            {
                "promql": (
                    "sum(rate(db_errors_total[2m])) "
                    "or sum(rate(redis_errors_total[2m])) "
                    "or sum(rate(redis_fallback_total[2m])) "
                    "or sum(rate(rate_limited_total[2m])) "
                    "or sum(rate(idempotency_replays_total[2m]))"
                ),
                "minutes": 0,
            },
        )
        evidence.append({"step": "gather", "tool": "query_metrics", "result": r2})

        s = {**state, "tool_calls": tool_calls}
        r3, tool_calls = _call_tool(
            s,
            "query_logs",
            {"service": "app", "since_minutes": 10, "level": None, "event": None, "limit": 40},
        )
        evidence.append({"step": "gather", "tool": "query_logs(app)", "result": r3})

        s = {**state, "tool_calls": tool_calls}
        r4, tool_calls = _call_tool(s, "get_ledger_state", {})
        evidence.append({"step": "gather", "tool": "get_ledger_state", "result": r4})

        return {"evidence_log": evidence, "tool_calls": tool_calls}

    def form_hypothesis(state: AgentState) -> dict[str, Any]:
        evidence_json = json.dumps(state.get("evidence_log", []), default=str)[:14000]
        prompt = (
            f"Alert: {state['alert']}\n\n"
            f"Collected evidence:\n{evidence_json}\n\n"
            f"{AVAILABLE_TOOLS_DESC}\n\n"
            "Form your primary hypothesis and pick ONE follow-up tool call to verify or disconfirm it. "
            "Return JSON:\n"
            '{"hypothesis_root_cause": "<taxonomy value>", "reasoning": "...", '
            '"verify_tool": "<tool name>", "verify_args": {...}}'
        )
        parsed, llm_calls, p_tok, o_tok, t_tok = _call_llm(state, prompt)
        return {
            "hypothesis": parsed,
            "llm_calls": llm_calls,
            "prompt_tokens": p_tok,
            "output_tokens": o_tok,
            "total_tokens": t_tok,
        }

    def verify_hypothesis(state: AgentState) -> dict[str, Any]:
        evidence = list(state.get("evidence_log", []))
        tool_calls = int(state.get("tool_calls", 0))
        hyp = state.get("hypothesis") or {}
        v_tool = str(hyp.get("verify_tool") or "").strip()
        v_args = hyp.get("verify_args") if isinstance(hyp.get("verify_args"), dict) else {}

        if v_tool in ("query_logs", "query_metrics", "get_container_status", "get_ledger_state"):
            s = {**state, "tool_calls": tool_calls}
            r, tool_calls = _call_tool(s, v_tool, v_args)
            evidence.append({"step": "verify", "tool": v_tool, "args": v_args, "result": r})

        return {"evidence_log": evidence, "tool_calls": tool_calls}

    def conclude(state: AgentState) -> dict[str, Any]:
        evidence_json = json.dumps(state.get("evidence_log", []), default=str)[:16000]
        hyp_json = json.dumps(state.get("hypothesis", {}), default=str)
        prompt = (
            f"Alert: {state['alert']}\n\n"
            f"Initial hypothesis:\n{hyp_json}\n\n"
            f"All collected evidence (including verification step):\n{evidence_json}\n\n"
            "Produce the final incident report JSON:\n"
            "{\n"
            '  "summary": "concise summary",\n'
            '  "timeline": ["step 1", "step 2"],\n'
            '  "root_cause": "<exactly one value from taxonomy>",\n'
            '  "evidence": ["specific observed facts"],\n'
            '  "impact": "customer/service impact",\n'
            '  "fix": "recommended fix",\n'
            '  "confidence": "low"|"medium"|"high",\n'
            '  "proposed_action": "start_postgres"|"start_valkey"|"restart_app"|"escalate"\n'
            "}"
        )
        parsed, llm_calls, p_tok, o_tok, t_tok = _call_llm(state, prompt)

        root_cause = normalize_root_cause(parsed.get("root_cause"))
        raw_action = str(parsed.get("proposed_action") or "escalate").strip().lower()
        proposed_action = raw_action if is_allowlisted_action(raw_action) else "escalate"

        report = {
            "summary": str(parsed.get("summary") or "Insufficient evidence to summarize."),
            "timeline": parsed.get("timeline") if isinstance(parsed.get("timeline"), list) else [],
            "root_cause": root_cause,
            "evidence": parsed.get("evidence") if isinstance(parsed.get("evidence"), list) else [],
            "impact": str(parsed.get("impact") or "Unknown"),
            "fix": str(parsed.get("fix") or "Escalate to an operator."),
            "confidence": str(parsed.get("confidence") or "low"),
            "proposed_action": proposed_action,
        }
        audit.record(
            state["incident_id"],
            "proposal",
            {"root_cause": root_cause, "proposed_action": proposed_action, "confidence": report["confidence"]},
        )
        return {
            "report": report,
            "proposed_action": proposed_action,
            "llm_calls": llm_calls,
            "prompt_tokens": p_tok,
            "output_tokens": o_tok,
            "total_tokens": t_tok,
        }

    def approval_interrupt(state: AgentState) -> dict[str, Any]:
        proposed = state.get("proposed_action", "escalate")
        if not is_allowlisted_action(proposed):
            audit.record(state["incident_id"], "approval", {"decision": "n/a", "proposed_action": proposed})
            return {"approval": "n/a", "approved": False}

        decision = interrupt(
            {
                "incident_id": state["incident_id"],
                "root_cause": (state.get("report") or {}).get("root_cause", "unknown"),
                "proposed_action": proposed,
                "prompt": f"Approve action '{proposed}' on {state.get('project', 'payment_lab')}? Type 'yes' to execute:",
            }
        )
        approved = str(decision).strip().lower() == "yes"
        label = "approved" if approved else "rejected"
        audit.record(
            state["incident_id"],
            "approval",
            {"decision": label, "raw_input": str(decision).strip()[:40], "proposed_action": proposed},
        )
        return {"approval": label, "approved": approved}

    def execute_or_escalate(state: AgentState) -> dict[str, Any]:
        proposed = state.get("proposed_action", "escalate")
        approved = bool(state.get("approved", False))
        project = state.get("project", "payment_lab")

        result = action_executor(proposed, approved=approved, project=project)
        audit.record(state["incident_id"], "action_result", result)

        report = dict(state.get("report") or {})
        report["approval"] = state.get("approval", "n/a")
        report["action_result"] = result
        report["usage"] = {
            "tool_calls": int(state.get("tool_calls", 0)),
            "llm_calls": int(state.get("llm_calls", 0)),
            "prompt_tokens": int(state.get("prompt_tokens", 0)),
            "output_tokens": int(state.get("output_tokens", 0)),
            "total_tokens": int(state.get("total_tokens", 0)),
        }
        json_path, md_path = write_incident_report(state["incident_id"], report)
        return {
            "action_result": result,
            "report": report,
            "report_paths": {"json": str(json_path), "md": str(md_path)},
        }

    wf = StateGraph(AgentState)
    wf.add_node("detect", detect)
    wf.add_node("gather_evidence", gather_evidence)
    wf.add_node("form_hypothesis", form_hypothesis)
    wf.add_node("verify_hypothesis", verify_hypothesis)
    wf.add_node("conclude", conclude)
    wf.add_node("approval_interrupt", approval_interrupt)
    wf.add_node("execute_or_escalate", execute_or_escalate)

    wf.add_edge(START, "detect")
    wf.add_edge("detect", "gather_evidence")
    wf.add_edge("gather_evidence", "form_hypothesis")
    wf.add_edge("form_hypothesis", "verify_hypothesis")
    wf.add_edge("verify_hypothesis", "conclude")
    wf.add_edge("conclude", "approval_interrupt")
    wf.add_edge("approval_interrupt", "execute_or_escalate")
    wf.add_edge("execute_or_escalate", END)

    return wf.compile(checkpointer=checkpointer or InMemorySaver())
