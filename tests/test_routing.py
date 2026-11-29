"""آزمون قرارداد routing مستقل."""

import unittest
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

from local_proxy.config import load_config
from local_proxy.models import ProfileConfig, RouteConfig, RouteMatch, RouteRewrite
from local_proxy.routing import InvalidUrlError, RoutingResult, route_url


def make_route(priority=0, host="source.example", prefix=None, target="target.example", target_prefix=None, scheme=None):
    return RouteConfig(priority, RouteMatch(host, prefix), RouteRewrite(scheme, target, target_prefix))


class RoutingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    def config(self, profiles=(), active=()):
        return replace(self.base, application=replace(self.base.application, active_profiles=tuple(active)),
                       profiles=tuple(profiles))

    def profile(self, name, *routes, enabled=True):
        return ProfileConfig(name, enabled, tuple(routes))

    def test_no_active_or_matching_route(self):
        route = make_route()
        profile = self.profile("p", route)
        url = "http://SOURCE.example:81/not-matching?"
        self.assertEqual(route_url(self.config((profile,), ()), url), RoutingResult(url, None, None, None))
        other = "http://other.example/path?x=1"
        self.assertEqual(route_url(self.config((profile,), ("p",)), other), RoutingResult(other, None, None, None))

    def test_match_priority_and_route_index(self):
        low, high, same = make_route(1, target="low.example"), make_route(9), make_route(9, target="later.example")
        profile = self.profile("p", low, high, same)
        result = route_url(self.config((profile,), ("p",)), "http://source.example/a")
        self.assertEqual(result.target_url, "http://target.example/a")
        self.assertEqual((result.profile_name, result.route_index), ("p", 1))
        self.assertIs(result.route, high)
        with self.assertRaises(FrozenInstanceError):
            result.target_url = "changed"

    def test_priority_tie_uses_active_profiles_not_definition_order(self):
        first = self.profile("first", make_route(target="first.example"))
        second = self.profile("second", make_route(target="second.example"))
        config = self.config((first, second), ("second", "first"))
        self.assertEqual(route_url(config, "http://source.example/").profile_name, "second")
        self.assertEqual(tuple(profile.name for profile in config.profiles), ("first", "second"))
        higher = replace(first, routes=(make_route(1, target="first.example"),))
        self.assertEqual(route_url(self.config((higher, second), ("second", "first")), "http://source.example/").profile_name, "first")

    def test_disabled_and_missing_profile(self):
        disabled = self.profile("disabled", make_route(100), enabled=False)
        enabled = self.profile("enabled", make_route())
        self.assertEqual(route_url(self.config((disabled, enabled), ("disabled", "enabled")), "http://source.example/").profile_name, "enabled")
        with self.assertRaises(ValueError) as caught:
            route_url(self.config((), ("missing",)), "http://source.example/")
        self.assertNotIsInstance(caught.exception, InvalidUrlError)

    def test_host_case_trailing_dot_and_raw_path(self):
        route = make_route(host="source.example.", prefix="/Case/%2F", target_prefix="/New")
        config = self.config((self.profile("p", route),), ("p",))
        self.assertEqual(route_url(config, "http://SOURCE.EXAMPLE./Case/%2F/end").target_url, "http://target.example/New/end")
        for url in ("http://source.example/Case/%2F/end", "http://source.example./case/%2F/end", "http://source.example./Case/%2f/end"):
            with self.subTest(url=url):
                self.assertIsNone(route_url(config, url).route)

    def test_rewrites_and_query_preservation(self):
        cases = [
            (make_route(target=None, scheme="http"), "http://SOURCE.EXAMPLE:0080/a?", "http://SOURCE.EXAMPLE:0080/a?"),
            (make_route(target="SOURCE.EXAMPLE"), "http://Source.Example:8080/a?x=%2F", "http://Source.Example:8080/a?x=%2F"),
            (make_route(target="other.example"), "http://source.example:8080/a?", "http://other.example/a?"),
            (make_route(prefix="/old", target=None, target_prefix="/new"), "http://source.example:81/old/%2f?x=1?y", "http://source.example:81/new/%2f?x=1?y"),
        ]
        for route, url, expected in cases:
            with self.subTest(url=url, expected=expected):
                result = route_url(self.config((self.profile("p", route),), ("p",)), url)
                self.assertEqual(result.target_url, expected)
                self.assertIs(result.route, route)

    def test_empty_path_stays_empty(self):
        route = make_route(prefix="/", target=None, target_prefix="/new")
        url = "http://source.example?"
        self.assertEqual(route_url(self.config((self.profile("p", route),), ("p",)), url).target_url, url)
        self.assertIsNone(route_url(self.config((self.profile("p", route),), ("p",)), url).route)

    def test_does_not_reroute_or_mutate_config(self):
        first = make_route(5, target="next.example")
        second = make_route(1, host="next.example", target="last.example")
        profile = self.profile("p", second, first)
        config = self.config((profile,), ("p",))
        result = route_url(config, "http://source.example/a")
        self.assertEqual(result.target_url, "http://next.example/a")
        self.assertEqual(profile.routes, (second, first))
        self.assertIs(config.profiles[0], profile)
        self.assertEqual(config.application.active_profiles, ("p",))

    def test_valid_ip_literals_without_network(self):
        config = self.config()
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS")), \
             patch("socket.socket", side_effect=AssertionError("network")):
            for url in ("http://127.0.0.1:1/a", "http://[2001:db8::1]:65535/a?", "http://[::1]/"):
                with self.subTest(url=url):
                    self.assertEqual(route_url(config, url).target_url, url)

    def test_invalid_urls(self):
        invalid = (
            "https://example.com/", "HTTP://example.com/", "ftp://example.com/", "/path",
            "http://example.com/#fragment", "http://example.com/#", "http://user@example.com/",
            "http://example.com:", "http://example.com:abc/", "http://example.com:0/",
            "http://example.com:65536/", "http://example.com:-1/", "http:///path", "http://",
            "http://[::1", "http://::1/", "http://[2001:db8:::1]/", "http://[::1]extra/",
            "http://[::1]:/", "http://[::1%25eth0]/", "http://999.1.1.1/", "http://bad..host/",
            "http://مثال.example/", "http://example.com/é", "http://example.com/%", "http://example.com/%2X",
            "http://example.com/?a=%F", "http://example.com/a b", "http://example.com/\n", "http://example.com/\x00",
            "http://example.com/<bad>", "http://example.com/?x=\\", "http://example.com/secret?token=hidden#",
        )
        for url in invalid:
            with self.subTest(url=url), self.assertRaises(InvalidUrlError) as caught:
                route_url(self.config(), url)
            self.assertNotIn("token=hidden", str(caught.exception))
