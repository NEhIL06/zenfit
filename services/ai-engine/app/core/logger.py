"""Structured logging for ZenFit AI Engine and Worker.
Outputs formatted logs (JSON in production or LOG_FORMAT=json) with request/job correlation context.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import logging
import os
import sys
import json
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, Optional

_request_id_ctx: ContextVar[str] = ContextVar("request_id", default="")
_user_id_ctx: ContextVar[str] = ContextVar("user_id", default="")
_job_id_ctx: ContextVar[str] = ContextVar("job_id", default="")
_service_name_ctx: ContextVar[str] = ContextVar("service_name", default="ai-engine")


@contextmanager
def log_context(
    *,
    request_id: Optional[str] = None,
    user_id: Optional[str] = None,
    job_id: Optional[str] = None,
    service_name: Optional[str] = None,
) -> Iterator[None]:
    """Binds correlation metadata to the current async/thread execution context."""
    tokens = []
    if request_id is not None:
        tokens.append((_request_id_ctx, _request_id_ctx.set(request_id)))
    if user_id is not None:
        tokens.append((_user_id_ctx, _user_id_ctx.set(user_id)))
    if job_id is not None:
        tokens.append((_job_id_ctx, _job_id_ctx.set(job_id)))
    if service_name is not None:
        tokens.append((_service_name_ctx, _service_name_ctx.set(service_name)))
    try:
        yield
    finally:
        for var, token in reversed(tokens):
            var.reset(token)


class ContextFilter(logging.Filter):
    """Injects correlation ContextVars onto every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", ""):
            record.request_id = _request_id_ctx.get("")
        if not getattr(record, "user_id", ""):
            record.user_id = _user_id_ctx.get("")
        if not getattr(record, "job_id", ""):
            record.job_id = _job_id_ctx.get("")
        if not getattr(record, "service", ""):
            record.service = _service_name_ctx.get("ai-engine")
        return True


class JSONFormatter(logging.Formatter):
    """Formats log records as JSON lines for production log aggregators."""

    def format(self, record: logging.LogRecord) -> str:
        log_entry: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service", "ai-engine"),
            "logger": record.name,
            "message": record.getMessage(),
            "file": f"{record.filename}:{record.lineno}",
        }
        for field in ("request_id", "user_id", "job_id", "method", "path", "status", "duration_ms"):
            val = getattr(record, field, None)
            if val is not None and val != "":
                log_entry[field] = val
        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(log_entry)


def _should_use_json(explicit: Optional[bool] = None) -> bool:
    if explicit is not None:
        return explicit
    fmt = os.getenv("LOG_FORMAT", "auto").strip().lower()
    if fmt == "json":
        return True
    if fmt == "text":
        return False
    env = (os.getenv("ENVIRONMENT") or os.getenv("NODE_ENV") or "development").strip().lower()
    return env == "production"


def configure_logging(
    *,
    service_name: str = "ai-engine",
    level: str = "INFO",
    json_format: Optional[bool] = None,
) -> logging.Logger:
    """Reconfigures the shared logger handler/formatter and default service name."""
    _service_name_ctx.set(service_name)
    log = logging.getLogger("ai-engine")
    log.setLevel(getattr(logging, level.upper(), logging.INFO))

    use_json = _should_use_json(json_format)
    handler = logging.StreamHandler(sys.stdout)
    if use_json:
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter(
                "[%(asctime)s] [%(levelname)s] [%(service)s] [req=%(request_id)s] %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )

    log.handlers.clear()
    log.filters.clear()
    log.addFilter(ContextFilter())
    log.addHandler(handler)
    log.propagate = False
    return log


def setup_logger(name: str = "ai-engine", level: str = "INFO", json_format: Optional[bool] = None) -> logging.Logger:
    """Configures and returns a logger instance."""
    log = logging.getLogger(name)
    log.setLevel(getattr(logging, level.upper(), logging.INFO))

    if not log.handlers:
        configure_logging(service_name=name, level=level, json_format=json_format)

    return log


logger = setup_logger()
