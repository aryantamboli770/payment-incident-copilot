from __future__ import annotations

import json
import os
import re
import subprocess
import time
from typing import Any

import httpx

ALLOWED_LOG_SERVICES = frozenset({"app", "postgres", "valkey"})

ALLOWED_APP_LOG_FIELDS = frozenset(
    {
        "ts",
        "level",
        "logger",
        "event",
        "message",
        "request_id",
        "payment_id",
        "merchant_id",
        "method",
        "route",
        "status",
        "duration_ms",
        "failure_reason",
        "amount_minor",
        "currency",
        "scope",
        "source",
        "operation",
        "entry_type",
        "refund_id",
        "payment_status",
        "count",
        "limit",
        "retry_after",
        "error",
        "error_class",
        "error_message",
    }
)

DEFAULT_PROJECT = os.getenv("LAB_COMPOSE_PROJECT", "payment_lab")
DEFAULT_PROM_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090")
DEFAULT_APP_URL = os.getenv("APP_URL", "http://localhost:8000")

HTTP_TIMEOUT_S = 10.0
SUBPROCESS_TIMEOUT_S = 10.0
MAX_LOG_CHARS = 8000
MAX_TEXT_LOG_CHARS = 6000

_DSN_RE = re.compile(
    r"(?i)\b(postgres(?:ql)?(?:\+\w+)?|rediss?|mysql|amqp|mongodb(?:\+srv)?)://[^\s\"',;)]+"
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-_\.=+/]+")
_GOOGLE_KEY_RE = re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")
_SK_KEY_RE = re.compile(r"\bsk_[0-9A-Za-z\-_]{10,}\b")
_KV_SECRET_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|api[_-]?key|secret|access[_-]?token|auth[_-]?token|gemini[_-]?api[_-]?key)\s*([:=])\s*(['\"]?)([^\s\"',;}\)]+)\3"
)
_PROXY_NAME_RE = re.compile(r"(?i)\bnetproxy\b")

READ_ONLY_LEDGER_SQL = """
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '3000ms';
SET LOCAL lock_timeout = '1500ms';
SELECT json_build_object(
    'payments_by_status', COALESCE((
        SELECT json_object_agg(status, cnt)
        FROM (SELECT status, COUNT(*) AS cnt FROM payments GROUP BY status) p
    ), '{}'::json),
    'failures_by_reason', COALESCE((
        SELECT json_object_agg(reason, cnt)
        FROM (
            SELECT COALESCE(failure_reason, 'unspecified') AS reason, COUNT(*) AS cnt
            FROM payments
            WHERE status = 'failed'
            GROUP BY COALESCE(failure_reason, 'unspecified')
        ) f
    ), '{}'::json),
    'refunds', (
        SELECT json_build_object(
            'count', COUNT(*),
            'total_amount_minor', COALESCE(SUM(amount_minor), 0)
        )
        FROM refunds
    ),
    'db_activity', (
        SELECT json_build_object(
            'connection_count', (
                SELECT COUNT(*) FROM pg_stat_activity WHERE datname = current_database()
            ),
            'sessions_by_state', COALESCE((
                SELECT json_object_agg(st, cnt)
                FROM (
                    SELECT COALESCE(state, 'unknown') AS st, COUNT(*) AS cnt
                    FROM pg_stat_activity
                    WHERE datname = current_database()
                    GROUP BY COALESCE(state, 'unknown')
                ) s
            ), '{}'::json),
            'sessions_by_wait_event_type', COALESCE((
                SELECT json_object_agg(wt, cnt)
                FROM (
                    SELECT wait_event_type AS wt, COUNT(*) AS cnt
                    FROM pg_stat_activity
                    WHERE datname = current_database() AND wait_event_type IS NOT NULL
                    GROUP BY wait_event_type
                ) w
            ), '{}'::json),
            'oldest_transaction_age_seconds', (
                SELECT COALESCE(ROUND(MAX(EXTRACT(EPOCH FROM (NOW() - xact_start)))::numeric, 2), 0)
                FROM pg_stat_activity
                WHERE datname = current_database() AND xact_start IS NOT NULL
            )
        )
    )
);
COMMIT;
""".strip()


