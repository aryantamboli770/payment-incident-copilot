from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
SCENARIOS_DIR = ROOT_DIR / "scenarios"
RUNS_DIR = ROOT_DIR / "runs"
TRAFFIC_SCRIPT = ROOT_DIR / "scripts" / "traffic.py"

COMPOSE_PROJECT = "payment_lab"
COMPOSE_BASE = [
    "docker",
    "compose",
    "-p",
    COMPOSE_PROJECT,
    "-f",
    str(ROOT_DIR / "docker-compose.yml"),
    "-f",
    str(ROOT_DIR / "docker-compose.lab.yml"),
]

PROM_URL = "http://localhost:9090"
APP_URL = "http://localhost:8000"

BASELINE_SECONDS = 30
OBSERVE_SECONDS = 60

SUMMARY_QUERIES: Dict[str, str] = {
    "http_requests_rate_by_status": "sum by (status) (rate(http_requests_total[1m]))",
    "http_success_rate": 'sum(rate(http_requests_total{route="/payments",status=~"2.."}[1m])) / sum(rate(http_requests_total{route="/payments"}[1m]))',
    "http_p99_latency_s": "histogram_quantile(0.99, sum(rate(http_request_duration_seconds_bucket[1m])) by (le))",
    "gateway_p99_latency_s": "histogram_quantile(0.99, sum(rate(gateway_call_duration_seconds_bucket[1m])) by (le))",
    "payments_rate_by_status": "sum by (status) (rate(payments_total[1m]))",
    "db_errors_rate": "sum(rate(db_errors_total[1m])) or vector(0)",
    "redis_errors_rate": "sum(rate(redis_errors_total[1m])) or vector(0)",
    "redis_fallback_rate": "sum(rate(redis_fallback_total[1m])) or vector(0)",
    "rate_limited_rate": "sum(rate(rate_limited_total[1m])) or vector(0)",
    "idempotency_replays_rate": "sum(rate(idempotency_replays_total[1m])) or vector(0)",
    "ledger_balanced": "ledger_balanced",
    "app_dependency_up": "app_dependency_up",
    "db_pool_in_use": "db_pool_in_use",
    "db_pool_size": "db_pool_size",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def run_cmd(
    args: List[str],
    *,
    env: Optional[Dict[str, str]] = None,
    check: bool = True,
    capture: bool = True,
) -> subprocess.CompletedProcess:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        args,
        cwd=str(ROOT_DIR),
        env=merged_env,
        check=check,
        capture_output=capture,
        text=True,
    )


