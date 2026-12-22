from contextvars import ContextVar
from datetime import datetime, timezone
import json
import logging
import sys
from typing import Any

# Per-request context propagated automatically into every JSON log line.
request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
payment_id_ctx: ContextVar[str | None] = ContextVar("payment_id", default=None)
merchant_id_ctx: ContextVar[str | None] = ContextVar("merchant_id", default=None)

_STANDARD_LOG_RECORD_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class JsonLogFormatter(logging.Formatter):
    """Minimal stdlib-only formatter emitting one JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "event": getattr(record, "event", record.name),
            "message": record.getMessage(),
            "request_id": request_id_ctx.get(),
        }

        payment_id = getattr(record, "payment_id", None) or payment_id_ctx.get()
        if payment_id is not None:
            payload["payment_id"] = str(payment_id)

        merchant_id = getattr(record, "merchant_id", None) or merchant_id_ctx.get()
        if merchant_id is not None:
            payload["merchant_id"] = str(merchant_id)

        for key, value in record.__dict__.items():
            if key in _STANDARD_LOG_RECORD_ATTRS or key in ("event", "payment_id", "merchant_id"):
                continue
            if key.startswith("_"):
                continue
            # Guard against accidental logging of secrets/tokens.
            if key in ("payment_token", "token", "secret", "password", "authorization"):
                continue
            payload[key] = value

        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str, separators=(",", ":"))


def configure_logging(log_level: str = "INFO") -> None:
    """Configure root stdout logging with the structured JSON formatter."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonLogFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, log_level.upper(), logging.INFO))


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    message: str,
    **fields: Any,
) -> None:
    """Emit a structured log line with an explicit event name and extra fields."""
    extra = {"event": event, **fields}
    logger.log(level, message, extra=extra)
