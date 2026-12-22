import logging
import time

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.logging_config import log_event
from app.metrics import RATE_LIMITED_TOTAL, REDIS_ERRORS_TOTAL, record_redis_fallback

logger = logging.getLogger("payment_copilot.rate_limit")


class RateLimitExceededError(Exception):
    """Raised when a merchant exceeds the fixed-window request quota."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"Rate limit exceeded; retry after {retry_after} seconds")


class FixedWindowRateLimiter:
    """Fixed-window per-merchant rate limiter backed by Redis/Valkey."""

    def __init__(
        self,
        redis_client: redis.Redis,
        *,
        limit: int = 100,
        window_seconds: int = 60,
    ) -> None:
        self.redis = redis_client
        self.limit = limit
        self.window_seconds = window_seconds

    async def check_and_increment(self, merchant_id: str) -> None:
        now = int(time.time())
        bucket = now // self.window_seconds
        key = f"ratelimit:{merchant_id}:{bucket}"

        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.incr(key)
                pipe.expire(key, self.window_seconds, nx=True)
                results = await pipe.execute()
            count = int(results[0])
        except RedisError as exc:
            REDIS_ERRORS_TOTAL.inc()
            record_redis_fallback("rate_limit")
            log_event(
                logger,
                logging.WARNING,
                "redis_unavailable_fallback",
                "Redis unavailable for rate limiting; failing open",
                error=type(exc).__name__,
            )
            return

        if count > self.limit:
            window_end = (bucket + 1) * self.window_seconds
            retry_after = max(1, window_end - now)
            RATE_LIMITED_TOTAL.inc()
            log_event(
                logger,
                logging.WARNING,
                "rate_limit_exceeded",
                "Merchant exceeded fixed-window rate limit",
                merchant_id=merchant_id,
                count=count,
                limit=self.limit,
                retry_after=retry_after,
            )
            raise RateLimitExceededError(retry_after=retry_after)
