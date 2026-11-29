"""خواندن و اعتبارسنجی ساختار تنظیمات."""

import ipaddress
import math
import os
import re
import tomllib
from copy import deepcopy

from .errors import ConfigError
from .models import (
    ApplicationConfig, ConnectConfig, Endpoint, LimitsConfig, LoggingConfig,
    ProfileConfig, ProxyConfig, RouteConfig, RouteMatch, RouteRewrite, TimeoutConfig,
)


_ROOT_KEYS = frozenset(
    {"application", "server", "upstream", "timeouts", "limits", "connect", "logging", "profiles"}
)

_CORE_SECTIONS = (
    ("application", (("active_profiles", list, str), ("max_connections", int, None))),
    ("server", (("host", str, None), ("port", int, None))),
    ("upstream", (("host", str, None), ("port", int, None))),
    ("timeouts", (
        ("client_read_seconds", (int, float), None),
        ("upstream_connect_seconds", (int, float), None),
        ("upstream_io_seconds", (int, float), None),
        ("tunnel_idle_seconds", (int, float), None),
    )),
    ("limits", (("max_header_bytes", int, None), ("max_header_count", int, None),
                ("stream_buffer_bytes", int, None))),
    ("connect", (("allowed_ports", list, int),)),
    ("logging", (("level", str, None), ("format", str, None),
                 ("redact_headers", list, str))),
)


def _read_toml(path: str | os.PathLike[str]) -> dict:
    try:
        with open(path, "rb") as file:
            return tomllib.load(file)
    except FileNotFoundError as exc:
        raise ConfigError(f"فایل تنظیمات پیدا نشد: {path}") from exc
    except PermissionError as exc:
        raise ConfigError(f"دسترسی به فایل تنظیمات ممکن نیست: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"خواندن فایل تنظیمات ممکن نیست: {path}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"محتوای فایل تنظیمات TOML یا UTF-8 معتبر نیست: {path}") from exc


def _require_table(value: object, path: str) -> dict:
    if not isinstance(value, dict):
        raise ConfigError(f"{path}: جدول TOML لازم است")
    return value


def _validate_keys(table: dict, allowed: frozenset[str], path: str) -> None:
    unknown = table.keys() - allowed
    if unknown:
        raise ConfigError(f"{path}: کلید ناشناخته {sorted(unknown)[0]!r}")


def _require_type(value: object, expected: type | tuple[type, ...], path: str) -> None:
    expected_types = expected if isinstance(expected, tuple) else (expected,)
    if type(value) not in expected_types:
        names = " یا ".join(item.__name__ for item in expected_types)
        raise ConfigError(f"{path}: نوع {names} لازم است")


def _validate_core_sections(root: dict) -> None:
    if "application" not in root:
        raise ConfigError("application: بخش الزامی وجود ندارد")
    for section, fields in _CORE_SECTIONS:
        if section not in root:
            continue
        table = _require_table(root[section], section)
        _validate_keys(table, frozenset(field[0] for field in fields), section)
        if section == "application" and "active_profiles" not in table:
            raise ConfigError("application.active_profiles: فیلد الزامی وجود ندارد")
        for name, expected, item_type in fields:
            if name not in table:
                continue
            value = table[name]
            path = f"{section}.{name}"
            _require_type(value, expected, path)
            if item_type is not None:
                for index, item in enumerate(value):
                    _require_type(item, item_type, f"{path}[{index}]")


def _validate_route_part(value: object, path: str, fields: tuple[str, ...]) -> None:
    table = _require_table(value, path)
    _validate_keys(table, frozenset(fields), path)
    for name in fields:
        if name in table:
            _require_type(table[name], str, f"{path}.{name}")


def _validate_route(value: object, path: str) -> None:
    route = _require_table(value, path)
    _validate_keys(route, frozenset(("priority", "match", "rewrite")), path)
    if "priority" in route:
        _require_type(route["priority"], int, f"{path}.priority")
    if "match" in route:
        _validate_route_part(route["match"], f"{path}.match", ("host", "path_prefix"))
    if "rewrite" in route:
        _validate_route_part(route["rewrite"], f"{path}.rewrite", ("scheme", "host", "path_prefix"))


def _validate_profiles(root: dict) -> None:
    if "profiles" not in root:
        return
    profiles = _require_table(root["profiles"], "profiles")
    for name, value in profiles.items():
        path = f"profiles.{name}"
        profile = _require_table(value, path)
        _validate_keys(profile, frozenset(("enabled", "routes")), path)
        if "enabled" in profile:
            _require_type(profile["enabled"], bool, f"{path}.enabled")
        if "routes" in profile:
            routes = profile["routes"]
            _require_type(routes, list, f"{path}.routes")
            for index, route in enumerate(routes):
                _validate_route(route, f"{path}.routes[{index}]")


