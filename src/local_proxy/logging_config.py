"""راه‌اندازی logging ساختاریافته با خروجی JSON و پالایش داده‌های حساس."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Iterable

from .models import LoggingConfig


_EVENT_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}\Z", re.ASCII)
_FIELD_ALLOWLIST = frozenset({
    "request_id", "status", "stage", "profile_name", "route_index", "upstream_status",
    "request_bytes", "response_bytes", "duration_seconds", "error_type", "reason",
    "host", "port", "active_profiles", "max_connections", "profile_count",
    "failure_code", "method", "http_version", "target_kind", "host_count",
    "host_port_present", "connect_authority_port_present", "authority_comparison",
})


def _safe_headers(headers: object, redacted: frozenset[str]) -> list[dict[str, str]] | None:
    if not isinstance(headers, (tuple, list)):
        return None
    result: list[dict[str, str]] = []
    for item in headers:
        if not isinstance(item, (tuple, list)) or len(item) != 2:
            return None
        name, value = item
        if not isinstance(name, str):
            return None
        result.append({
            "name": name,
            "value": "[REDACTED]" if name.lower() in redacted else str(value),
        })
    return result


class JsonFormatter(logging.Formatter):
    """فقط event و فیلدهای صریحاً مجاز را به JSON تبدیل می‌کند."""

    def __init__(self, redact_headers: Iterable[str] = ()) -> None:
        super().__init__()
        self._redacted_headers = frozenset(name.lower() for name in redact_headers)

    def format(self, record: logging.LogRecord) -> str:
        message = record.msg if isinstance(record.msg, str) and not record.args else ""
        event = message if _EVENT_RE.fullmatch(message) else "application_event"
        payload: dict[str, object] = {
            "timestamp": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "event": event,
        }
        for name in _FIELD_ALLOWLIST:
            value = getattr(record, name, None)
            if isinstance(value, (str, int, float, bool)) or value is None:
                if value is not None:
                    payload[name] = value
        if hasattr(record, "headers"):
            safe = _safe_headers(record.headers, self._redacted_headers)
            if safe is not None:
                payload["headers"] = safe
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(config: LoggingConfig) -> logging.Logger:
    """logger برنامه را با قالب JSON و پالایش headerهای تنظیم‌شده آماده می‌کند."""
    logger = logging.getLogger("local_proxy")
    logger.handlers.clear()
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter(config.redact_headers))
    logger.addHandler(handler)
    logger.setLevel(getattr(logging, config.level))
    logger.propagate = False
    return logger
