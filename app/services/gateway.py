import asyncio
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class GatewayResult:
    approved: bool
    failure_reason: str | None = None
    provider_ref: str | None = None


class GatewayTimeoutError(Exception):
    """Raised when the upstream payment gateway times out."""


class PaymentGateway(Protocol):
    """Pluggable gateway interface to allow swapping test-mode for a real processor."""

    async def charge(
        self,
        *,
        payment_id: UUID,
        merchant_id: str,
        amount_minor: int,
        currency: str,
        payment_token: str,
    ) -> GatewayResult:
        ...


class TestModeGateway:
    """Simulated test-mode gateway (no real money movement)."""

    def __init__(
        self,
        *,
        latency_ms: int = 20,
        timeout_ms: int = 250,
        api_key: str = "",
        expected_api_key: str = "",
    ) -> None:
        self.latency_ms = max(0, latency_ms)
        self.timeout_ms = max(0, timeout_ms)
        self.api_key = api_key
        self.expected_api_key = expected_api_key

    async def charge(
        self,
        *,
        payment_id: UUID,
        merchant_id: str,
        amount_minor: int,
        currency: str,
        payment_token: str,
    ) -> GatewayResult:
        if self.expected_api_key and self.api_key != self.expected_api_key:
            return GatewayResult(approved=False, failure_reason="gateway_auth_failed")

        if payment_token == "tok_timeout":
            if self.timeout_ms > 0:
                await asyncio.sleep(self.timeout_ms / 1000.0)
            raise GatewayTimeoutError("Simulated gateway timeout for tok_timeout")

        if self.latency_ms > 0:
            await asyncio.sleep(self.latency_ms / 1000.0)

        if payment_token == "tok_success":
            return GatewayResult(approved=True, provider_ref=f"sim_{payment_id}")

        if payment_token == "tok_decline":
            return GatewayResult(approved=False, failure_reason="card_declined")

        return GatewayResult(approved=False, failure_reason="invalid_payment_token")
