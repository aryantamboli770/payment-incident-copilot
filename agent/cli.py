from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any
from uuid import uuid4

from langgraph.types import Command
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from agent.audit import AuditLogger
from agent.graph import DEFAULT_ALERT, build_agent_graph
from agent.llm import GeminiClient

ROOT_DIR = Path(__file__).resolve().parent.parent
TOOL_TIMEOUT_S = 15.0


async def _run_with_mcp(
    *,
    project: str,
    alert: str,
    decision_override: str | None = None,
) -> dict[str, Any]:
    incident_id = f"inc-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}-{uuid4().hex[:6]}"
    audit = AuditLogger()
    llm = GeminiClient(env_file=str(ROOT_DIR / ".env.agent"))

    # Pass only project/URL config to the MCP subprocess — never GEMINI_API_KEY.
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

                # Graph nodes are synchronous; schedule onto the running loop cleanly.
                fut = asyncio.run_coroutine_threadsafe(_invoke(), loop)
                return fut.result(timeout=TOOL_TIMEOUT_S + 2.0)

            graph = build_agent_graph(llm=llm, tool_runner=tool_runner, audit=audit)
            config = {"configurable": {"thread_id": incident_id}}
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
            }

            # Run synchronous LangGraph execution in a worker thread so tool calls can use the asyncio loop.
            state_out = await asyncio.to_thread(graph.invoke, initial_state, config)

            snap = await asyncio.to_thread(graph.get_state, config)
            if snap.next:
                payload = {}
                if snap.tasks and snap.tasks[0].interrupts:
                    payload = snap.tasks[0].interrupts[0].value
                prompt_msg = payload.get("prompt", "Approve proposed action? Type 'yes' to execute:")
                if decision_override is not None:
                    decision = decision_override
                    print(f"[APPROVAL] {prompt_msg} -> {decision}", flush=True)
                else:
                    try:
                        decision = input(f"\n[APPROVAL REQUIRED] {prompt_msg} ")
                    except EOFError:
                        decision = "no"
                state_out = await asyncio.to_thread(
                    graph.invoke,
                    Command(resume=decision),
                    config,
                )

            return {
                "incident_id": incident_id,
                "root_cause": (state_out.get("report") or {}).get("root_cause", "unknown"),
                "confidence": (state_out.get("report") or {}).get("confidence", "low"),
                "proposed_action": state_out.get("proposed_action", "escalate"),
                "approval": state_out.get("approval", "n/a"),
                "action_result": state_out.get("action_result", {}),
                "llm_chosen_calls": (state_out.get("report") or {}).get("llm_chosen_calls", []),
                "usage": (state_out.get("report") or {}).get("usage", {}),
                "report_paths": state_out.get("report_paths", {}),
                "summary": (state_out.get("report") or {}).get("summary", ""),
            }


def main() -> None:
    parser = argparse.ArgumentParser(description="Payment Incident Copilot agent CLI")
    parser.add_argument(
        "--project",
        default=os.getenv("LAB_COMPOSE_PROJECT", "payment_lab"),
        help="Target Docker Compose project (default: payment_lab)",
    )
    parser.add_argument(
        "--alert",
        default=DEFAULT_ALERT,
        help="Alert message (default generic alert)",
    )
    parser.add_argument(
        "--decision",
        default=None,
        choices=["yes", "no"],
        help="Optional non-interactive approval decision for testing",
    )
    args = parser.parse_args()

    result = asyncio.run(
        _run_with_mcp(
            project=args.project,
            alert=args.alert,
            decision_override=args.decision,
        )
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