def _apply_defaults(root: dict) -> dict:
    result = deepcopy(root)
    defaults = {
        "application": {"max_connections": 100},
        "server": {"host": "127.0.0.1", "port": 18081},
        "upstream": {"host": "127.0.0.1", "port": 18080},
        "timeouts": {
            "client_read_seconds": 90.0,
            "upstream_connect_seconds": 20.0,
            "upstream_io_seconds": 90.0,
            "tunnel_idle_seconds": 300.0,
        },
        "limits": {"max_header_bytes": 65536, "max_header_count": 100, "stream_buffer_bytes": 65536},
        "connect": {"allowed_ports": [443]},
        "logging": {
            "level": "INFO",
            "format": "json",
            "redact_headers": ["authorization", "proxy-authorization", "cookie", "set-cookie"],
        },
    }
    for section, fields in defaults.items():
        table = result.setdefault(section, {})
        for name, value in fields.items():
            table.setdefault(name, value)
    profiles = result.setdefault("profiles", {})
    for profile in profiles.values():
        profile.setdefault("enabled", True)
        for route in profile.setdefault("routes", []):
            route.setdefault("priority", 0)
            if "match" in route:
                route["match"].setdefault("path_prefix", None)
            if "rewrite" in route:
                for name in ("scheme", "host", "path_prefix"):
                    route["rewrite"].setdefault(name, None)
    return result


def _normalize_endpoint_host(host: str, path: str) -> str:
    if not host or not host.isascii() or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in host):
        raise ConfigError(f"{path}: host معتبر لازم است")
    if any(char in host for char in "[]/%?#@\\"):
        raise ConfigError(f"{path}: host معتبر لازم است")
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if ":" in host or all(char in "0123456789." for char in host):
        raise ConfigError(f"{path}: host معتبر لازم است")
    hostname = host.lower()
    bare = hostname[:-1] if hostname.endswith(".") else hostname
    labels = bare.split(".")
    if len(bare) > 253 or any(
        not label or len(label) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
        for label in labels
    ):
        raise ConfigError(f"{path}: hostname معتبر لازم است")
    return hostname


def _validate_port(port: int, path: str) -> None:
    if not 1 <= port <= 65535:
        raise ConfigError(f"{path}: پورت باید بین 1 و 65535 باشد")


