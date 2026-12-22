from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "payment-copilot"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://payment_user:payment_pass@postgres:5432/payment_copilot"
    db_pool_size: int = 20
    db_max_overflow: int = 10
    db_pool_timeout: int = 30
    redis_url: str = "redis://valkey:6379/0"

    idempotency_ttl_seconds: int = 86400
    idempotency_lock_ttl_seconds: int = 30
    rate_limit_requests_per_minute: int = 100
    rate_limit_window_seconds: int = 60

    gateway_latency_ms: int = 20
    gateway_timeout_ms: int = 250
    gateway_api_key: str = ""
    gateway_expected_api_key: str = ""

    request_audit_cache_bytes: int = 0


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
