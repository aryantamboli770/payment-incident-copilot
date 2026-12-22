import redis.asyncio as redis

from app.config import get_settings

settings = get_settings()

redis_client: redis.Redis = redis.from_url(
    settings.redis_url,
    decode_responses=True,
    socket_connect_timeout=1.5,
    socket_timeout=1.5,
)


def get_redis() -> redis.Redis:
    """Return the shared async Redis/Valkey client."""
    return redis_client


async def check_redis() -> bool:
    """Return True if Redis/Valkey responds to PING."""
    try:
        return bool(await redis_client.ping())
    except Exception:
        return False
