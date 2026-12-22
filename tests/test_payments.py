import asyncio
import json
import os
import re
import shutil
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")


def _new_key(prefix: str = "test") -> str:
    return f"{prefix}-{uuid4().hex}"


def _new_merchant() -> str:
    return f"merch_{uuid4().hex[:10]}"


@pytest.mark.asyncio
async def test_1_payment_success_and_balanced_ledger():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        before = (await client.get("/ledger/verify")).json()
        assert before["balanced"] is True

        resp = await client.post(
            "/payments",
            headers={"Idempotency-Key": _new_key("succ")},
            json={
                "merchant_id": _new_merchant(),
                "amount_minor": 1500,
                "currency": "INR",
                "payment_token": "tok_success",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "success"
        assert data["amount_minor"] == 1500
        assert data["currency"] == "INR"
        assert data["failure_reason"] is None

        fetched = await client.get(f"/payments/{data['id']}")
        assert fetched.status_code == 200
        assert fetched.json()["status"] == "success"

        after = (await client.get("/ledger/verify")).json()
        assert after["balanced"] is True
        assert after["total_debits"] - before["total_debits"] == 1500
        assert after["total_credits"] - before["total_credits"] == 1500


@pytest.mark.asyncio
async def test_2_payment_decline_creates_no_ledger_entries():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        before = (await client.get("/ledger/verify")).json()

        resp = await client.post(
            "/payments",
            headers={"Idempotency-Key": _new_key("decl")},
            json={
                "merchant_id": _new_merchant(),
                "amount_minor": 2500,
                "currency": "USD",
                "payment_token": "tok_decline",
            },
        )
        assert resp.status_code == 201
        data = resp.json()
        assert data["status"] == "failed"
        assert data["failure_reason"] == "card_declined"

        after = (await client.get("/ledger/verify")).json()
        assert after["balanced"] is True
        assert after["total_debits"] == before["total_debits"]
        assert after["total_credits"] == before["total_credits"]


@pytest.mark.asyncio
async def test_3_idempotent_replay_returns_identical_response():
    key = _new_key("replay")
    payload = {
        "merchant_id": _new_merchant(),
        "amount_minor": 4200,
        "currency": "USD",
        "payment_token": "tok_success",
    }

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        first = await client.post("/payments", headers={"Idempotency-Key": key}, json=payload)
        assert first.status_code == 201
        assert "idempotent-replay" not in {k.lower() for k in first.headers}

        second = await client.post("/payments", headers={"Idempotency-Key": key}, json=payload)
        assert second.status_code == first.status_code
        assert second.headers.get("Idempotent-Replay") == "true"
        assert second.json() == first.json()


@pytest.mark.asyncio
async def test_4_same_key_different_body_returns_422():
    key = _new_key("mismatch")
    merchant = _new_merchant()

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        first = await client.post(
            "/payments",
            headers={"Idempotency-Key": key},
            json={
                "merchant_id": merchant,
                "amount_minor": 1000,
                "currency": "USD",
                "payment_token": "tok_success",
            },
        )
        assert first.status_code == 201

        second = await client.post(
            "/payments",
            headers={"Idempotency-Key": key},
            json={
                "merchant_id": merchant,
                "amount_minor": 9999,
                "currency": "USD",
                "payment_token": "tok_success",
            },
        )
        assert second.status_code == 422


@pytest.mark.asyncio
async def test_5_twenty_parallel_requests_create_exactly_one_payment():
    key = _new_key("parallel")
    payload = {
        "merchant_id": _new_merchant(),
        "amount_minor": 3300,
        "currency": "INR",
        "payment_token": "tok_success",
    }

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        before = (await client.get("/ledger/verify")).json()

        responses = await asyncio.gather(
            *[
                client.post("/payments", headers={"Idempotency-Key": key}, json=payload)
                for _ in range(20)
            ]
        )

        status_codes = [r.status_code for r in responses]
        assert all(code in (201, 409) for code in status_codes)

        created_ids = {r.json()["id"] for r in responses if r.status_code == 201}
        assert len(created_ids) == 1

        after = (await client.get("/ledger/verify")).json()
        assert after["balanced"] is True
        assert after["total_debits"] - before["total_debits"] == 3300
        assert after["total_credits"] - before["total_credits"] == 3300


@pytest.mark.asyncio
async def test_6_partial_refund_and_over_refund_rejected():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        pay_resp = await client.post(
            "/payments",
            headers={"Idempotency-Key": _new_key("pay-ref")},
            json={
                "merchant_id": _new_merchant(),
                "amount_minor": 1000,
                "currency": "USD",
                "payment_token": "tok_success",
            },
        )
        assert pay_resp.status_code == 201
        payment_id = pay_resp.json()["id"]

        partial = await client.post(
            f"/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": _new_key("ref-1")},
            json={"amount_minor": 400},
        )
        assert partial.status_code == 201
        assert partial.json()["amount_minor"] == 400
        assert partial.json()["payment_status"] == "partially_refunded"

        over_refund = await client.post(
            f"/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": _new_key("ref-over")},
            json={"amount_minor": 700},
        )
        assert over_refund.status_code == 422

        final_refund = await client.post(
            f"/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": _new_key("ref-2")},
            json={"amount_minor": 600},
        )
        assert final_refund.status_code == 201
        assert final_refund.json()["payment_status"] == "refunded"

        after_full = await client.post(
            f"/payments/{payment_id}/refunds",
            headers={"Idempotency-Key": _new_key("ref-extra")},
            json={"amount_minor": 100},
        )
        assert after_full.status_code == 409