def redact_text(text: str) -> str:
    """Redact credentials, DSNs, API keys, bearer tokens, and internal proxy names."""
    if not text:
        return text
    out = _DSN_RE.sub(lambda m: f"{m.group(1)}://[REDACTED]", text)
    out = _BEARER_RE.sub("Bearer [REDACTED]", out)
    out = _GOOGLE_KEY_RE.sub("[REDACTED_API_KEY]", out)
    out = _SK_KEY_RE.sub("[REDACTED_API_KEY]", out)
    out = _KV_SECRET_RE.sub(r"\1\2[REDACTED]", out)
    out = _PROXY_NAME_RE.sub("internal-host", out)
    return out


def redact_obj(value: Any) -> Any:
    """Recursively redact strings inside dicts and lists."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {k: redact_obj(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_obj(v) for v in value]
    return value


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars] + "\n...[truncated]", True


def _run_subprocess(
    args: list[str],
    *,
    timeout: float = SUBPROCESS_TIMEOUT_S,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _find_container_id(project: str, service: str) -> str | None:
    res = _run_subprocess(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--format",
            "{{.ID}}",
        ]
    )
    if res.returncode != 0:
        return None
    ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
    return ids[0] if ids else None


def query_logs(
    service: str,
    since_minutes: int = 10,
    level: str | None = None,
    event: str | None = None,
    limit: int = 50,
    *,
    project: str = DEFAULT_PROJECT,
) -> dict[str, Any]:
    """Return redacted, truncated logs for app, postgres, or valkey only."""
    svc = (service or "").strip().lower()
    if svc not in ALLOWED_LOG_SERVICES:
        return {
            "error": redact_text(
                f"service '{svc}' is not allowed; permitted services: {sorted(ALLOWED_LOG_SERVICES)}"
            ),
            "service": redact_text(svc),
        }

    since_m = max(1, min(60, int(since_minutes)))
    max_lines = max(1, min(200, int(limit)))

    try:
        cid = _find_container_id(project, svc)
        if not cid:
            return {"error": f"container not found for service '{svc}' in project '{project}'", "service": svc}

        res = _run_subprocess(
            ["docker", "logs", "--since", f"{since_m}m", "--tail", str(max(max_lines * 3, 200)), cid]
        )
    except subprocess.TimeoutExpired:
        return {"error": f"timeout reading logs for service '{svc}'", "service": svc}
    except Exception as exc:
        return {"error": redact_text(f"{type(exc).__name__}: {exc}"), "service": svc}

    combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
    raw_lines = [ln for ln in combined.splitlines() if ln.strip()]

    if svc in ("postgres", "valkey"):
        tail_lines = raw_lines[-max_lines:]
        redacted = redact_text("\n".join(tail_lines))
        truncated_text, was_truncated = _truncate_text(redacted, MAX_TEXT_LOG_CHARS)
        return {
            "service": svc,
            "format": "text",
            "line_count": len(tail_lines),
            "truncated": was_truncated or (len(raw_lines) > len(tail_lines)),
            "logs": truncated_text,
        }

    # svc == "app": parse JSON lines and keep allowlisted fields only.
    level_filter = level.strip().upper() if level and level.strip() else None
    event_filter = event.strip() if event and event.strip() else None
    entries: list[dict[str, Any]] = []
    for ln in raw_lines:
        ln = ln.strip()
        if not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        # Drop noisy successful (2xx) /metrics and /health access lines; keep failing ones.
        if obj.get("event") == "http_request" and obj.get("route") in ("/metrics", "/health"):
            try:
                st_code = int(obj.get("status", 0))
            except (TypeError, ValueError):
                st_code = 0
            if 200 <= st_code < 300:
                continue
        if level_filter and str(obj.get("level", "")).upper() != level_filter:
            continue
        if event_filter and obj.get("event") != event_filter:
            continue
        filtered = {k: redact_obj(v) for k, v in obj.items() if k in ALLOWED_APP_LOG_FIELDS}
        entries.append(filtered)

    matched_total = len(entries)
    entries = entries[-max_lines:]

    serialized = json.dumps(entries, separators=(",", ":"))
    was_truncated = matched_total > len(entries)
    while len(serialized) > MAX_LOG_CHARS and len(entries) > 1:
        entries.pop(0)
        was_truncated = True
        serialized = json.dumps(entries, separators=(",", ":"))

    return {
        "service": svc,
        "format": "json",
        "returned": len(entries),
        "matched_total": matched_total,
        "truncated": was_truncated,
        "entries": entries,
    }


def query_metrics(
    promql: str,
    minutes: int = 0,
    *,
    prom_url: str = DEFAULT_PROM_URL,
) -> dict[str, Any]:
    """Query Prometheus HTTP API (instant when minutes<=0, range when minutes>0)."""
    query = (promql or "").strip()
    if not query:
        return {"error": "promql query must not be empty"}

    try:
        with httpx.Client(timeout=HTTP_TIMEOUT_S) as client:
            if minutes and int(minutes) > 0:
                window_m = max(1, min(60, int(minutes)))
                end = int(time.time())
                start = end - (window_m * 60)
                step = max(5, (window_m * 60) // 24)
                resp = client.get(
                    f"{prom_url}/api/v1/query_range",
                    params={"query": query, "start": start, "end": end, "step": f"{step}s"},
                )
            else:
                resp = client.get(f"{prom_url}/api/v1/query", params={"query": query})

        payload = resp.json()
    except httpx.TimeoutException:
        return {"error": f"timeout querying prometheus at {redact_text(prom_url)}", "promql": query}
    except Exception as exc:
        return {"error": redact_text(f"{type(exc).__name__}: {exc}"), "promql": query}

    if resp.status_code != 200 or payload.get("status") != "success":
        return {
            "error": redact_text(str(payload.get("error", f"HTTP {resp.status_code}"))),
            "promql": query,
        }

    data = payload.get("data", {})
    raw_results = data.get("result", [])
    truncated = len(raw_results) > 20
    results = []
    for item in raw_results[:20]:
        entry: dict[str, Any] = {"metric": item.get("metric", {})}
        if "value" in item:
            entry["value"] = item["value"]
        elif "values" in item:
            vals = item["values"]
            if len(vals) > 30:
                entry["values"] = vals[-30:]
                truncated = True
            else:
                entry["values"] = vals
        results.append(entry)

    return redact_obj(
        {
            "promql": query,
            "result_type": data.get("resultType"),
            "truncated": truncated,
            "results": results,
        }
    )


def get_container_status(
    *,
    project: str = DEFAULT_PROJECT,
) -> dict[str, Any]:
    """Return strictly allowlisted container state, health, events, CPU, and memory usage."""
    try:
        ps_res = _run_subprocess(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--format",
                "{{json .}}",
            ]
        )
    except subprocess.TimeoutExpired:
        return {"error": "timeout listing containers"}
    except Exception as exc:
        return {"error": redact_text(f"{type(exc).__name__}: {exc}")}

    if ps_res.returncode != 0:
        return {"error": redact_text(ps_res.stderr.strip() or "docker ps failed")}

    # Collect resource stats with one call (allowlisted cpu/mem only).
    stats_by_name: dict[str, dict[str, str]] = {}
    try:
        st_res = _run_subprocess(["docker", "stats", "--no-stream", "--format", "{{json .}}"])
        if st_res.returncode == 0:
            for ln in st_res.stdout.splitlines():
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    st = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                name = st.get("Name")
                if name:
                    stats_by_name[name] = {
                        "cpu_percent": str(st.get("CPUPerc", "")),
                        "memory_usage": str(st.get("MemUsage", "")),
                    }
    except Exception:
        pass

    containers: list[dict[str, Any]] = []
    for ln in ps_res.stdout.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            ps_item = json.loads(ln)
        except json.JSONDecodeError:
            continue
        cid = ps_item.get("ID")
        if not cid:
            continue
        try:
            insp = _run_subprocess(["docker", "inspect", cid])
            if insp.returncode != 0:
                continue
            raw = json.loads(insp.stdout)[0]
        except Exception:
            continue

        labels = (raw.get("Config") or {}).get("Labels") or {}
        service = labels.get("com.docker.compose.service", "unknown")
        if service not in ("app", "postgres", "valkey", "prometheus"):
            continue
        state = raw.get("State") or {}
        health = (state.get("Health") or {}).get("Status")
        cname = raw.get("Name", "").lstrip("/")
        st = stats_by_name.get(cname, {})

        # Strictly allowlisted fields only (no labels, env, commands, mounts, or paths).
        containers.append(
            {
                "service": service,
                "state": state.get("Status"),
                "health": health or "none",
                "exit_code": state.get("ExitCode"),
                "oom_killed": bool(state.get("OOMKilled", False)),
                "restart_count": int(raw.get("RestartCount", 0)),
                "cpu_percent": st.get("cpu_percent", "n/a"),
                "memory_usage": st.get("memory_usage", "n/a"),
            }
        )

    recent_events: list[dict[str, Any]] = []
    try:
        ev_res = _run_subprocess(
            [
                "docker",
                "events",
                "--since",
                "15m",
                "--until",
                "0s",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                "event=oom",
                "--filter",
                "event=die",
                "--format",
                "{{json .}}",
            ]
        )
        if ev_res.returncode == 0:
            for ln in ev_res.stdout.splitlines()[-30:]:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    ev = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                ev_service = (
                    (ev.get("Actor") or {}).get("Attributes") or {}
                ).get("com.docker.compose.service", "unknown")
                if ev_service not in ("app", "postgres", "valkey", "prometheus"):
                    continue
                recent_events.append(
                    {
                        "time": ev.get("time"),
                        "service": ev_service,
                        "event": ev.get("Action") or ev.get("status"),
                    }
                )
    except Exception:
        pass

    return {
        "project": project,
        "containers": sorted(containers, key=lambda c: str(c.get("service", ""))),
        "recent_events": recent_events,
    }


def get_ledger_state(
    *,
    project: str = DEFAULT_PROJECT,
    app_url: str = DEFAULT_APP_URL,
) -> dict[str, Any]:
    """Call /ledger/verify and run fixed READ ONLY SQL summaries with timeouts."""
    verify_result: dict[str, Any]
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"{app_url}/ledger/verify")
            if resp.status_code == 200:
                verify_result = redact_obj(resp.json())
            else:
                verify_result = {"error": f"HTTP {resp.status_code}", "detail": redact_text(resp.text[:300])}
    except httpx.TimeoutException:
        verify_result = {"error": "timeout calling /ledger/verify"}
    except Exception as exc:
        verify_result = {"error": redact_text(f"{type(exc).__name__}: {exc}")}

    sql_summary: dict[str, Any]
    try:
        pg_cid = _find_container_id(project, "postgres")
        if not pg_cid:
            sql_summary = {"error": f"postgres container not found in project '{project}'"}
        else:
            res = _run_subprocess(
                [
                    "docker",
                    "exec",
                    "-i",
                    pg_cid,
                    "psql",
                    "-U",
                    "payment_user",
                    "-d",
                    "payment_copilot",
                    "-t",
                    "-A",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-c",
                    READ_ONLY_LEDGER_SQL,
                ],
                timeout=8.0,
            )
            if res.returncode != 0:
                sql_summary = {"error": redact_text(res.stderr.strip() or res.stdout.strip() or "psql query failed")[:500]}
            else:
                json_line = next(
                    (ln.strip() for ln in res.stdout.splitlines() if ln.strip().startswith("{")),
                    None,
                )
                if json_line:
                    sql_summary = redact_obj(json.loads(json_line))
                else:
                    sql_summary = {"error": "no JSON output returned from ledger summary query"}
    except subprocess.TimeoutExpired:
        sql_summary = {"error": "timeout running read-only ledger SQL summary"}
    except Exception as exc:
        sql_summary = {"error": redact_text(f"{type(exc).__name__}: {exc}")}

    return {
        "verify": verify_result,
        "summary": sql_summary,
    }
