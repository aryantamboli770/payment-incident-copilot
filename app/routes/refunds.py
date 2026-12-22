from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from app.routes.payments import get_payment_service
from app.schemas import RefundCreateRequest, RefundResponse
from app.services.payment_service import PaymentService

router = APIRouter(prefix="/payments", tags=["refunds"])


@router.post("/{payment_id}/refunds", response_model=RefundResponse, status_code=status.HTTP_201_CREATED)
async def create_refund(
    payment_id: UUID,
    request: Request,
    payload: RefundCreateRequest,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=255),
    service: PaymentService = Depends(get_payment_service),
) -> JSONResponse:
    """Create a full or partial refund for a captured payment."""
    clean_key = idempotency_key.strip()
    if not clean_key:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Idempotency-Key header must not be blank",
        )

    request.state.payment_id = str(payment_id)
    result = await service.create_refund(
        payment_id=payment_id,
        idempotency_key=clean_key,
        request=payload,
    )
    headers = {"Idempotent-Replay": "true"} if result.idempotent_replay else {}
    return JSONResponse(status_code=result.status_code, content=result.body, headers=headers)