@pytest.mark.asyncio
async def test_7_ledger_verify_reports_balanced():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        resp = await client.get("/ledger/verify")
        assert resp.status_code == 200
        body = resp.json()
        assert body["balanced"] is True
        assert body["total_debits"] == body["total_credits"]
        assert body["unbalanced_payment_ids"] == []


@pytest.mark.asyncio
async def test_8_rate_limit_101st_request_returns_429():
    # Ensure all 101 requests land inside the same 60-second fixed window.
    seconds_in_window = time.time() % 60
    if seconds_in_window > 50:
        await asyncio.sleep(60 - seconds_in_window + 0.2)

    merchant = _new_merchant()
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        for batch_start in range(0, 100, 25):
            batch_resps = await asyncio.gather(
                *[
                    client.post(
                        "/payments",
                        headers={"Idempotency-Key": _new_key(f"rl-{i}")},
                        json={
                            "merchant_id": merchant,
                            "amount_minor": 100,
                            "currency": "USD",
                            "payment_token": "tok_decline",
                        },
                    )
                    for i in range(batch_start, batch_start + 25)
                ]
            )
            assert all(r.status_code == 201 for r in batch_resps)

        blocked = await client.post(
            "/payments",
            headers={"Idempotency-Key": _new_key("rl-101")},
            json={
                "merchant_id": merchant,
                "amount_minor": 100,
                "currency": "USD",
                "payment_token": "tok_decline",
            },
        )
        assert blocked.status_code == 429
        assert "retry-after" in {k.lower() for k in blocked.headers}


@pytest.mark.asyncio
async def test_9_health_returns_503_when_valkey_down():
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available to stop/start valkey")

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        healthy = await client.get("/health")
        assert healthy.status_code == 200
        assert healthy.json() == {"status": "ok", "postgres": "up", "redis": "up"}

        try:
            subprocess.run(["docker", "compose", "stop", "valkey"], check=True, capture_output=True)
            degraded = await client.get("/health")
            assert degraded.status_code == 503
            body = degraded.json()
            assert body["status"] == "degraded"
            assert body["postgres"] == "up"
            assert body["redis"] == "down"
        finally:
            subprocess.run(["docker", "compose", "start", "valkey"], check=True, capture_output=True)
            for _ in range(20):
                check = await client.get("/health")
                if check.status_code == 200:
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail("Valkey did not recover in time after restart")


