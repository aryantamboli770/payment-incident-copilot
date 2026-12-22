from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from mcp_server.tools import redact_obj

DEFAULT_AUDIT_PATH = Path("incidents/audit.jsonl")


class AuditLogger:
    """Append-only JSONL audit log for tool calls, proposals, approvals, and actions."""

    def __init__(self, path: Path = DEFAULT_AUDIT_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, incident_id: str, entry_type: str, payload: dict[str, Any]) -> None:
        line = {
            "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "incident_id": incident_id,
            "type": entry_type,
            "data": redact_obj(payload),
        }
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line, default=str, separators=(",", ":")) + "\n")
