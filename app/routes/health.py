from fastapi import APIRouter, Response, status

from app.db import check_postgres
from app.redis_client import check_redis
from app.schemas import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/health", response_model=HealthResponse)
async def health_check(response: Response) -> HealthResponse:
    """Check Postgres and Redis/Valkey readiness; return 503 if either is down."""
    pg_ok = await check_postgres()
    redis_ok = await check_redis()

    all_ok = pg_ok and redis_ok
    if not all_ok:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return HealthResponse(
        status="ok" if all_ok else "degraded",
        postgres="up" if pg_ok else "down",
        redis="up" if redis_ok else "down",
    )
