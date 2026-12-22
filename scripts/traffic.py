from __future__ import annotations

import argparse
import asyncio
from collections import Counter, deque
import random
import time
from typing import Deque, Dict, List, Optional, Tuple
from uuid import uuid4

import httpx

# Traffic mix (must sum to 1.0)
MIX_SUCCESS = 0.80
MIX_DECLINE = 0.08
MIX_TIMEOUT = 0.02
MIX_REPLAY = 0.05
MIX_REFUND = 0.05

CURRENCIES = ("INR", "USD")


def skewed_amount_minor() -> int:
    """Return realistic integer minor-unit amounts skewed toward smaller values."""
    bucket = random.random()
    if bucket < 0.60:
        return random.randint(100, 1500)
    if bucket < 0.90:
        return random.randint(1501, 10000)
    return random.randint(10001, 50000)


def percentile(sorted_values: List[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    idx = int(round((pct / 100.0) * (len(sorted_values) - 1)))
    idx = max(0, min(len(sorted_values) - 1, idx))
    return sorted_values[idx]


def format_summary(
    label: str,
    total_sent: int,
    ok_count: int,
    status_counts: Counter,
    latencies_ms: List[float],
) -> str:
    rate = (100.0 * ok_count / total_sent) if total_sent > 0 else 0.0
    s = sorted(latencies_ms)
    p50 = percentile(s, 50)
    p95 = percentile(s, 95)
    p99 = percentile(s, 99)
    statuses = dict(sorted(status_counts.items(), key=lambda kv: str(kv[0])))
    return (
        f"[{label}] sent={total_sent} success_rate={rate:.1f}% "
        f"statuses={statuses} latency_ms(p50={p50:.1f} p95={p95:.1f} p99={p99:.1f})"
    )


async def send_one(
    client: httpx.AsyncClient,
    merchants: List[str],
    recent_payments: Deque[Tuple[str, Dict[str, object]]],
    refundable_payments: Deque[Tuple[str, int]],
    mix_success: float,
    mix_decline: float,
    mix_timeout: float,
    mix_replay: float,
) -> Tuple[str, float]:
    """Send a single traffic event and return (status_label, latency_ms)."""
    req_id = str(uuid4())
    roll = random.random()

    t_replay = mix_success + mix_decline + mix_timeout
    t_refund = t_replay + mix_replay

    method = "POST"
    path = "/payments"
    headers = {"X-Request-ID": req_id}
    body: Dict[str, object]
    action = "payment"

    if roll >= t_refund and refundable_payments:
        payment_id, remaining = refundable_payments.popleft()
        refund_amount = max(1, min(remaining, random.randint(1, max(1, remaining // 2))))
        path = f"/payments/{payment_id}/refunds"
        headers["Idempotency-Key"] = f"traf-ref-{uuid4().hex}"
        body = {"amount_minor": refund_amount}
        action = "refund"
        new_remaining = remaining - refund_amount
        if new_remaining > 100:
            refundable_payments.append((payment_id, new_remaining))
    elif roll >= t_replay and roll < t_refund and recent_payments:
        prev_key, prev_body = random.choice(list(recent_payments))
        headers["Idempotency-Key"] = prev_key
        body = dict(prev_body)
        action = "replay"
    else:
        if roll < mix_success:
            token = "tok_success"
        elif roll < mix_success + mix_decline:
            token = "tok_decline"
        else:
            token = "tok_timeout"

        idemp_key = f"traf-pay-{uuid4().hex}"
        headers["Idempotency-Key"] = idemp_key
        body = {
            "merchant_id": random.choice(merchants),
            "amount_minor": skewed_amount_minor(),
            "currency": random.choice(CURRENCIES),
            "payment_token": token,
        }
        action = token

    start = time.perf_counter()
    try:
        resp = await client.request(method, path, headers=headers, json=body)
        latency_ms = (time.perf_counter() - start) * 1000.0
        status_label = str(resp.status_code)

        if resp.status_code == 201 and action == "tok_success":
            data = resp.json()
            recent_payments.append((headers["Idempotency-Key"], body))
            refundable_payments.append((data["id"], int(data["amount_minor"])))

        return status_label, latency_ms
    except httpx.TimeoutException:
        return "client_timeout", (time.perf_counter() - start) * 1000.0
    except httpx.HTTPError:
        return "conn_error", (time.perf_counter() - start) * 1000.0


async def run_traffic(args: argparse.Namespace) -> None:
    mix_decline = max(0.0, min(1.0, float(args.decline_ratio)))
    mix_timeout = max(0.0, min(1.0, float(args.timeout_ratio)))
    mix_replay = max(0.0, min(1.0, float(args.replay_ratio)))
    mix_refund = MIX_REFUND
    other = mix_decline + mix_timeout + mix_replay
    if other + mix_refund > 1.0:
        mix_refund = max(0.0, 1.0 - other)
    mix_success = max(0.0, 1.0 - mix_decline - mix_timeout - mix_replay - mix_refund)

    merchants = [f"merch_traf_{i + 1}" for i in range(max(1, args.merchants))]
    recent_payments: Deque[Tuple[str, Dict[str, object]]] = deque(maxlen=200)
    refundable_payments: Deque[Tuple[str, int]] = deque(maxlen=200)

    total_sent = 0
    ok_count = 0
    status_counts: Counter = Counter()
    latencies_ms: List[float] = []

    interval = 1.0 / max(0.1, float(args.rps))
    start_time = time.monotonic()
    last_report = start_time
    pending: set = set()

    limits = httpx.Limits(max_connections=50, max_keepalive_connections=20)
    async with httpx.AsyncClient(base_url=args.base_url, timeout=5.0, limits=limits) as client:
        def _record(task: asyncio.Task) -> None:
            nonlocal total_sent, ok_count
            try:
                status_label, latency_ms = task.result()
            except Exception:
                status_label, latency_ms = "error", 0.0
            total_sent += 1
            if status_label.startswith("2"):
                ok_count += 1
            status_counts[status_label] += 1
            latencies_ms.append(latency_ms)

        try:
            next_tick = time.monotonic()
            while True:
                now = time.monotonic()
                if args.duration > 0 and (now - start_time) >= args.duration:
                    break

                task = asyncio.create_task(
                    send_one(
                        client,
                        merchants,
                        recent_payments,
                        refundable_payments,
                        mix_success,
                        mix_decline,
                        mix_timeout,
                        mix_replay,
                    )
                )
                pending.add(task)
                task.add_done_callback(lambda t: (pending.discard(t), _record(t)))

                if (now - last_report) >= 10.0:
                    print(
                        format_summary(
                            f"{int(now - start_time)}s",
                            total_sent,
                            ok_count,
                            status_counts,
                            latencies_ms,
                        ),
                        flush=True,
                    )
                    last_report = now

                next_tick += interval
                sleep_for = next_tick - time.monotonic()
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)
        except asyncio.CancelledError:
            pass
        finally:
            if pending:
                await asyncio.gather(*list(pending), return_exceptions=True)

    print(
        format_summary("FINAL", total_sent, ok_count, status_counts, latencies_ms),
        flush=True,
    )


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Async traffic generator for payment-copilot")
    parser.add_argument("--rps", type=float, default=5.0, help="Target requests per second")
    parser.add_argument(
        "--duration",
        type=int,
        default=60,
        help="Duration in seconds (0 = run until Ctrl+C)",
    )
    parser.add_argument("--base-url", type=str, default="http://localhost:8000", help="API base URL")
    parser.add_argument("--merchants", type=int, default=5, help="Number of simulated merchants")
    parser.add_argument("--timeout-ratio", type=float, default=MIX_TIMEOUT, help="Fraction of timeout tokens")
    parser.add_argument("--decline-ratio", type=float, default=MIX_DECLINE, help="Fraction of decline tokens")
    parser.add_argument("--replay-ratio", type=float, default=MIX_REPLAY, help="Fraction of idempotent replays")
    return parser.parse_args(argv)


def main() -> None:
    args = parse_args()
    try:
        asyncio.run(run_traffic(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
