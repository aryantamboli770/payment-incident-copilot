from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PaymentCreateRequest(BaseModel):
    merchant_id: str = Field(..., min_length=1, max_length=128)
    amount_minor: int = Field(..., gt=0, description="Amount in integer minor units (cents/paise)")
    currency: str = Field(..., min_length=3, max_length=3)
    payment_token: str = Field(..., min_length=1, max_length=128)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, value: str) -> str:
        normalized = value.strip().upper()
        if len(normalized) != 3 or not normalized.isalpha():
            raise ValueError("currency must be a 3-letter ISO code")
        return normalized


class PaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    idempotency_key: str
    merchant_id: str
    amount_minor: int
    currency: str
    status: str
    failure_reason: str | None = None
    refunded_amount_minor: int = 0
    created_at: datetime
    updated_at: datetime


class RefundCreateRequest(BaseModel):
    amount_minor: int = Field(..., gt=0, description="Refund amount in integer minor units")


class RefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    payment_id: UUID
    idempotency_key: str
    amount_minor: int
    status: str
    payment_status: str
    created_at: datetime


class HealthResponse(BaseModel):
    status: str
    postgres: str
    redis: str


class LedgerVerifyResponse(BaseModel):
    total_debits: int
    total_credits: int
    balanced: bool
    unbalanced_payment_ids: list[str]