def _validate_core_semantics(config: dict) -> None:
    application = config["application"]
    seen_profiles = set()
    for index, name in enumerate(application["active_profiles"]):
        path = f"application.active_profiles[{index}]"
        if not name.strip():
            raise ConfigError(f"{path}: نام غیرخالی لازم است")
        if name in seen_profiles:
            raise ConfigError(f"{path}: نام تکراری مجاز نیست")
        seen_profiles.add(name)
    if application["max_connections"] <= 0:
        raise ConfigError("application.max_connections: عدد مثبت لازم است")

    for section in ("server", "upstream"):
        endpoint = config[section]
        endpoint["host"] = _normalize_endpoint_host(endpoint["host"], f"{section}.host")
        _validate_port(endpoint["port"], f"{section}.port")

    for name in ("client_read_seconds", "upstream_connect_seconds", "upstream_io_seconds", "tunnel_idle_seconds"):
        value = config["timeouts"][name]
        try:
            normalized = float(value)
        except OverflowError as exc:
            raise ConfigError(f"timeouts.{name}: عدد متناهی و مثبت لازم است") from exc
        if not math.isfinite(normalized) or normalized <= 0:
            raise ConfigError(f"timeouts.{name}: عدد متناهی و مثبت لازم است")
        config["timeouts"][name] = normalized

    for name in ("max_header_bytes", "max_header_count", "stream_buffer_bytes"):
        if config["limits"][name] <= 0:
            raise ConfigError(f"limits.{name}: عدد مثبت لازم است")

    seen_ports = set()
    for index, port in enumerate(config["connect"]["allowed_ports"]):
        path = f"connect.allowed_ports[{index}]"
        _validate_port(port, path)
        if port in seen_ports:
            raise ConfigError(f"{path}: پورت تکراری مجاز نیست")
        seen_ports.add(port)

    logging = config["logging"]
    level = logging["level"].upper()
    if level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
        raise ConfigError("logging.level: سطح نامعتبر است")
    logging["level"] = level
    format_name = logging["format"].lower()
    if format_name != "json":
        raise ConfigError("logging.format: قالب نامعتبر است")
    logging["format"] = format_name
    seen_headers = set()
    for index, header in enumerate(logging["redact_headers"]):
        path = f"logging.redact_headers[{index}]"
        if not re.fullmatch(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+", header, flags=re.ASCII):
            raise ConfigError(f"{path}: نام header معتبر لازم است")
        normalized = header.lower()
        if normalized in seen_headers:
            raise ConfigError(f"{path}: نام header تکراری مجاز نیست")
        seen_headers.add(normalized)
        logging["redact_headers"][index] = normalized


def _normalize_route_host(host: str, path: str) -> str:
    hostname = _normalize_endpoint_host(host, path)
    try:
        ipaddress.ip_address(hostname.rstrip("."))
    except ValueError:
        return hostname
    raise ConfigError(f"{path}: hostname لازم است؛ IP مجاز نیست")


def _validate_path_prefix(prefix: str, path: str) -> None:
    if not re.fullmatch(r"/(?:[A-Za-z0-9\-._~!$&'()*+,;=:@/]|%[0-9A-Fa-f]{2})*", prefix):
        raise ConfigError(f"{path}: prefix مسیر URL معتبر لازم است")


def _validate_route_semantics(route: dict, path: str) -> None:
    _require_type(route["priority"], int, f"{path}.priority")
    if "match" not in route:
        raise ConfigError(f"{path}.match: بخش الزامی وجود ندارد")
    match = route["match"]
    if "host" not in match:
        raise ConfigError(f"{path}.match.host: فیلد الزامی وجود ندارد")
    match["host"] = _normalize_route_host(match["host"], f"{path}.match.host")
    match_prefix = match["path_prefix"]
    if match_prefix is not None:
        _validate_path_prefix(match_prefix, f"{path}.match.path_prefix")

    if "rewrite" not in route:
        raise ConfigError(f"{path}.rewrite: بخش الزامی وجود ندارد")
    rewrite = route["rewrite"]
    if all(rewrite[name] is None for name in ("scheme", "host", "path_prefix")):
        raise ConfigError(f"{path}.rewrite: حداقل یک فیلد لازم است")
    if rewrite["scheme"] is not None and rewrite["scheme"] != "http":
        raise ConfigError(f"{path}.rewrite.scheme: فقط http مجاز است")
    if rewrite["host"] is not None:
        rewrite["host"] = _normalize_route_host(rewrite["host"], f"{path}.rewrite.host")
    rewrite_prefix = rewrite["path_prefix"]
    if rewrite_prefix is not None:
        _validate_path_prefix(rewrite_prefix, f"{path}.rewrite.path_prefix")
        if match_prefix is None:
            raise ConfigError(f"{path}.rewrite.path_prefix: match.path_prefix لازم است")


def _validate_profiles_semantics(config: dict) -> None:
    profiles = config["profiles"]
    for index, name in enumerate(config["application"]["active_profiles"]):
        path = f"application.active_profiles[{index}]"
        if name not in profiles:
            raise ConfigError(f"{path}: پروفایل تعریف نشده است")
        if not profiles[name]["enabled"]:
            raise ConfigError(f"{path}: پروفایل غیرفعال است")
    for name, profile in profiles.items():
        path = f"profiles.{name}"
        if not name.strip():
            raise ConfigError(f"{path}: نام غیرخالی لازم است")
        _require_type(profile["enabled"], bool, f"{path}.enabled")
        _require_type(profile["routes"], list, f"{path}.routes")
        for index, route in enumerate(profile["routes"]):
            _validate_route_semantics(route, f"{path}.routes[{index}]")


def _build_config(config: dict) -> ProxyConfig:
    application = config["application"]
    timeouts = config["timeouts"]
    limits = config["limits"]
    logging = config["logging"]
    profiles = tuple(
        ProfileConfig(
            name=name,
            enabled=profile["enabled"],
            routes=tuple(
                RouteConfig(
                    priority=route["priority"],
                    match=RouteMatch(host=route["match"]["host"], path_prefix=route["match"]["path_prefix"]),
                    rewrite=RouteRewrite(
                        scheme=route["rewrite"]["scheme"],
                        host=route["rewrite"]["host"],
                        path_prefix=route["rewrite"]["path_prefix"],
                    ),
                )
                for route in profile["routes"]
            ),
        )
        for name, profile in config["profiles"].items()
    )
    return ProxyConfig(
        application=ApplicationConfig(
            active_profiles=tuple(application["active_profiles"]),
            max_connections=application["max_connections"],
        ),
        server=Endpoint(host=config["server"]["host"], port=config["server"]["port"]),
        upstream=Endpoint(host=config["upstream"]["host"], port=config["upstream"]["port"]),
        timeouts=TimeoutConfig(
            client_read_seconds=timeouts["client_read_seconds"],
            upstream_connect_seconds=timeouts["upstream_connect_seconds"],
            upstream_io_seconds=timeouts["upstream_io_seconds"],
            tunnel_idle_seconds=timeouts["tunnel_idle_seconds"],
        ),
        limits=LimitsConfig(
            max_header_bytes=limits["max_header_bytes"],
            max_header_count=limits["max_header_count"],
            stream_buffer_bytes=limits["stream_buffer_bytes"],
        ),
        connect=ConnectConfig(allowed_ports=tuple(config["connect"]["allowed_ports"])),
        logging=LoggingConfig(
            level=logging["level"], format=logging["format"],
            redact_headers=tuple(logging["redact_headers"]),
        ),
        profiles=profiles,
    )


def load_config(path: str | os.PathLike[str]) -> ProxyConfig:
    """تنظیمات را خوانده، اعتبارسنجی کرده و به مدل تغییرناپذیر تبدیل می‌کند."""
    root = _require_table(_read_toml(path), "root")
    _validate_keys(root, _ROOT_KEYS, "root")
    _validate_core_sections(root)
    _validate_profiles(root)
    config = _apply_defaults(root)
    _validate_core_semantics(config)
    _validate_profiles_semantics(config)
    return _build_config(config)