def _extract_metric_value(metrics_text: str, metric_line_prefix: str) -> float:
    pattern = re.compile(rf"^{re.escape(metric_line_prefix)}\s+([0-9eE+\-\.]+)$", re.MULTILINE)
    match = pattern.search(metrics_text)
    return float(match.group(1)) if match else 0.0


@pytest.mark.asyncio
async def test_10_metrics_endpoint_exposes_core_metrics():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        resp = await client.get("/metrics")
        assert resp.status_code == 200
        body = resp.text
        assert "http_requests_total" in body
        assert "payments_total" in body


@pytest.mark.asyncio
async def test_11_payment_increments_payments_total_metric():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        before_text = (await client.get("/metrics")).text
        before_val = _extract_metric_value(before_text, 'payments_total{status="success"}')

        resp = await client.post(
            "/payments",
            headers={"Idempotency-Key": _new_key("metric-succ")},
            json={
                "merchant_id": _new_merchant(),
                "amount_minor": 1200,
                "currency": "INR",
                "payment_token": "tok_success",
            },
        )
        assert resp.status_code == 201

        after_text = (await client.get("/metrics")).text
        after_val = _extract_metric_value(after_text, 'payments_total{status="success"}')
        assert after_val == before_val + 1.0


@pytest.mark.asyncio
async def test_12_request_id_generated_and_echoed():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        auto_resp = await client.get("/health")
        assert auto_resp.status_code == 200
        assert auto_resp.headers.get("X-Request-ID")

        supplied = f"req-test-{uuid4().hex}"
        echo_resp = await client.get("/health", headers={"X-Request-ID": supplied})
        assert echo_resp.status_code == 200
        assert echo_resp.headers.get("X-Request-ID") == supplied


@pytest.mark.asyncio
async def test_13_payment_log_line_is_valid_json_with_ids():
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available to inspect app logs")

    req_id = f"req-log-{uuid4().hex}"
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=10.0) as client:
        resp = await client.post(
            "/payments",
            headers={
                "Idempotency-Key": _new_key("log-json"),
                "X-Request-ID": req_id,
            },
            json={
                "merchant_id": _new_merchant(),
                "amount_minor": 500,
                "currency": "USD",
                "payment_token": "tok_success",
            },
        )
        assert resp.status_code == 201
        payment_id = resp.json()["id"]

    await asyncio.sleep(0.2)
    logs = subprocess.run(
        ["docker", "compose", "logs", "--no-log-prefix", "--tail", "200", "app"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    matched_lines = []
    for line in logs.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        parsed = json.loads(line)
        if parsed.get("request_id") == req_id:
            matched_lines.append(parsed)

    assert len(matched_lines) >= 1
    assert any(entry.get("payment_id") == payment_id for entry in matched_lines)


@pytest.mark.asyncio
async def test_14_redis_fallback_metric_increments_when_valkey_down():
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available to stop/start valkey")

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        try:
            subprocess.run(["docker", "compose", "stop", "valkey"], check=True, capture_output=True)

            resp = await client.post(
                "/payments",
                headers={"Idempotency-Key": _new_key("valkey-down")},
                json={
                    "merchant_id": _new_merchant(),
                    "amount_minor": 1000,
                    "currency": "INR",
                    "payment_token": "tok_success",
                },
            )
            assert resp.status_code == 201
            assert resp.json()["status"] == "success"

            metrics_text = (await client.get("/metrics")).text
            val = _extract_metric_value(
                metrics_text,
                'redis_fallback_total{component="idempotency_lookup"}',
            )
            assert val >= 1.0
        finally:
            subprocess.run(["docker", "compose", "start", "valkey"], check=True, capture_output=True)
            for _ in range(20):
                check = await client.get("/health")
                if check.status_code == 200:
                    break
                await asyncio.sleep(0.5)
            else:
                pytest.fail("Valkey did not recover in time after restart")

