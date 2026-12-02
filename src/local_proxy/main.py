"""CLI entry point for loading and running local proxy instances."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from .config import load_config
from .errors import ConfigError
from .instance_registry import (
    discover_instance_registry,
    resolve_instance_path,
    validate_instance_name,
)
from .logging_config import configure_logging
from .server import ProxyServer


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="local-proxy", description="Local HTTP proxy")
    parser.add_argument("--config", default="config.toml", help="TOML configuration path")
    commands = parser.add_subparsers(dest="command")

    run_parser = commands.add_parser("run", help="run a named proxy instance")
    run_parser.add_argument("name", help="proxy instance name")

    validate_parser = commands.add_parser("validate", help="validate a named instance configuration")
    validate_parser.add_argument("name", help="proxy instance name")

    commands.add_parser("list", help="list available proxy instances")
    return parser


def _load_or_exit(parser: argparse.ArgumentParser, path: str | Path):
    try:
        return load_config(path)
    except ConfigError as exc:
        parser.exit(2, f"local-proxy: configuration error: {exc}\n")


def _registry_error(parser: argparse.ArgumentParser, exc: ValueError) -> None:
    message = str(exc)
    if message == "invalid proxy instance name":
        parser.exit(2, f"local-proxy: invalid instance name: {message}\n")
    if "LOCAL_PROXY_CONFIG_DIR" in message or "configuration directory" in message:
        parser.exit(2, f"local-proxy: configuration directory error: {message}\n")
    parser.exit(2, f"local-proxy: registry error: {message}\n")


def _resolve_or_exit(parser: argparse.ArgumentParser, name: str) -> Path:
    try:
        return resolve_instance_path(name)
    except ValueError as exc:
        _registry_error(parser, exc)
    except FileNotFoundError:
        parser.exit(2, f"local-proxy: instance configuration not found: {name}\n")


def _run_config(config) -> int:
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


def _list_instances(parser: argparse.ArgumentParser) -> int:
    try:
        registry = discover_instance_registry()
    except ValueError as exc:
        _registry_error(parser, exc)
    paths = registry.non_conflicting_paths
    conflicts = registry.conflicting_groups
    if not paths:
        if not conflicts:
            print("Available Proxy Instances\n\nNo proxy instance configuration files found.")
            return 0

    rows: list[tuple[str, str]] = []
    for path in paths:
        name = path.stem
        try:
            validate_instance_name(name)
        except ValueError as exc:
            rows.append((name, f"Invalid: {exc}"))
            continue
        try:
            load_config(path)
        except (ConfigError, OSError) as exc:
            rows.append((name, f"Invalid: {exc}"))
        else:
            rows.append((name, "Valid"))

    width = max([len("NAME"), *(len(name) for name, _ in rows)])
    print("Available Proxy Instances\n")
    print(f"{'NAME':<{width}}  STATUS")
    for name, status in rows:
        print(f"{name:<{width}}  {status}")
    if conflicts:
        print("\nConflicts")
        for group in conflicts:
            filenames = ", ".join(path.name for path in group)
            print(f"{filenames}  Conflict: duplicate logical instance name")
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Run the legacy config path or a named proxy instance command."""
    parser = _argument_parser()
    arguments = parser.parse_args(argv)

    if arguments.command == "list":
        return _list_instances(parser)

    if arguments.command == "validate":
        path = _resolve_or_exit(parser, arguments.name)
        _load_or_exit(parser, path)
        print(f"Valid: {arguments.name}")
        return 0

    if arguments.command == "run":
        path = _resolve_or_exit(parser, arguments.name)
        return _run_config(_load_or_exit(parser, path))

    return _run_config(_load_or_exit(parser, arguments.config))


if __name__ == "__main__":
    raise SystemExit(main())
