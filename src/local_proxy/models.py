"""مدل‌های تغییرناپذیر تنظیمات اعتبارسنجی‌شده."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Endpoint:
    host: str
    port: int


@dataclass(frozen=True, slots=True)
class TimeoutConfig:
    client_read_seconds: float
    upstream_connect_seconds: float
    upstream_io_seconds: float
    tunnel_idle_seconds: float


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    max_header_bytes: int
    max_header_count: int
    stream_buffer_bytes: int


@dataclass(frozen=True, slots=True)
class ConnectConfig:
    allowed_ports: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    level: str
    format: str
    redact_headers: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RouteMatch:
    host: str
    path_prefix: str | None


@dataclass(frozen=True, slots=True)
class RouteRewrite:
    scheme: str | None
    host: str | None
    path_prefix: str | None


@dataclass(frozen=True, slots=True)
class RouteConfig:
    priority: int
    match: RouteMatch
    rewrite: RouteRewrite


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    name: str
    enabled: bool
    routes: tuple[RouteConfig, ...]


@dataclass(frozen=True, slots=True)
class ApplicationConfig:
    active_profiles: tuple[str, ...]
    max_connections: int


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    application: ApplicationConfig
    server: Endpoint
    upstream: Endpoint
    timeouts: TimeoutConfig
    limits: LimitsConfig
    connect: ConnectConfig
    logging: LoggingConfig
    profiles: tuple[ProfileConfig, ...]
