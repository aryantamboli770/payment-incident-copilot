from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp_server.tools import redact_obj

INCIDENTS_DIR = Path("incidents")


def write_incident_report(incident_id: str, data: dict[str, Any], out_dir: Path = INCIDENTS_DIR) -> tuple[Path, Path]:
    """Write JSON and Markdown incident reports to incidents/."""
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_data = redact_obj(data)

    json_path = out_dir / f"{incident_id}.json"
    md_path = out_dir / f"{incident_id}.md"

    json_path.write_text(json.dumps(safe_data, indent=2, default=str), encoding="utf-8")

    timeline_lines = "\n".join(f"- {item}" for item in safe_data.get("timeline", [])) or "- None"
    evidence_lines = "\n".join(f"- {item}" for item in safe_data.get("evidence", [])) or "- None"
    usage = safe_data.get("usage", {})
    action_result = safe_data.get("action_result", {})

    md = f"""# Incident Report: {incident_id}

- **Root Cause**: `{safe_data.get("root_cause", "unknown")}`
- **Confidence**: `{safe_data.get("confidence", "low")}`
- **Proposed Action**: `{safe_data.get("proposed_action", "escalate")}`
- **Approval**: `{safe_data.get("approval", "n/a")}`
- **Action Result**: `{action_result.get("status", "n/a")}` — {action_result.get("detail", "")}
- **Tool Calls**: {usage.get("tool_calls", 0)}
- **LLM Calls**: {usage.get("llm_calls", 0)}
- **Tokens**: prompt={usage.get("prompt_tokens", 0)}, output={usage.get("output_tokens", 0)}, total={usage.get("total_tokens", 0)}

## Summary
{safe_data.get("summary", "")}

## Impact
{safe_data.get("impact", "")}

## Timeline
{timeline_lines}

## Evidence
{evidence_lines}

## Recommended Fix
{safe_data.get("fix", "")}
"""
    md_path.write_text(md, encoding="utf-8")
    return json_path, md_path
