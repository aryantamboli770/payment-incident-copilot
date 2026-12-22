from __future__ import annotations

import json
import subprocess
from unittest.mock import patch

from mcp_server import tools


def test_redact_text_masks_secrets_and_dsns_but_keeps_auth_prose():
    sample = (
        "DATABASE_URL=postgresql+asyncpg://payment_user:supersecret@netproxy:15432/payment_copilot "
        "redis://:myredispass@valkey:6379/0 "
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abc.def "
        "GEMINI_API_KEY=AIzaSyA1234567890123456789012345678 "
        "api_key=sk_live_abcdefghijklmno "
        'password authentication failed for user "payment_user"'
    )
    out = tools.redact_text(sample)
    assert "supersecret" not in out
    assert "myredispass" not in out
    assert "eyJhbGciOiJIUzI1NiJ9" not in out
    assert "AIzaSyA1234567890123456789012345678" not in out
    assert "sk_live_abcdefghijklmno" not in out
    assert "postgresql+asyncpg://[REDACTED]" in out
    assert "redis://[REDACTED]" in out
    assert "Bearer [REDACTED]" in out
    assert 'password authentication failed for user "payment_user"' in out


def test_query_logs_rejects_netproxy():
    res = tools.query_logs("netproxy")
    assert "error" in res
    assert "not allowed" in res["error"]
    assert "netproxy" not in json.dumps(res).lower()


def test_query_logs_drops_2xx_metrics_and_health_but_keeps_failures():
    lines = "\n".join(
        [
            json.dumps({"event": "http_request", "route": "/metrics", "status": 200, "level": "INFO"}),
            json.dumps({"event": "http_request", "route": "/health", "status": 200, "level": "INFO"}),
            json.dumps({"event": "http_request", "route": "/health", "status": 503, "level": "INFO"}),
            json.dumps({"event": "http_request", "route": "/payments", "status": 201, "level": "INFO"}),
        ]
    )

    def fake_run(args, timeout=10.0):
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid123\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout=lines + "\n", stderr="")

    with patch.object(tools, "_run_subprocess", side_effect=fake_run):
        res = tools.query_logs("app", limit=10)

    assert res["returned"] == 2
    statuses = [e["status"] for e in res["entries"]]
    assert statuses == [503, 201]


def test_query_logs_app_keeps_error_fields_and_filters_disallowed():
    fake_log = json.dumps(
        {
            "ts": "2026-12-22T12:00:00Z",
            "level": "ERROR",
            "logger": "payment_copilot.payments",
            "event": "db_error",
            "message": "db failed with password=secretpass",
            "error": "ConnectionResetError",
            "error_class": "DBAPIError",
            "error_message": "postgresql://user:pw@host:5432/db failed",
            "payment_token": "tok_secret_value",
            "env": {"GEMINI_API_KEY": "AIzaSyFakeKey000000000000000000000"},
        }
    )

    def fake_run(args, timeout=10.0):
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="cid123\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout=fake_log + "\n", stderr="")

    with patch.object(tools, "_run_subprocess", side_effect=fake_run):
        res = tools.query_logs("app", limit=10)

    assert res["service"] == "app"
    assert res["format"] == "json"
    assert res["returned"] == 1
    entry = res["entries"][0]
    assert entry["error"] == "ConnectionResetError"
    assert entry["error_class"] == "DBAPIError"
    assert "pw@" not in entry["error_message"]
    assert "secretpass" not in entry["message"]
    assert "payment_token" not in entry
    assert "env" not in entry


def test_query_logs_postgres_returns_truncated_redacted_text():
    big_lines = "\n".join(
        f"2026-12-22 LOG line {i} postgresql://u:secret{i}@db:5432/app" for i in range(400)
    )

    def fake_run(args, timeout=10.0):
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout="pgcid\n", stderr="")
        return subprocess.CompletedProcess(args, 0, stdout=big_lines, stderr="")

    with patch.object(tools, "_run_subprocess", side_effect=fake_run):
        res = tools.query_logs("postgres", limit=150)

    assert res["service"] == "postgres"
    assert res["format"] == "text"
    assert res["truncated"] is True
    assert "secret" not in res["logs"]
    assert len(res["logs"]) <= tools.MAX_TEXT_LOG_CHARS + 32


def test_get_container_status_allowlists_fields_only():
    ps_json = json.dumps({"ID": "abc123"})
    inspect_json = json.dumps(
        [
            {
                "Name": "/payment_lab-app-1",
                "RestartCount": 2,
                "Config": {
                    "Labels": {"com.docker.compose.service": "app", "secret.label": "hide"},
                    "Env": ["GEMINI_API_KEY=AIzaSyShouldNeverAppear000000000"],
                    "Cmd": ["uvicorn", "app.main:app"],
                },
                "State": {
                    "Status": "running",
                    "ExitCode": 0,
                    "OOMKilled": False,
                    "Health": {"Status": "healthy"},
                },
            }
        ]
    )
    stats_json = json.dumps({"Name": "payment_lab-app-1", "CPUPerc": "1.25%", "MemUsage": "80MiB / 512MiB"})

    def fake_run(args, timeout=10.0):
        if args[:2] == ["docker", "ps"]:
            return subprocess.CompletedProcess(args, 0, stdout=ps_json + "\n", stderr="")
        if args[:2] == ["docker", "stats"]:
            return subprocess.CompletedProcess(args, 0, stdout=stats_json + "\n", stderr="")
        if args[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(args, 0, stdout=inspect_json, stderr="")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    with patch.object(tools, "_run_subprocess", side_effect=fake_run):
        res = tools.get_container_status(project="payment_lab")

    assert len(res["containers"]) == 1
    c = res["containers"][0]
    assert set(c.keys()) == {
        "service",
        "state",
        "health",
        "exit_code",
        "oom_killed",
        "restart_count",
        "cpu_percent",
        "memory_usage",
    }
    assert "hide" not in json.dumps(res)
    assert "GEMINI_API_KEY" not in json.dumps(res)
    assert "uvicorn" not in json.dumps(res)


def test_ledger_sql_is_read_only_with_timeouts():
    sql = tools.READ_ONLY_LEDGER_SQL.upper()
    assert "BEGIN TRANSACTION READ ONLY" in sql
    assert "STATEMENT_TIMEOUT" in sql
    assert "LOCK_TIMEOUT" in sql
    assert "DB_ACTIVITY" in sql
    assert "PG_STAT_ACTIVITY" in sql
    assert "OLDEST_TRANSACTION_AGE_SECONDS" in sql


def test_query_metrics_returns_error_evidence_on_failure():
    res = tools.query_metrics("up", prom_url="http://127.0.0.1:59999")
    assert "error" in res
