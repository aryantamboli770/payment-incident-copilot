import hashlib
import json
import logging
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import redis.asyncio as redis
from redis.exceptions import RedisError

from app.logging_config import log_event
from app.metrics import (
    IDEMPOTENCY_CONFLICTS_TOTAL,
    IDEMPOTENCY_REPLAYS_TOTAL,
    REDIS_ERRORS_TOTAL,
    record_redis_fallback,
)

logger = logging.getLogger("payment_copilot.idempotency")

_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


class IdempotencyMismatchError(Exception):
    """Raised when an Idempotency-Key is reused with a different request payload."""


class IdempotencyConflictError(Exception):
    """Raised when an identical Idempotency-Key request is currently in flight."""


@dataclass(frozen=True, slots=True)
class CachedIdempotentResponse:
    request_hash: str
    status_code: int
    body: dict[str, Any]


def compute_request_hash(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class IdempotencyService:
    """Redis-backed fast-path idempotency lock and response cache."""

    def __init__(
        self,
        redis_client: redis.Redis,
        *,
        ttl_seconds: int = 86400,
        lock_ttl_seconds: int = 30,
    ) -> None:
        self.redis = redis_client
        self.ttl_seconds = ttl_seconds
        self.lock_ttl_seconds = lock_ttl_seconds

    @staticmethod
    def _resp_key(scope: str, key: str) -> str:
        return f"idemp:resp:{scope}:{key}"

    @staticmethod
    def _lock_key(scope: str, key: str) -> str:
        return f"idemp:lock:{scope}:{key}"

    async def get_cached_response(
        self,
        *,
        scope: str,
        key: str,
        request_hash: str,
    ) -> CachedIdempotentResponse | None:
        try:
            raw = await self.redis.get(self._resp_key(scope, key))
        except RedisError as exc:
            REDIS_ERRORS_TOTAL.inc()
            record_redis_fallback("idempotency_lookup")
            log_event(
                logger,
                logging.WARNING,
                "redis_unavailable_fallback",
                "Redis unavailable during idempotency cache lookup; falling back to Postgres",
                scope=scope,
                error=type(exc).__name__,
            )
            return None

        if raw is None:
            return None

        data = json.loads(raw)
        cached = CachedIdempotentResponse(
            request_hash=data["request_hash"],
            status_code=int(data["status_code"]),
            body=data["body"],
        )
        if cached.request_hash != request_hash:
            IDEMPOTENCY_CONFLICTS_TOTAL.labels(type="payload_mismatch").inc()
            log_event(
                logger,
                logging.WARNING,
                "idempotency_payload_mismatch",
                "Idempotency-Key reused with a different request payload",
                scope=scope,
            )
            raise IdempotencyMismatchError("Idempotency-Key reused with a different request payload")

        IDEMPOTENCY_REPLAYS_TOTAL.inc()
        log_event(
            logger,
            logging.INFO,
            "idempotency_replay",
            "Serving cached idempotent response from Redis",
            scope=scope,
            source="redis",
        )
        return cached

    async def acquire_lock(
        self,
        *,
        scope: str,
        key: str,
        request_hash: str,
    ) -> tuple[str | None, CachedIdempotentResponse | None]:
        """Acquire an in-flight lock in Redis.

        Returns (lock_token, None) when lock is acquired, (None, None) if Redis is unavailable,
        or (None, cached_response) if the response became available while contending on the lock.
        Raises IdempotencyConflictError if another request is still in flight.
        """
        token = str(uuid4())
        lock_key = self._lock_key(scope, key)
        try:
            acquired = await self.redis.set(lock_key, token, nx=True, ex=self.lock_ttl_seconds)
        except RedisError as exc:
            REDIS_ERRORS_TOTAL.inc()
            record_redis_fallback("idempotency_lock")
            log_event(
                logger,
                logging.WARNING,
                "redis_unavailable_fallback",
                "Redis unavailable during idempotency lock acquire; falling back to Postgres",
                scope=scope,
                error=type(exc).__name__,
            )
            return None, None

        if acquired:
            return token, None

        # Re-check cache in case the first request finished just before lock check.
        cached = await self.get_cached_response(scope=scope, key=key, request_hash=request_hash)
        if cached is not None:
            return None, cached

        IDEMPOTENCY_CONFLICTS_TOTAL.labels(type="in_flight").inc()
        log_event(
            logger,
            logging.WARNING,
            "idempotency_conflict",
            "Concurrent request with same Idempotency-Key is still in flight",
            scope=scope,
        )
        raise IdempotencyConflictError("A request with this Idempotency-Key is currently in progress")

    async def save_response(
        self,
        *,
        scope: str,
        key: str,
        request_hash: str,
        status_code: int,
        body: dict[str, Any],
    ) -> None:
        payload = json.dumps(
            {
                "request_hash": request_hash,
                "status_code": status_code,
                "body": body,
            },
            default=str,
        )
        try:
            await self.redis.set(self._resp_key(scope, key), payload, ex=self.ttl_seconds)
        except RedisError as exc:
            REDIS_ERRORS_TOTAL.inc()
            record_redis_fallback("idempotency_write")
            log_event(
                logger,
                logging.WARNING,
                "redis_unavailable_fallback",
                "Redis unavailable during idempotency cache write",
                scope=scope,
                error=type(exc).__name__,
            )

    async def release_lock(self, *, scope: str, key: str, token: str | None) -> None:
        if token is None:
            return
        try:
            await self.redis.eval(_RELEASE_LOCK_LUA, 1, self._lock_key(scope, key), token)
        except RedisError as exc:
            REDIS_ERRORS_TOTAL.inc()
            log_event(
                logger,
                logging.WARNING,
                "redis_unavailable_fallback",
                "Redis unavailable during idempotency lock release",
                scope=scope,
                error=type(exc).__name__,
            )