def compose(
    *extra: str,
    env: Optional[Dict[str, str]] = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    return run_cmd(COMPOSE_BASE + list(extra), env=env, check=check)


def load_scenarios() -> Dict[str, Dict[str, Any]]:
    scenarios: Dict[str, Dict[str, Any]] = {}
    for path in sorted(SCENARIOS_DIR.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        scenarios[data["id"]] = data
    return scenarios


def stop_dev_stack_if_running() -> None:
    """Stop the default dev compose project (without deleting volumes) to avoid port clashes."""
    run_cmd(
        ["docker", "compose", "-p", "payment_copilot", "stop"],
        check=False,
    )


def wait_for_app_healthy(timeout_s: float = 45.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                r = client.get(f"{APP_URL}/health")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    raise RuntimeError("app did not become healthy in time")


def wait_for_app_reachable(timeout_s: float = 25.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                client.get(f"{APP_URL}/metrics")
                return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)


def wait_for_prometheus_ready(timeout_s: float = 30.0) -> None:
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=2.0) as client:
        while time.monotonic() < deadline:
            try:
                r = client.get(f"{PROM_URL}/-/healthy")
                if r.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    raise RuntimeError("prometheus did not become healthy in time")


def reset_stack() -> None:
    """Reset the payment_lab stack to a clean healthy state."""
    stop_dev_stack_if_running()
    compose("down", "-v", "--remove-orphans", check=False)
    compose("up", "-d", "--build", "postgres", "valkey", "netproxy", "app", "prometheus")
    wait_for_app_healthy(timeout_s=60.0)
    wait_for_prometheus_ready(timeout_s=45.0)


def query_prom_scalar(query: str) -> Optional[float]:
    with httpx.Client(timeout=5.0) as client:
        try:
            r = client.get(f"{PROM_URL}/api/v1/query", params={"query": query})
            payload = r.json()
        except Exception:
            return None
    results = payload.get("data", {}).get("result", [])
    if not results:
        return None
    raw = results[0].get("value", [None, None])[1]
    if raw is None or raw in ("NaN", "+Inf", "-Inf"):
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def collect_prom_snapshot() -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    with httpx.Client(timeout=5.0) as client:
        for name, query in SUMMARY_QUERIES.items():
            try:
                r = client.get(f"{PROM_URL}/api/v1/query", params={"query": query})
                out[name] = r.json()
            except Exception as exc:
                out[name] = {"error": str(exc)}
    return out


def collect_container_status() -> Dict[str, Any]:
    ps_res = compose("ps", "-a", "--format", "json", check=False)
    containers: Dict[str, Any] = {}
    for line in ps_res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            info = json.loads(line)
        except json.JSONDecodeError:
            continue
        cid = info.get("ID") or info.get("Name")
        service = info.get("Service") or cid
        inspect_res = run_cmd(["docker", "inspect", cid], check=False)
        if inspect_res.returncode == 0:
            try:
                raw = json.loads(inspect_res.stdout)[0]
                state = raw.get("State", {})
                containers[service] = {
                    "name": raw.get("Name", "").lstrip("/"),
                    "status": state.get("Status"),
                    "exit_code": state.get("ExitCode"),
                    "oom_killed": state.get("OOMKilled"),
                    "restart_count": raw.get("RestartCount", 0),
                    "started_at": state.get("StartedAt"),
                    "finished_at": state.get("FinishedAt"),
                }
            except Exception:
                containers[service] = {"raw": info}
    return containers


def collect_app_logs() -> str:
    res = compose("logs", "--no-log-prefix", "app", check=False)
    return res.stdout


def start_events_listener(events_path: Path) -> subprocess.Popen:
    fh = open(events_path, "w", encoding="utf-8")
    proc = subprocess.Popen(
        [
            "docker",
            "events",
            "--filter",
            f"label=com.docker.compose.project={COMPOSE_PROJECT}",
            "--filter",
            "event=oom",
            "--filter",
            "event=die",
            "--format",
            "{{json .}}",
        ],
        stdout=fh,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    proc._log_fh = fh  # type: ignore[attr-defined]
    return proc


def stop_events_listener(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
    finally:
        fh = getattr(proc, "_log_fh", None)
        if fh is not None:
            fh.close()


def start_traffic_proc(extra_args: Optional[List[str]] = None) -> subprocess.Popen:
    cmd = [
        sys.executable,
        str(TRAFFIC_SCRIPT),
        "--rps",
        "5",
        "--duration",
        "0",
        "--base-url",
        APP_URL,
        "--merchants",
        "5",
    ]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.Popen(
        cmd,
        cwd=str(ROOT_DIR),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def apply_scenario(scenario_id: str) -> None:
    """Apply scenario change and recreate app identically in every scenario."""
    app_env: Dict[str, str] = {}

    if scenario_id == "00_healthy":
        pass
    elif scenario_id == "01_postgres_stopped":
        compose("stop", "postgres")
    elif scenario_id == "09_valkey_stopped":
        compose("stop", "valkey")
    elif scenario_id == "12_gateway_high_latency":
        app_env["GATEWAY_LATENCY_MS"] = "800"
    elif scenario_id == "20_ledger_imbalance":
        sql = (
            "INSERT INTO ledger_entries (payment_id, refund_id, account_id, direction, amount_minor) "
            "SELECT id, NULL, (SELECT id FROM accounts WHERE name='customer_clearing'), 'debit', 1234 "
            "FROM payments ORDER BY created_at DESC LIMIT 1;"
        )
        compose(
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            "payment_user",
            "-d",
            "payment_copilot",
            "-c",
            sql,
        )
    else:
        raise ValueError(f"Scenario not yet implemented: {scenario_id}")

    # Always recreate app identically so container restarts are not a giveaway.
    compose("up", "-d", "--force-recreate", "--no-deps", "app", env=app_env)
    wait_for_app_reachable(timeout_s=25.0)


def evaluate_signal(
    sig: Dict[str, Any],
    *,
    baseline_values: Dict[str, Optional[float]],
    observe_values: Dict[str, Optional[float]],
    baseline_containers: Dict[str, Any],
    observe_containers: Dict[str, Any],
) -> Tuple[bool, str]:
    sig_type = sig["type"]
    name = sig["name"]

    if sig_type == "prom_gauge_eq":
        expected = float(sig["expected"])
        b_val = baseline_values.get(name)
        o_val = observe_values.get(name)
        triggered = (o_val is not None) and (o_val == expected) and (b_val != expected)
        return triggered, f"baseline={b_val} observe={o_val} expected={expected}"

    if sig_type == "prom_delta_vs_baseline":
        min_delta = float(sig["min_delta"])
        b_val = baseline_values.get(name)
        o_val = observe_values.get(name)
        b_num = b_val if b_val is not None else 0.0
        o_num = o_val if o_val is not None else 0.0
        delta = o_num - b_num
        triggered = delta >= min_delta
        return triggered, f"baseline={b_num:.4f} observe={o_num:.4f} delta={delta:.4f} (min={min_delta})"

    if sig_type == "prom_ratio_vs_baseline":
        min_ratio = float(sig["min_ratio"])
        min_abs = float(sig.get("min_abs", 0.0))
        b_val = baseline_values.get(name)
        o_val = observe_values.get(name)
        if o_val is None:
            return False, f"baseline={b_val} observe=None"
        b_base = b_val if (b_val is not None and b_val > 0.0) else 0.001
        ratio = o_val / b_base
        triggered = (o_val >= min_abs) and (ratio >= min_ratio)
        return triggered, f"baseline={b_val} observe={o_val:.4f} ratio={ratio:.2f} (min_ratio={min_ratio}, min_abs={min_abs})"

    if sig_type == "container_state":
        service = sig["service"]
        expected_status = sig["expected_status"]
        b_status = (baseline_containers.get(service) or {}).get("status")
        o_status = (observe_containers.get(service) or {}).get("status")
        triggered = (o_status == expected_status) and (b_status != expected_status)
        return triggered, f"service={service} baseline={b_status} observe={o_status} expected={expected_status}"

    return False, f"unknown signal type: {sig_type}"


def run_scenario(scenario: Dict[str, Any]) -> Dict[str, Any]:
    scenario_id = scenario["id"]
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir = RUNS_DIR / scenario_id / timestamp
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"=== Running {scenario_id} -> {out_dir} ===", flush=True)
    events_proc: Optional[subprocess.Popen] = None
    traffic_proc: Optional[subprocess.Popen] = None

    start_time = utc_now_iso()
    injection_time: Optional[str] = None
    end_time: Optional[str] = None

    all_signals = scenario.get("expected_signals", []) + scenario.get("forbidden_signals", [])
    prom_signals = [s for s in all_signals if s["type"].startswith("prom_")]

    try:
        reset_stack()
        events_proc = start_events_listener(out_dir / "events.jsonl")
        traffic_proc = start_traffic_proc()

        print(f"[{scenario_id}] Baseline {BASELINE_SECONDS}s...", flush=True)
        time.sleep(BASELINE_SECONDS)

        # Save baseline evidence BEFORE recreating app.
        baseline_prom = collect_prom_snapshot()
        baseline_signal_vals = {s["name"]: query_prom_scalar(s["query"]) for s in prom_signals}
        baseline_containers = collect_container_status()
        baseline_logs = collect_app_logs()
        (out_dir / "baseline_prometheus.json").write_text(
            json.dumps(baseline_prom, indent=2), encoding="utf-8"
        )
        (out_dir / "baseline_containers.json").write_text(
            json.dumps(baseline_containers, indent=2), encoding="utf-8"
        )
        (out_dir / "baseline_app.log").write_text(baseline_logs, encoding="utf-8")

        injection_time = utc_now_iso()
        print(f"[{scenario_id}] Applying scenario + recreating app...", flush=True)
        apply_scenario(scenario_id)

        print(f"[{scenario_id}] Observe {OBSERVE_SECONDS}s...", flush=True)
        time.sleep(OBSERVE_SECONDS)

        end_time = utc_now_iso()

        # Collect observe evidence BEFORE any container removal or reset.
        observe_prom = collect_prom_snapshot()
        observe_signal_vals = {s["name"]: query_prom_scalar(s["query"]) for s in prom_signals}
        observe_containers = collect_container_status()
        observe_logs = collect_app_logs()
        (out_dir / "observe_prometheus.json").write_text(
            json.dumps(observe_prom, indent=2), encoding="utf-8"
        )
        (out_dir / "observe_containers.json").write_text(
            json.dumps(observe_containers, indent=2), encoding="utf-8"
        )
        (out_dir / "observe_app.log").write_text(observe_logs, encoding="utf-8")

        signal_results: List[Dict[str, Any]] = []
        if scenario_id == "00_healthy":
            passed = True
            for sig in scenario.get("forbidden_signals", []):
                triggered, detail = evaluate_signal(
                    sig,
                    baseline_values=baseline_signal_vals,
                    observe_values=observe_signal_vals,
                    baseline_containers=baseline_containers,
                    observe_containers=observe_containers,
                )
                ok = not triggered
                if not ok:
                    passed = False
                signal_results.append(
                    {"name": sig["name"], "kind": "forbidden", "ok": ok, "detail": detail}
                )
        else:
            passed = True
            for sig in scenario.get("expected_signals", []):
                triggered, detail = evaluate_signal(
                    sig,
                    baseline_values=baseline_signal_vals,
                    observe_values=observe_signal_vals,
                    baseline_containers=baseline_containers,
                    observe_containers=observe_containers,
                )
                ok = triggered
                if not ok:
                    passed = False
                signal_results.append(
                    {"name": sig["name"], "kind": "expected", "ok": ok, "detail": detail}
                )

        result = {
            "scenario_id": scenario_id,
            "start_time": start_time,
            "injection_time": injection_time,
            "end_time": end_time,
            "baseline_seconds": BASELINE_SECONDS,
            "observe_seconds": OBSERVE_SECONDS,
            "passed": passed,
            "signals": signal_results,
        }
        (out_dir / "run.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(
            f"[{scenario_id}] RESULT: {'PASS' if passed else 'FAIL'}",
            flush=True,
        )
        for sr in signal_results:
            print(f"  - {sr['name']} ({sr['kind']}): ok={sr['ok']} | {sr['detail']}", flush=True)
        return result
    finally:
        stop_proc(traffic_proc)
        stop_events_listener(events_proc)
        print(f"[{scenario_id}] Resetting stack...", flush=True)
        try:
            compose("down", "-v", "--remove-orphans", check=False)
        except Exception as exc:
            print(f"[{scenario_id}] Reset warning: {exc}", flush=True)


def main() -> None:
    scenarios = load_scenarios()
    parser = argparse.ArgumentParser(description="Lab scenario runner for payment-copilot")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List available scenarios")
    run_p = sub.add_parser("run", help="Run one or all scenarios")
    run_p.add_argument("scenario_id", nargs="?", help="Scenario ID to run")
    run_p.add_argument("--all", action="store_true", help="Run all defined scenarios")
    sub.add_parser("reset", help="Reset payment_lab stack to clean healthy state")

    args = parser.parse_args()

    if args.command == "list":
        for sid, data in scenarios.items():
            print(f"{sid:28s} {data.get('category', ''):10s} {data.get('name', '')}")
        return

    if args.command == "reset":
        reset_stack()
        print("payment_lab stack reset and healthy.")
        return

    if args.command == "run":
        if args.all:
            targets = list(scenarios.values())
        elif args.scenario_id and args.scenario_id in scenarios:
            targets = [scenarios[args.scenario_id]]
        else:
            print("Provide a valid scenario ID or --all.", file=sys.stderr)
            sys.exit(2)

        def _handle_sigint(_sig: int, _frame: Any) -> None:
            raise KeyboardInterrupt

        signal.signal(signal.SIGINT, _handle_sigint)

        results: List[Dict[str, Any]] = []
        for s in targets:
            results.append(run_scenario(s))

        print("\n=== SUMMARY ===")
        for r in results:
            print(f"{r['scenario_id']:28s} {'PASS' if r['passed'] else 'FAIL'}")


if __name__ == "__main__":
    main()
