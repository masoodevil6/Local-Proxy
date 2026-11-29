"""آزمون‌های JSON logging و حذف داده‌های حساس."""

import io
import json
import logging
import unittest
from pathlib import Path
from unittest.mock import patch

from local_proxy.config import load_config
from local_proxy.logging_config import JsonFormatter, configure_logging


class LoggingConfigTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    def test_json_event_redacts_configured_headers_and_omits_sensitive_fields(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(JsonFormatter(self.config.logging.redact_headers))
        logger = logging.Logger(f"json-test-{id(self)}")
        logger.addHandler(handler)
        logger.info(
            "request_started",
            extra={
                "request_id": "abc123",
                "headers": (("Authorization", "secret-token"), ("X-Trace", "safe-value"),
                            ("Cookie", "session-secret")),
                "query": "token=hidden",
                "body": "private-body",
                "url": "http://example.test/?token=hidden",
            },
        )
        record = json.loads(stream.getvalue())
        self.assertEqual(record["event"], "request_started")
        self.assertEqual(record["request_id"], "abc123")
        self.assertEqual(record["headers"][0]["value"], "[REDACTED]")
        self.assertEqual(record["headers"][1]["value"], "safe-value")
        self.assertEqual(record["headers"][2]["value"], "[REDACTED]")
        serialized = stream.getvalue()
        for secret in ("secret-token", "session-secret", "token=hidden", "private-body", "example.test"):
            self.assertNotIn(secret, serialized)

    def test_formatted_or_exception_messages_do_not_leak_arbitrary_text(self):
        formatter = JsonFormatter()
        formatted = logging.LogRecord("test", logging.ERROR, "x.py", 1,
                                      "failed for %s", ("http://secret.test/?q=token",), None)
        record = json.loads(formatter.format(formatted))
        self.assertEqual(record["event"], "application_event")
        self.assertNotIn("secret.test", json.dumps(record))

    def test_configure_logging_sets_json_handler_and_level(self):
        stream = io.StringIO()
        real_stream_handler = logging.StreamHandler
        with patch("local_proxy.logging_config.logging.StreamHandler",
                   side_effect=lambda *args, **kwargs: real_stream_handler(stream)):
            logger = configure_logging(self.config.logging)
        self.assertEqual(logger.level, logging.INFO)
        logger.warning("server_stopped", extra={"request_id": "r-1"})
        output = json.loads(stream.getvalue())
        self.assertEqual(output["level"], "WARNING")
        self.assertEqual(output["event"], "server_stopped")
        self.assertEqual(output["request_id"], "r-1")
        logger.handlers.clear()


if __name__ == "__main__":
    unittest.main()
