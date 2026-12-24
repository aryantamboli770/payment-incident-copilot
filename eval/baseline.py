from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

from agent.llm import LLMClient
from agent.taxonomy import ROOT_CAUSE_TAXONOMY, normalize_root_cause
from eval.scoring import estimate_cost_usd, normalize_action
from mcp_server.tools import ALLOWED_APP_LOG_FIELDS, redact_obj, redact_text

BASELINE_LOG_LINE_LIMIT = 200
BASELINE_MAX_CHARS = 32000

BASELINE_SYSTEM_PROMPT = f"""You are an SRE incident investigator. You are given a generic alert and recent redacted application logs only (no tools, no metrics, no container status).

Domain facts:
- Payment declines return HTTP 201 with status="failed".
- Valkey/Redis issues can leave HTTP responses mostly healthy because the app falls back to PostgreSQL; look closely at WARNING/ERROR logs.
- Respond with "unknown" if evidence is weak or inconclusive.
- Return valid JSON only (no markdown fences).

Allowed `root_cause` taxonomy values:
{", ".join(ROOT_CAUSE_TAXONOMY)}

Allowed actions (anything else escalates to an operator):
start_postgres, start_valkey, restart_app, escalate
"""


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


def collect_baseline_app_logs(
    *,
    project: str = "payment_lab",
    since_minutes: int = 10,
    limit: int = BASELINE_LOG_LINE_LIMIT,
    max_chars: int = BASELINE_MAX_CHARS,
) -> dict[str, Any]:
    """Capture redacted app logs with a generous line limit BEFORE the agent runs."""
    try:
        ps = subprocess.run(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                "label=com.docker.compose.service=app",
                "--format",
                "{{.ID}}",
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
        cids = [ln.strip() for ln in ps.stdout.splitlines() if ln.strip()]
        if not cids:
            return {"error": "app container not found", "entries": [], "line_count": 0, "truncated": False}

        logs_res = subprocess.run(
            ["docker", "logs", "--since", f"{since_minutes}m", "--tail", str(limit * 3), cids[0]],
            capture_output=True,
            text=True,
            timeout=10.0,
            check=False,
        )
    except Exception as exc:
        return {
            "error": redact_text(f"{type(exc).__name__}: {exc}"),
            "entries": [],
            "line_count": 0,
            "truncated": False,
        }

    combined = "\n".join(part for part in (logs_res.stdout, logs_res.stderr) if part)
    entries: list[dict[str, Any]] = []
    for ln in combined.splitlines():
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        # Match MCP query_logs noise filtering (drop 2xx /metrics and /health only).
        if obj.get("event") == "http_request" and obj.get("route") in ("/metrics", "/health"):
            try:
                st = int(obj.get("status", 0))
            except (TypeError, ValueError):
                st = 0
            if 200 <= st < 300:
                continue
        entries.append({k: redact_obj(v) for k, v in obj.items() if k in ALLOWED_APP_LOG_FIELDS})

    matched_total = len(entries)
    entries = entries[-limit:]
    truncated = matched_total > len(entries)

    serialized = json.dumps(entries, separators=(",", ":"))
    while len(serialized) > max_chars and len(entries) > 1:
        entries.pop(0)
        truncated = True
        serialized = json.dumps(entries, separators=(",", ":"))

    return {
        "entries": entries,
        "line_count": len(entries),
        "matched_total": matched_total,
        "truncated": truncated,
    }


def run_baseline(
    *,
    llm: LLMClient,
    alert: str,
    app_logs: dict[str, Any],
    input_usd_per_1m: float = 0.10,
    output_usd_per_1m: float = 0.40,
) -> dict[str, Any]:
    """Run the single-shot logs-only baseline with no tools."""
    logs_json = json.dumps(app_logs.get("entries", []), separators=(",", ":"), default=str)
    prompt = (
        f"Alert: {alert}\n\n"
        f"Recent application logs ({app_logs.get('line_count', 0)} lines, truncated={app_logs.get('truncated', False)}):\n"
        f"{logs_json}\n\n"
        "Return JSON:\n"
        '{"root_cause": "<taxonomy value>", "proposed_action": "start_postgres"|"start_valkey"|"restart_app"|"escalate", '
        '"confidence": "low"|"medium"|"high", "summary": "concise summary"}'
    )
    start = time.perf_counter()
    resp = llm.generate(BASELINE_SYSTEM_PROMPT, prompt)
    duration_s = round(time.perf_counter() - start, 2)

    parsed = _extract_json(resp.text)
    bad_json = not bool(parsed)
    rc = normalize_root_cause(parsed.get("root_cause")) if not bad_json else "unknown"
    action = normalize_action(parsed.get("proposed_action")) if not bad_json else "escalate"

    return {
        "root_cause": rc,
        "proposed_action": action,
        "confidence": str(parsed.get("confidence") or "low"),
        "summary": str(parsed.get("summary") or ("invalid JSON response" if bad_json else "")),
        "bad_json": bad_json,
        "log_lines": int(app_logs.get("line_count", 0)),
        "log_truncated": bool(app_logs.get("truncated", False)),
        "tool_calls": 0,
        "llm_calls": 1,
        "prompt_tokens": int(resp.prompt_tokens),
        "output_tokens": int(resp.output_tokens),
        "total_tokens": int(resp.total_tokens),
        "estimated_cost_usd": estimate_cost_usd(
            resp.prompt_tokens,
            resp.output_tokens,
            input_usd_per_1m=input_usd_per_1m,
            output_usd_per_1m=output_usd_per_1m,
        ),
        "duration_s": duration_s,
    }
