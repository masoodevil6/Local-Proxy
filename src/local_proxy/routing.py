"""انتخاب route و بازنویسی URL درخواست‌های HTTP."""

import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from .models import ProxyConfig, RouteConfig


@dataclass(frozen=True, slots=True)
class RoutingResult:
    target_url: str
    profile_name: str | None
    route_index: int | None
    route: RouteConfig | None


class InvalidUrlError(ValueError):
    """URL ورودی معتبر نیست."""


def _parse_url(url: str):
    if not isinstance(url, str) or not url.isascii() or not url.startswith("http://"):
        raise InvalidUrlError("URL مطلق HTTP معتبر لازم است")
    if "#" in url or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise InvalidUrlError("URL دارای نویسه غیرمجاز است")
    if re.search(r"%(?![0-9a-fA-F]{2})", url):
        raise InvalidUrlError("percent-encoding در URL معتبر نیست")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError as exc:
        raise InvalidUrlError("authority در URL معتبر نیست") from exc
    authority = parsed.netloc
    if not authority or not hostname or "@" in authority:
        raise InvalidUrlError("authority در URL معتبر نیست")
    if port is not None and not 1 <= port <= 65535:
        raise InvalidUrlError("port در URL معتبر نیست")
    if authority.startswith("["):
        closing = authority.find("]")
        suffix = authority[closing + 1:]
        if closing < 0 or (suffix and not re.fullmatch(r":[0-9]+", suffix)):
            raise InvalidUrlError("authority در URL معتبر نیست")
        try:
            ipaddress.IPv6Address(authority[1:closing])
        except ValueError as exc:
            raise InvalidUrlError("IPv6 در URL معتبر نیست") from exc
        if "%" in authority:
            raise InvalidUrlError("IPv6 در URL معتبر نیست")
    else:
        if "[" in authority or "]" in authority or authority.count(":") > 1:
            raise InvalidUrlError("authority در URL معتبر نیست")
        if ":" in authority and not re.fullmatch(r"[0-9]+", authority.rsplit(":", 1)[1]):
            raise InvalidUrlError("port در URL معتبر نیست")
        try:
            ipaddress.IPv4Address(hostname)
        except ValueError:
            bare = hostname[:-1] if hostname.endswith(".") else hostname
            labels = bare.split(".")
            if (all(char in "0123456789." for char in hostname) or len(bare) > 253 or
                any(not label or len(label) > 63 or not re.fullmatch(
                    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label
                ) for label in labels)):
                raise InvalidUrlError("hostname در URL معتبر نیست")
    if not re.fullmatch(r"[A-Za-z0-9\-._~!$&'()*+,;=:@/%]*", parsed.path):
        raise InvalidUrlError("path در URL معتبر نیست")
    if not re.fullmatch(r"[A-Za-z0-9\-._~!$&'()*+,;=:@/%?]*", parsed.query):
        raise InvalidUrlError("query در URL معتبر نیست")
    return parsed, hostname


def route_url(config: ProxyConfig, url: str) -> RoutingResult:
    """نخستین route منطبق را انتخاب و مقصد HTTP را برمی‌گرداند."""
    parsed, hostname = _parse_url(url)
    profiles = {profile.name: profile for profile in config.profiles}
    candidates = []
    for profile_index, name in enumerate(config.application.active_profiles):
        if name not in profiles:
            raise ValueError("profile فعال در configuration تعریف نشده است")
        profile = profiles[name]
        if not profile.enabled:
            continue
        for route_index, route in enumerate(profile.routes):
            candidates.append((-route.priority, profile_index, route_index, name, route))
    candidates.sort(key=lambda item: item[:3])
    for _, _, route_index, name, route in candidates:
        if hostname != route.match.host.lower():
            continue
        prefix = route.match.path_prefix
        if prefix is not None and not parsed.path.startswith(prefix):
            continue
        authority = parsed.netloc
        if route.rewrite.host is not None and route.rewrite.host.lower() != hostname:
            authority = route.rewrite.host
        path = parsed.path
        if route.rewrite.path_prefix is not None:
            path = route.rewrite.path_prefix + path[len(prefix):]
        query = "?" + parsed.query if "?" in url else ""
        return RoutingResult(f"http://{authority}{path}{query}", name, route_index, route)
    return RoutingResult(url, None, None, None)
