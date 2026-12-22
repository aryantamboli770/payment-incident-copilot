from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "payment-copilot"
    log_level: str = "INFO"

    database_url: str = "postgresql+asyncpg://payment_user:payment_pass@postgres:5432/payment_copilot"
    redis_url: str = "redis://valkey:6379/0"

    idempotency_ttl_seconds: int = 86400
    idempotency_lock_ttl_seconds: int = 30
    rate_limit_requests_per_minute: int = 100
    rate_limit_window_seconds: int = 60

    gateway_latency_ms: int = 20
    gateway_timeout_ms: int = 250


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
