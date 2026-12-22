from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import FastMCP

from mcp_server import tools

mcp = FastMCP("payment-copilot-readonly")


@mcp.tool()
def query_logs(
    service: str,
    since_minutes: int = 10,
    level: str | None = None,
    event: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read truncated, redacted logs from app, postgres, or valkey (never netproxy)."""
    return tools.query_logs(
        service=service,
        since_minutes=since_minutes,
        level=level,
        event=event,
        limit=limit,
    )


@mcp.tool()
def query_metrics(promql: str, minutes: int = 0) -> dict[str, Any]:
    """Execute a read-only PromQL query (instant if minutes=0, range if minutes>0)."""
    return tools.query_metrics(promql=promql, minutes=minutes)


@mcp.tool()
def get_container_status() -> dict[str, Any]:
    """Return allowlisted container status, health, exit codes, restarts, events, CPU and memory."""
    return tools.get_container_status()


@mcp.tool()
def get_ledger_state() -> dict[str, Any]:
    """Return /ledger/verify output plus fixed read-only aggregate payment/refund summaries."""
    return tools.get_ledger_state()


if __name__ == "__main__":
    mcp.run()
