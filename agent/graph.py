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
MAX_INVESTIGATE_STEPS = 8
DEFAULT_ALERT = "Check the payment service."

# Each counter uses label_replace with a distinct `counter` label so PromQL `or`
# keeps every series independently and one counter can never mask another.
ERROR_COUNTERS_PROMQL = (
    'label_replace(sum(rate(db_errors_total[2m])) or vector(0), "counter", "db_errors", "", "") '
    'or label_replace(sum(rate(redis_errors_total[2m])) or vector(0), "counter", "redis_errors", "", "") '
    'or label_replace(sum(rate(redis_fallback_total[2m])) or vector(0), "counter", "redis_fallback", "", "") '
    'or label_replace(sum(rate(rate_limited_total[2m])) or vector(0), "counter", "rate_limited", "", "") '
    'or label_replace(sum(rate(idempotency_replays_total[2m])) or vector(0), "counter", "idempotency_replays", "", "")'
)

PAYMENTS_AND_HTTP_PROMQL = (
    'label_replace(sum by (status) (rate(payments_total[2m])), "kind", "payments", "", "") '
    'or label_replace(sum by (status) (rate(http_requests_total[2m])), "kind", "http", "", "")'
)

SYSTEM_PROMPT = f"""You are an SRE incident investigator analyzing a payment service through read-only telemetry tools.

Domain facts:
- Payment declines return HTTP 201 with status="failed", so evaluate payment health using `payments_total` metrics as well as HTTP status codes.
- Valkey/Redis issues can leave HTTP responses mostly healthy because the app falls back to PostgreSQL; always inspect fallback counters, Redis error counters, and WARNING/ERROR logs.
- Ledger integrity is checked via `get_ledger_state`, which also returns a read-only database activity summary (no SQL query text).
- A metric showing a dependency down only indicates that it is unreachable, not why. Your conclusion must be backed by logs or container state that show the underlying cause.
- "healthy" is only allowed if every anomaly in the evidence (restarts, die or OOM events, error rates) is explained.
- Before concluding, list at least two competing hypotheses and make at least one follow-up tool call that separates them.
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

VALID_TOOL_NAMES = frozenset({"query_logs", "query_metrics", "get_container_status", "get_ledger_state"})


class AgentState(TypedDict, total=False):
    incident_id: str
    alert: str
    project: str
    tool_calls: int
    llm_calls: int
    investigate_steps: int
    prompt_tokens: int
    output_tokens: int
    total_tokens: int
    evidence_log: list[dict[str, Any]]
    llm_chosen_calls: list[dict[str, Any]]
    competing_hypotheses: list[str]
    hypothesis: dict[str, Any]
    gate_feedback: str
    investigate_done: bool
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

        r1, tool_calls = _call_tool(state, "get_container_status", {})
        evidence.append({"step": "detect", "tool": "get_container_status", "result": r1})

        s2 = {**state, "tool_calls": tool_calls}
        r2, tool_calls = _call_tool(
            s2,
            "query_metrics",
            {"promql": "app_dependency_up or ledger_balanced", "minutes": 0},
        )
        evidence.append({"step": "detect", "tool": "query_metrics(deps_ledger)", "result": r2})

        return {"evidence_log": evidence, "tool_calls": tool_calls}

    def gather_evidence(state: AgentState) -> dict[str, Any]:
        evidence = list(state.get("evidence_log", []))
        tool_calls = int(state.get("tool_calls", 0))

        s = {**state, "tool_calls": tool_calls}
        r1, tool_calls = _call_tool(s, "query_metrics", {"promql": PAYMENTS_AND_HTTP_PROMQL, "minutes": 0})
        evidence.append({"step": "gather", "tool": "query_metrics(payments_http)", "result": r1})

        s = {**state, "tool_calls": tool_calls}
        r2, tool_calls = _call_tool(s, "query_metrics", {"promql": ERROR_COUNTERS_PROMQL, "minutes": 0})
        evidence.append({"step": "gather", "tool": "query_metrics(error_counters)", "result": r2})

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

    def investigate(state: AgentState) -> dict[str, Any]:
        tool_calls = int(state.get("tool_calls", 0))
        remaining = max(0, MAX_TOOL_CALLS - tool_calls)
        steps_used = int(state.get("investigate_steps", 0)) + 1
        evidence = list(state.get("evidence_log", []))
        chosen = list(state.get("llm_chosen_calls", []))
        prev_competing = list(state.get("competing_hypotheses", []))
        feedback = str(state.get("gate_feedback") or "")

        if remaining == 0:
            return {"investigate_done": True, "investigate_steps": steps_used}

        evidence_json = json.dumps(evidence, default=str)[:16000]
        feedback_block = f"\nRequirement not yet satisfied: {feedback}\n" if feedback else ""
        prompt = (
            f"Alert: {state['alert']}\n"
            f"Remaining tool call budget: {remaining} (hard cap {MAX_TOOL_CALLS} total including initial triage).\n"
            f"Follow-up calls made so far: {len(chosen)}.\n"
            f"{feedback_block}\n"
            f"Collected evidence so far:\n{evidence_json}\n\n"
            f"{AVAILABLE_TOOLS_DESC}\n\n"
            "You must list at least two competing hypotheses and make at least one follow-up read-only tool call "
            "that separates them before setting done=true.\n"
            "Return JSON:\n"
            '{"competing_hypotheses": ["<hypothesis 1>", "<hypothesis 2>"], '
            '"hypothesis_root_cause": "<taxonomy value>", "reasoning": "...", '
            '"done": true|false, "next_tool": "<tool name or null>", "next_args": {...}}'
        )
        parsed, llm_calls, p_tok, o_tok, t_tok = _call_llm(state, prompt)

        raw_competing = parsed.get("competing_hypotheses")
        if isinstance(raw_competing, list):
            cleaned_competing = [str(item).strip() for item in raw_competing if str(item).strip()]
            competing = cleaned_competing if len(cleaned_competing) >= len(prev_competing) else prev_competing
        else:
            competing = prev_competing

        updates: dict[str, Any] = {
            "hypothesis": parsed,
            "competing_hypotheses": competing,
            "investigate_steps": steps_used,
            "llm_calls": llm_calls,
            "prompt_tokens": p_tok,
            "output_tokens": o_tok,
            "total_tokens": t_tok,
            "gate_feedback": "",
        }

        done_flag = bool(parsed.get("done", False))
        next_tool = str(parsed.get("next_tool") or "").strip()
        next_args = parsed.get("next_args") if isinstance(parsed.get("next_args"), dict) else {}

        # Execute follow-up call if valid and requested.
        if next_tool and next_tool in VALID_TOOL_NAMES and (not done_flag or len(chosen) < 1):
            s = {**state, "tool_calls": tool_calls}
            result, new_tool_calls = _call_tool(s, next_tool, next_args)
            chosen.append({"tool": next_tool, "args": next_args})
            evidence.append({"step": "investigate", "tool": next_tool, "args": next_args, "result": result})
            tool_calls = new_tool_calls
            updates["evidence_log"] = evidence
            updates["llm_chosen_calls"] = chosen
            updates["tool_calls"] = tool_calls

        # Graph-level enforcement: before concluding, require >= 2 competing hypotheses
        # AND >= 1 follow-up tool call chosen by the LLM (unless cap/step limit reached).
        has_enough_hypotheses = len(competing) >= 2
        has_followup_call = len(chosen) >= 1
        budget_exhausted = tool_calls >= MAX_TOOL_CALLS
        steps_exhausted = steps_used >= MAX_INVESTIGATE_STEPS

        if budget_exhausted or steps_exhausted:
            updates["investigate_done"] = True
            return updates

        if not has_enough_hypotheses:
            updates["investigate_done"] = False
            updates["gate_feedback"] = (
                "Provide at least two distinct entries in competing_hypotheses before concluding."
            )
            return updates

        if not has_followup_call:
            updates["investigate_done"] = False
            updates["gate_feedback"] = (
                "Make at least one follow-up tool call (set next_tool and next_args) "
                "that separates your competing hypotheses before setting done=true."
            )
            return updates

        updates["investigate_done"] = done_flag or not (next_tool in VALID_TOOL_NAMES)
        return updates

    def route_after_investigate(state: AgentState) -> str:
        if state.get("investigate_done", True) or int(state.get("tool_calls", 0)) >= MAX_TOOL_CALLS:
            return "conclude"
        return "investigate"

    def conclude(state: AgentState) -> dict[str, Any]:
        evidence_json = json.dumps(state.get("evidence_log", []), default=str)[:18000]
        hyp_json = json.dumps(state.get("hypothesis", {}), default=str)
        competing_json = json.dumps(state.get("competing_hypotheses", []), default=str)
        prompt = (
            f"Alert: {state['alert']}\n\n"
            f"Competing hypotheses considered:\n{competing_json}\n\n"
            f"Latest hypothesis:\n{hyp_json}\n\n"
            f"All collected evidence:\n{evidence_json}\n\n"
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
            "competing_hypotheses": list(state.get("competing_hypotheses", [])),
            "llm_chosen_calls": list(state.get("llm_chosen_calls", [])),
        }
        audit.record(
            state["incident_id"],
            "proposal",
            {
                "root_cause": root_cause,
                "proposed_action": proposed_action,
                "confidence": report["confidence"],
                "competing_hypotheses": report["competing_hypotheses"],
                "llm_chosen_calls": report["llm_chosen_calls"],
            },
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
    wf.add_node("investigate", investigate)
    wf.add_node("conclude", conclude)
    wf.add_node("approval_interrupt", approval_interrupt)
    wf.add_node("execute_or_escalate", execute_or_escalate)

    wf.add_edge(START, "detect")
    wf.add_edge("detect", "gather_evidence")
    wf.add_edge("gather_evidence", "investigate")
    wf.add_conditional_edges(
        "investigate",
        route_after_investigate,
        {"investigate": "investigate", "conclude": "conclude"},
    )
    wf.add_edge("conclude", "approval_interrupt")
    wf.add_edge("approval_interrupt", "execute_or_escalate")
    wf.add_edge("execute_or_escalate", END)

    return wf.compile(checkpointer=checkpointer or InMemorySaver())
