"""نقطهٔ ورود CLI برای بارگذاری تنظیمات و اجرای Local Proxy."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from .config import load_config
from .errors import ConfigError
from .logging_config import configure_logging
from .server import ProxyServer


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local-proxy", description="Local HTTP proxy")
    parser.add_argument("--config", default="config.toml", help="مسیر فایل TOML تنظیمات")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """برنامه را با فایل TOML مشخص‌شده اجرا می‌کند."""
    parser = _argument_parser()
    arguments = parser.parse_args(argv)
    try:
        config = load_config(arguments.config)
    except ConfigError as exc:
        parser.exit(2, f"local-proxy: خطای تنظیمات: {exc}\n")

    logger = configure_logging(config.logging)
    server: ProxyServer | None = None
    exit_code = 0
    try:
        server = ProxyServer(config, logger)
        address = server.address
        logger.info("server_started", extra={"host": config.server.host, "port": address[1],
                                             "max_connections": config.application.max_connections})
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("shutdown_requested")
    except Exception as exc:
        logger.error("server_failed", extra={"error_type": type(exc).__name__})
        exit_code = 1
    finally:
        if server is not None:
            server.shutdown()
            logger.info("server_stopped")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
