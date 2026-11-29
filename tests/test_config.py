"""آزمون‌های خواندن TOML و ساختار ریشه تنظیمات."""

import hashlib
import io
import re
import tomllib
import unittest
from copy import deepcopy
from dataclasses import FrozenInstanceError, fields, is_dataclass
from pathlib import Path
from unittest.mock import patch

from local_proxy.config import (_apply_defaults, _build_config, _read_toml, _require_table,
                                _validate_core_semantics, _validate_profiles_semantics, load_config)
from local_proxy.errors import ConfigError
from local_proxy.models import (ApplicationConfig, ConnectConfig, Endpoint, LimitsConfig, LoggingConfig,
                                ProfileConfig, ProxyConfig, RouteConfig, RouteMatch, RouteRewrite, TimeoutConfig)


class ConfigLoadingTests(unittest.TestCase):
    def test_valid_toml(self):
        path = Path(__file__).resolve().parents[1] / "config.example.toml"
        self.assertIn("application", _read_toml(path))
        self.assertIsInstance(load_config(path), ProxyConfig)

    def test_missing_file_preserves_cause(self):
        with patch("builtins.open", side_effect=FileNotFoundError("missing")):
            with self.assertRaises(ConfigError) as caught:
                load_config("missing.toml")
            self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    def test_invalid_toml_preserves_cause(self):
        with patch("builtins.open", return_value=io.BytesIO(b"[invalid")):
            with self.assertRaises(ConfigError) as caught:
                load_config("invalid.toml")
            self.assertIsInstance(caught.exception.__cause__, tomllib.TOMLDecodeError)

    def test_invalid_utf8_preserves_cause(self):
        with patch("builtins.open", return_value=io.BytesIO(b"\xff")):
            with self.assertRaises(ConfigError) as caught:
                load_config("invalid.toml")
            self.assertIsInstance(caught.exception.__cause__, UnicodeDecodeError)

    def test_os_errors_preserve_cause(self):
        for error in (PermissionError("denied"), OSError("failed")):
            with self.subTest(error=error), patch("builtins.open", side_effect=error):
                with self.assertRaises(ConfigError) as caught:
                    load_config("config.toml")
                self.assertIs(caught.exception.__cause__, error)

    def test_unknown_root_key(self):
        with patch("builtins.open", return_value=io.BytesIO(b"unknown = 1\n")):
            with self.assertRaisesRegex(ConfigError, "unknown"):
                load_config("config.toml")

    def test_include_query_is_rejected_as_unknown_logging_key_in_toml(self):
        source = (b"[application]\nactive_profiles = []\n"
                  b"[logging]\ninclude_query = false\n")
        with patch("builtins.open", return_value=io.BytesIO(source)):
            with self.assertRaisesRegex(ConfigError, r"logging.*include_query"):
                load_config("config.toml")

    def test_empty_root(self):
        with patch("builtins.open", side_effect=lambda *args: io.BytesIO(b"")):
            self.assertEqual(_read_toml("config.toml"), {})
            with self.assertRaisesRegex(ConfigError, "application"):
                load_config("config.toml")

    def test_root_must_be_table(self):
        with self.assertRaises(ConfigError):
            _require_table([], "root")

    def test_reference_hash(self):
        path = Path(__file__).resolve().parents[1] / "reference" / "android-sdk-proxy.py"
        self.assertEqual(
            hashlib.sha256(path.read_bytes()).hexdigest(),
            "54a8f33091b553953a2b4d0fcfefbe0f63788add1345d2956848fe656a231859",
        )


class CoreStructureTests(unittest.TestCase):
    def check_root(self, root):
        with patch("local_proxy.config._read_toml", return_value=root), patch("local_proxy.config._build_config", return_value=None):
            return load_config("config.toml")

    def test_valid_sections(self):
        root = {
            "application": {"active_profiles": ["example"], "max_connections": 1},
            "server": {"host": "", "port": -1},
            "upstream": {"host": "example", "port": 0},
            "timeouts": {"client_read_seconds": 0, "upstream_connect_seconds": 1.5,
                         "upstream_io_seconds": -1, "tunnel_idle_seconds": 2},
            "limits": {"max_header_bytes": 0, "max_header_count": -1, "stream_buffer_bytes": 1},
            "connect": {"allowed_ports": [0, 443]},
            "logging": {"level": "", "format": "", "redact_headers": [""]},
            "profiles": {},
        }
        with patch("local_proxy.config._validate_core_semantics"), patch("local_proxy.config._validate_profiles_semantics"):
            self.assertIsNone(self.check_root(root))

    def test_sections_must_be_tables(self):
        for section in ("application", "server", "upstream", "timeouts", "limits", "connect", "logging"):
            with self.subTest(section=section):
                root = {"application": {"active_profiles": []}, section: []}
                with self.assertRaisesRegex(ConfigError, section):
                    self.check_root(root)

    def test_unknown_key_in_each_section(self):
        for section in ("application", "server", "upstream", "timeouts", "limits", "connect", "logging"):
            with self.subTest(section=section):
                root = {"application": {"active_profiles": []}}
                if section == "application":
                    root[section]["unknown"] = 1
                else:
                    root[section] = {"unknown": 1}
                with self.assertRaisesRegex(ConfigError, section + ".*unknown"):
                    self.check_root(root)

    def test_wrong_field_types(self):
        fields = {
            "application": ("active_profiles", "max_connections"),
            "server": ("host", "port"), "upstream": ("host", "port"),
            "timeouts": ("client_read_seconds", "upstream_connect_seconds", "upstream_io_seconds", "tunnel_idle_seconds"),
            "limits": ("max_header_bytes", "max_header_count", "stream_buffer_bytes"),
            "connect": ("allowed_ports",),
            "logging": ("level", "format", "redact_headers"),
        }
        for section, names in fields.items():
            for name in names:
                with self.subTest(section=section, field=name):
                    root = {"application": {"active_profiles": []}}
                    root.setdefault(section, {})[name] = {}
                    with self.assertRaisesRegex(ConfigError, rf"{section}\.{name}"):
                        self.check_root(root)

    def test_bool_rejected_for_integer_and_timeout_fields(self):
        for section, name in (("application", "max_connections"), ("server", "port"),
                              ("upstream", "port"), ("limits", "max_header_bytes"),
                              ("timeouts", "client_read_seconds")):
            with self.subTest(section=section, field=name):
                root = {"application": {"active_profiles": []}}
                root.setdefault(section, {})[name] = True
                with self.assertRaisesRegex(ConfigError, rf"{section}\.{name}"):
                    self.check_root(root)

    def test_invalid_array_items(self):
        for section, name, value in (("application", "active_profiles", ["ok", 1]),
                                     ("connect", "allowed_ports", [443, True]),
                                     ("logging", "redact_headers", ["ok", 1])):
            with self.subTest(section=section, field=name):
                root = {"application": {"active_profiles": []}}
                root.setdefault(section, {})[name] = value
                with self.assertRaisesRegex(ConfigError, rf"{section}\.{name}\[1\]"):
                    self.check_root(root)

    def test_missing_application(self):
        with self.assertRaisesRegex(ConfigError, "application"):
            self.check_root({})

    def test_missing_active_profiles(self):
        with self.assertRaisesRegex(ConfigError, r"application\.active_profiles"):
            self.check_root({"application": {}})

    def test_deterministic_section_and_field_order(self):
        root = {"logging": 1, "server": {"port": "bad", "host": 1},
                "application": {"active_profiles": []}}
        with self.assertRaisesRegex(ConfigError, r"server\.host"):
            self.check_root(root)

    def test_keys_checked_before_fields(self):
        root = {"application": {"active_profiles": 1, "unknown": 1}}
        with self.assertRaisesRegex(ConfigError, "unknown"):
            self.check_root(root)


class ProfileStructureTests(unittest.TestCase):
    def check_profiles(self, profiles):
        root = {"application": {"active_profiles": []}, "profiles": profiles}
        with patch("local_proxy.config._read_toml", return_value=root), patch("local_proxy.config._validate_profiles_semantics"), patch("local_proxy.config._build_config", return_value=None):
            return load_config("config.toml")

    def assert_path_error(self, profiles, path):
        with self.assertRaises(ConfigError) as caught:
            self.check_profiles(profiles)
        self.assertRegex(str(caught.exception), rf"^{re.escape(path)}(?:[:.\[]|$)")

    def test_absent_and_empty_profiles(self):
        with patch("local_proxy.config._read_toml", return_value={"application": {"active_profiles": []}}):
            self.assertIsInstance(load_config("config.toml"), ProxyConfig)
        self.assertIsNone(self.check_profiles({}))


class ConfigurationDefaultsTests(unittest.TestCase):
    def test_all_section_defaults(self):
        result = _apply_defaults({"application": {"active_profiles": []}})
        self.assertEqual(result, {
            "application": {"active_profiles": [], "max_connections": 100},
            "server": {"host": "127.0.0.1", "port": 18081},
            "upstream": {"host": "127.0.0.1", "port": 18080},
            "timeouts": {"client_read_seconds": 90.0, "upstream_connect_seconds": 20.0,
                         "upstream_io_seconds": 90.0, "tunnel_idle_seconds": 300.0},
            "limits": {"max_header_bytes": 65536, "max_header_count": 100, "stream_buffer_bytes": 65536},
            "connect": {"allowed_ports": [443]},
            "logging": {"level": "INFO", "format": "json",
                        "redact_headers": ["authorization", "proxy-authorization", "cookie", "set-cookie"]},
            "profiles": {},
        })
        self.assertTrue(all(type(value) is float for value in result["timeouts"].values()))

    def test_partial_sections_preserve_explicit_values(self):
        result = _apply_defaults({"application": {"active_profiles": [], "max_connections": 0},
                                  "server": {"host": "", "port": 0},
                                  "upstream": {"port": 0},
                                  "timeouts": {"client_read_seconds": -1},
                                  "limits": {"max_header_bytes": 0},
                                  "connect": {"allowed_ports": []},
                                  "logging": {"level": "", "redact_headers": []}})
        self.assertEqual(result["application"]["max_connections"], 0)
        self.assertEqual(result["server"], {"host": "", "port": 0})
        self.assertEqual(result["upstream"], {"host": "127.0.0.1", "port": 0})
        self.assertEqual(result["timeouts"]["client_read_seconds"], -1)
        self.assertEqual(result["timeouts"]["upstream_io_seconds"], 90.0)
        self.assertEqual(result["limits"]["max_header_bytes"], 0)
        self.assertEqual(result["limits"]["max_header_count"], 100)
        self.assertEqual(result["connect"]["allowed_ports"], [])
        self.assertEqual(result["logging"]["level"], "")
        self.assertEqual(result["logging"]["redact_headers"], [])
        self.assertEqual(result["logging"]["format"], "json")

    def test_profiles_and_routes_defaults_and_order(self):
        root = {"application": {"active_profiles": []}, "profiles": {
            "second": {"routes": [{"match": {"host": "a"}, "rewrite": {}},
                                  {"priority": -1, "match": {"path_prefix": ""},
                                   "rewrite": {"scheme": "https"}}, {}]},
            "first": {},
        }}
        result = _apply_defaults(root)
        self.assertEqual(list(result["profiles"]), ["second", "first"])
        self.assertEqual(result["profiles"]["first"], {"enabled": True, "routes": []})
        routes = result["profiles"]["second"]["routes"]
        self.assertEqual(routes[0], {"priority": 0, "match": {"host": "a", "path_prefix": None},
                                     "rewrite": {"scheme": None, "host": None, "path_prefix": None}})
        self.assertEqual(routes[1]["priority"], -1)
        self.assertEqual(routes[1]["match"]["path_prefix"], "")
        self.assertEqual(routes[1]["rewrite"]["scheme"], "https")
        self.assertEqual(routes[2], {"priority": 0})

    def test_input_and_results_are_independent(self):
        root = {"application": {"active_profiles": ["example"]},
                "profiles": {"example": {"routes": [{"match": {}, "rewrite": {}}]}}}
        original = deepcopy(root)
        first = _apply_defaults(root)
        second = _apply_defaults(root)
        first["application"]["active_profiles"].append("other")
        first["connect"]["allowed_ports"].append(80)
        first["profiles"]["example"]["routes"][0]["match"]["path_prefix"] = "/"
        self.assertEqual(root, original)
        self.assertEqual(second["connect"]["allowed_ports"], [443])
        self.assertIsNone(second["profiles"]["example"]["routes"][0]["match"]["path_prefix"])

    def test_load_applies_defaults_after_structural_validation(self):
        root = {"application": {"active_profiles": []}}
        with patch("local_proxy.config._read_toml", return_value=root), \
             patch("local_proxy.config._apply_defaults", wraps=_apply_defaults) as apply_defaults:
            self.assertIsInstance(load_config("config.toml"), ProxyConfig)
            apply_defaults.assert_called_once_with(root)
        with patch("local_proxy.config._read_toml", return_value={}), \
             patch("local_proxy.config._apply_defaults") as apply_defaults:
            with self.assertRaises(ConfigError):
                load_config("config.toml")
            apply_defaults.assert_not_called()


class ProfileRemainingStructureTests(unittest.TestCase):
    def check_profiles(self, profiles):
        root = {"application": {"active_profiles": []}, "profiles": profiles}
        with patch("local_proxy.config._read_toml", return_value=root), patch("local_proxy.config._validate_profiles_semantics"), patch("local_proxy.config._build_config", return_value=None):
            return load_config("config.toml")

    def assert_path_error(self, profiles, path):
        with self.assertRaises(ConfigError) as caught:
            self.check_profiles(profiles)
        self.assertRegex(str(caught.exception), rf"^{re.escape(path)}(?:[:.\[]|$)")

    def test_valid_profiles_and_routes(self):
        profiles = {"first": {"enabled": False, "routes": [{}, {"priority": 1,
                    "match": {"host": "", "path_prefix": ""},
                    "rewrite": {"scheme": "", "host": "", "path_prefix": ""}}]},
                    "second": {}}
        self.assertIsNone(self.check_profiles(profiles))

    def test_profiles_and_profile_must_be_tables(self):
        self.assert_path_error([], "profiles")
        self.assert_path_error({"android-sdk": []}, "profiles.android-sdk")

    def test_profile_fields(self):
        for value, path in (({"unknown": 1}, "profiles.android-sdk"),
                            ({"enabled": 1}, "profiles.android-sdk.enabled"),
                            ({"routes": {}}, "profiles.android-sdk.routes")):
            with self.subTest(value=value):
                self.assert_path_error({"android-sdk": value}, path)

    def test_route_table_unknown_key_and_priority(self):
        for route, suffix in (([], ""), ({"unknown": 1}, ""),
                              ({"priority": "1"}, ".priority"),
                              ({"priority": True}, ".priority")):
            with self.subTest(route=route):
                self.assert_path_error({"android-sdk": {"routes": [route]}},
                                       "profiles.android-sdk.routes[0]" + suffix)

    def test_match_and_rewrite_tables_and_unknown_keys(self):
        for name in ("match", "rewrite"):
            for value in ([], {"unknown": 1}):
                with self.subTest(name=name, value=value):
                    self.assert_path_error({"android-sdk": {"routes": [{name: value}]}},
                                           f"profiles.android-sdk.routes[0].{name}")

    def test_match_and_rewrite_field_types(self):
        for name, fields in (("match", ("host", "path_prefix")),
                             ("rewrite", ("scheme", "host", "path_prefix"))):
            for field in fields:
                with self.subTest(name=name, field=field):
                    self.assert_path_error({"android-sdk": {"routes": [{name: {field: 1}}]}},
                                           f"profiles.android-sdk.routes[0].{name}.{field}")

    def test_profile_and_route_order(self):
        profiles = {"first": {"routes": [{}, {"priority": True}]},
                    "second": {"enabled": "bad"}}
        self.assert_path_error(profiles, "profiles.first.routes[1].priority")
        profiles["first"]["routes"][1] = {}
        self.assert_path_error(profiles, "profiles.second.enabled")

    def test_field_order(self):
        cases = [
            ({"routes": "bad", "enabled": 1}, "profiles.test.enabled"),
            ({"routes": [{"rewrite": [], "match": [], "priority": True}]}, "profiles.test.routes[0].priority"),
            ({"routes": [{"rewrite": [], "match": {"path_prefix": 1, "host": 1}}]}, "profiles.test.routes[0].match.host"),
            ({"routes": [{"rewrite": {"path_prefix": 1, "host": 1, "scheme": 1}}]}, "profiles.test.routes[0].rewrite.scheme"),
        ]
        for profile, path in cases:
            with self.subTest(path=path):
                self.assert_path_error({"test": profile}, path)

    def test_core_sections_checked_before_profiles(self):
        root = {"application": {"active_profiles": []}, "server": [], "profiles": []}
        with patch("local_proxy.config._read_toml", return_value=root):
            with self.assertRaisesRegex(ConfigError, "^server:"):
                load_config("config.toml")


class CoreSemanticTests(unittest.TestCase):
    def validate(self, overrides):
        root = {"application": {"active_profiles": []}}
        for section, fields in overrides.items():
            root.setdefault(section, {}).update(fields)
        config = _apply_defaults(root)
        _validate_core_semantics(config)
        return config

    def assert_invalid(self, overrides, path):
        with self.assertRaises(ConfigError) as caught:
            self.validate(overrides)
        self.assertTrue(str(caught.exception).startswith(path + ":"), str(caught.exception))

    def test_active_profiles(self):
        self.assertEqual(self.validate({"application": {"active_profiles": []}})["application"]["active_profiles"], [])
        for names, index in (([""], 0), (["  "], 0), (["a", "a"], 1)):
            with self.subTest(names=names):
                self.assert_invalid({"application": {"active_profiles": names}}, f"application.active_profiles[{index}]")
        self.assertEqual(self.validate({"application": {"active_profiles": ["b", "a"]}})["application"]["active_profiles"], ["b", "a"])

    def test_positive_integers(self):
        for section, names in (("application", ("max_connections",)),
                               ("limits", ("max_header_bytes", "max_header_count", "stream_buffer_bytes"))):
            for name in names:
                for value in (0, -1):
                    with self.subTest(section=section, name=name, value=value):
                        self.assert_invalid({section: {name: value}}, f"{section}.{name}")
                root = {"application": {"active_profiles": []}}
                root.setdefault(section, {})[name] = True
                with patch("local_proxy.config._read_toml", return_value=root):
                    with self.assertRaisesRegex(ConfigError, re.escape(f"{section}.{name}")):
                        load_config("config.toml")

    def test_valid_endpoint_hosts_without_dns(self):
        hosts = {"127.0.0.1": "127.0.0.1", "2001:0DB8:0:0:0:0:0:1": "2001:db8::1",
                 "ExAmPlE.COM.": "example.com.", "localhost": "localhost"}
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup")):
            for host, expected in hosts.items():
                for section in ("server", "upstream"):
                    with self.subTest(host=host, section=section):
                        self.assertEqual(self.validate({section: {"host": host}})[section]["host"], expected)

    def test_invalid_endpoint_hosts(self):
        for host in ("", " ", "bad host", "bad\thost", "bad\x00host", "http://example.com",
                     "example.com/path", "user@example.com", "example.com?x=1", "[::1]", "::1%eth0",
                     "example..com", "-example.com", "example_.com", "مثال.com", "999.1.1.1"):
            with self.subTest(host=host):
                self.assert_invalid({"server": {"host": host}}, "server.host")

    def test_endpoint_ports(self):
        for section in ("server", "upstream"):
            for port in (1, 65535):
                self.assertEqual(self.validate({section: {"port": port}})[section]["port"], port)
            for port in (0, 65536, -1):
                self.assert_invalid({section: {"port": port}}, f"{section}.port")

    def test_timeouts(self):
        names = ("client_read_seconds", "upstream_connect_seconds", "upstream_io_seconds", "tunnel_idle_seconds")
        for name in names:
            for value in (0, -1, float("nan"), float("inf"), float("-inf"), 10**400):
                with self.subTest(name=name, value=value):
                    self.assert_invalid({"timeouts": {name: value}}, f"timeouts.{name}")
            value = self.validate({"timeouts": {name: 3}})["timeouts"][name]
            self.assertIs(type(value), float)
            self.assertEqual(value, 3.0)

    def test_connect_ports(self):
        for ports in ([], [1, 65535]):
            self.assertEqual(self.validate({"connect": {"allowed_ports": ports}})["connect"]["allowed_ports"], ports)
        for ports, index in (([0], 0), ([65536], 0), ([443, 443], 1)):
            self.assert_invalid({"connect": {"allowed_ports": ports}}, f"connect.allowed_ports[{index}]")

    def test_logging_normalization_and_levels(self):
        for level in ("debug", "INFO", "warning", "Error", "critical"):
            logging = self.validate({"logging": {"level": level, "format": "JsOn",
                                                 "redact_headers": ["X-Test", "!#$%&'*+-.^_`|~09AZ"]}})["logging"]
            self.assertEqual(logging["level"], level.upper())
            self.assertEqual(logging["format"], "json")
            self.assertEqual(logging["redact_headers"], ["x-test", "!#$%&'*+-.^_`|~09az"])
        self.assert_invalid({"logging": {"level": "trace"}}, "logging.level")
        self.assert_invalid({"logging": {"format": "text"}}, "logging.format")

    def test_invalid_or_duplicate_header_names(self):
        for header in ("", "bad header", "bad:header", "x\nheader", "هدر"):
            self.assert_invalid({"logging": {"redact_headers": [header]}}, "logging.redact_headers[0]")
        self.assert_invalid({"logging": {"redact_headers": ["Cookie", "cookie"]}}, "logging.redact_headers[1]")

    def test_order_and_pipeline(self):
        self.assert_invalid({"application": {"active_profiles": [""], "max_connections": 0},
                             "server": {"host": ""}}, "application.active_profiles[0]")
        self.assert_invalid({"server": {"host": "", "port": 0}, "upstream": {"host": ""}}, "server.host")
        root = {"application": {"active_profiles": []}, "server": {"host": "bad host"}}
        with patch("local_proxy.config._read_toml", return_value=root):
            with self.assertRaisesRegex(ConfigError, r"^server\.host:"):
                load_config("config.toml")
        self.assertEqual(root["server"]["host"], "bad host")


class ProfileSemanticTests(unittest.TestCase):
    def validate(self, profiles, active=()):
        config = _apply_defaults({"application": {"active_profiles": list(active)}, "profiles": profiles})
        _validate_profiles_semantics(config)
        return config

    def assert_invalid(self, profiles, path, active=()):
        with self.assertRaises(ConfigError) as caught:
            self.validate(profiles, active)
        self.assertTrue(str(caught.exception).startswith(path + ":"), str(caught.exception))

    def test_active_references_and_case(self):
        self.assert_invalid({}, "application.active_profiles[0]", ("missing",))
        self.assert_invalid({"disabled": {"enabled": False}}, "application.active_profiles[0]", ("disabled",))
        self.assert_invalid({"Example": {}}, "application.active_profiles[0]", ("example",))
        result = self.validate({"a": {}, "b": {}}, ("b", "a"))
        self.assertEqual(result["application"]["active_profiles"], ["b", "a"])
        self.assert_invalid({"disabled": {"enabled": False}}, "application.active_profiles[0]", ("missing", "disabled"))

    def test_empty_profile_names(self):
        for name in ("", "  "):
            with self.subTest(name=name):
                self.assert_invalid({name: {}}, f"profiles.{name}")

    def test_disabled_profiles_are_validated(self):
        self.assert_invalid({"off": {"enabled": False, "routes": [{}]}}, "profiles.off.routes[0].match")

    def test_priority_and_order_preserved(self):
        routes = [{"priority": value, "match": {"host": "example.com"}, "rewrite": {"scheme": "http"}}
                  for value in (0, -1, 10)]
        result = self.validate({"second": {"routes": routes}, "first": {}})
        self.assertEqual(list(result["profiles"]), ["second", "first"])
        self.assertEqual([route["priority"] for route in result["profiles"]["second"]["routes"]], [0, -1, 10])
        root = {"application": {"active_profiles": []}, "profiles": {"x": {"routes": [{"priority": True}]}}}
        with patch("local_proxy.config._read_toml", return_value=root):
            with self.assertRaisesRegex(ConfigError, r"profiles\.x\.routes\[0\]\.priority"):
                load_config("config.toml")


class ImmutableConfigurationTests(unittest.TestCase):
    def test_minimal_config_all_defaults(self):
        with patch("builtins.open", return_value=io.BytesIO(b"[application]\nactive_profiles = []\n")):
            actual = load_config("config.toml")
        expected = ProxyConfig(
            application=ApplicationConfig((), 100),
            server=Endpoint("127.0.0.1", 18081),
            upstream=Endpoint("127.0.0.1", 18080),
            timeouts=TimeoutConfig(90.0, 20.0, 90.0, 300.0),
            limits=LimitsConfig(65536, 100, 65536),
            connect=ConnectConfig((443,)),
            logging=LoggingConfig("INFO", "json", ("authorization", "proxy-authorization", "cookie", "set-cookie")),
            profiles=(),
        )
        self.assertEqual(actual, expected)

    def test_example_all_model_fields(self):
        path = Path(__file__).resolve().parents[1] / "config.example.toml"
        actual = load_config(path)
        expected = ProxyConfig(
            application=ApplicationConfig(("android-sdk", "example-assets"), 100),
            server=Endpoint("127.0.0.1", 18081),
            upstream=Endpoint("127.0.0.1", 18080),
            timeouts=TimeoutConfig(90.0, 20.0, 90.0, 300.0),
            limits=LimitsConfig(65536, 100, 65536),
            connect=ConnectConfig((443,)),
            logging=LoggingConfig("INFO", "json", ("authorization", "proxy-authorization", "cookie", "set-cookie")),
            profiles=(
                ProfileConfig("android-sdk", True, (RouteConfig(100, RouteMatch("dl.google.com", "/android/repository/"),
                    RouteRewrite("http", "redirector.gvt1.com", "/edgedl/android/repository/")),)),
                ProfileConfig("example-assets", True, (RouteConfig(50, RouteMatch("assets.example.com", "/public/"),
                    RouteRewrite(None, "mirror.example.net", "/assets/")),)),
            ),
        )
        self.assertEqual(actual, expected)
        self.check_immutable(actual)

    def check_immutable(self, value):
        self.assertNotIsInstance(value, (list, dict, set))
        if is_dataclass(value):
            self.assertFalse(hasattr(value, "__dict__"))
            model_fields = fields(value)
            with self.assertRaises(FrozenInstanceError):
                setattr(value, model_fields[0].name, getattr(value, model_fields[0].name))
            for field in model_fields:
                self.check_immutable(getattr(value, field.name))
        elif isinstance(value, tuple):
            for item in value:
                self.check_immutable(item)

    def test_normalization_and_order(self):
        root = {"application": {"active_profiles": ["b", "a"]},
                "server": {"host": "EXAMPLE.COM."}, "upstream": {"host": "2001:0DB8::1"},
                "timeouts": {"client_read_seconds": 5},
                "logging": {"level": "warning", "format": "JSON", "redact_headers": ["X-Secret"]},
                "profiles": {"a": {"routes": [
                    {"priority": 0, "match": {"host": "EXAMPLE.COM.", "path_prefix": "/Raw/%2F"}, "rewrite": {"host": "TARGET.EXAMPLE"}},
                    {"priority": 10, "match": {"host": "OTHER.EXAMPLE"}, "rewrite": {"scheme": "http"}},
                ]}, "b": {}}}
        original = deepcopy(root)
        with patch("local_proxy.config._read_toml", return_value=root), \
             patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup")):
            actual = load_config("config.toml")
        self.assertEqual(root, original)
        self.assertEqual(actual.application.active_profiles, ("b", "a"))
        self.assertEqual(tuple(profile.name for profile in actual.profiles), ("a", "b"))
        self.assertEqual(tuple(route.priority for route in actual.profiles[0].routes), (0, 10))
        self.assertEqual(actual.server.host, "example.com.")
        self.assertEqual(actual.upstream.host, "2001:db8::1")
        self.assertEqual(actual.timeouts.client_read_seconds, 5.0)
        self.assertIs(type(actual.timeouts.client_read_seconds), float)
        self.assertEqual(actual.logging, LoggingConfig("WARNING", "json", ("x-secret",)))
        self.assertEqual(actual.profiles[0].routes[0].match, RouteMatch("example.com.", "/Raw/%2F"))
        self.assertEqual(actual.profiles[0].routes[0].rewrite.host, "target.example")
        self.check_immutable(actual)

    def test_builder_does_not_mutate_validated_input(self):
        config = _apply_defaults({"application": {"active_profiles": []}})
        _validate_core_semantics(config)
        _validate_profiles_semantics(config)
        original = deepcopy(config)
        result = _build_config(config)
        self.assertEqual(config, original)
        config["connect"]["allowed_ports"].append(80)
        self.assertEqual(result.connect.allowed_ports, (443,))

    def test_invalid_configuration_never_builds_model(self):
        invalid_roots = ({}, {"application": {"active_profiles": []}, "server": {"port": 0}},
                         {"application": {"active_profiles": ["missing"]}})
        for root in invalid_roots:
            with self.subTest(root=root), patch("local_proxy.config._read_toml", return_value=root), \
                 patch("local_proxy.config._build_config") as builder:
                with self.assertRaises(ConfigError):
                    load_config("config.toml")
                builder.assert_not_called()

class ProfileRemainingSemanticTests(unittest.TestCase):
    def validate(self, profiles, active=()):
        config = _apply_defaults({"application": {"active_profiles": list(active)}, "profiles": profiles})
        _validate_profiles_semantics(config)
        return config

    def assert_invalid(self, profiles, path, active=()):
        with self.assertRaises(ConfigError) as caught:
            self.validate(profiles, active)
        self.assertTrue(str(caught.exception).startswith(path + ":"), str(caught.exception))

    def test_missing_match_rewrite_and_host(self):
        for route, suffix in (({}, ".match"), ({"match": {}}, ".match.host"),
                              ({"match": {"host": "example.com"}}, ".rewrite")):
            with self.subTest(route=route):
                self.assert_invalid({"x": {"routes": [route]}}, "profiles.x.routes[0]" + suffix)

    def test_invalid_route_hosts(self):
        hosts = ("", " ", "bad host", "127.0.0.1", "::1", "[::1]", "http://example.com",
                 "example.com:80", "user@example.com", "example.com/path", "*.example.com",
                 "example.com?query", "مثال.com", "example..com")
        for host in hosts:
            for field in ("match", "rewrite"):
                with self.subTest(host=host, field=field):
                    route = {"match": {"host": "example.com"}, "rewrite": {"host": "other.example"}}
                    route[field]["host"] = host
                    self.assert_invalid({"x": {"routes": [route]}}, f"profiles.x.routes[0].{field}.host")

    def test_normalization_and_raw_paths_without_dns(self):
        route = {"match": {"host": "EXAMPLE.COM.", "path_prefix": "/Raw/%2F/../"},
                 "rewrite": {"host": "OTHER.EXAMPLE.", "path_prefix": "/Case/%2f/"}}
        with patch("socket.getaddrinfo", side_effect=AssertionError("DNS lookup")):
            normalized = self.validate({"x": {"routes": [route]}})["profiles"]["x"]["routes"][0]
        self.assertEqual(normalized["match"], {"host": "example.com.", "path_prefix": "/Raw/%2F/../"})
        self.assertEqual(normalized["rewrite"]["host"], "other.example.")
        self.assertEqual(normalized["rewrite"]["path_prefix"], "/Case/%2f/")
        self.assertEqual(route["match"]["host"], "EXAMPLE.COM.")

    def test_prefix_rewrite_and_scheme(self):
        cases = [
            ({"match": {"host": "example.com", "path_prefix": "bad"}, "rewrite": {"scheme": "http"}}, ".match.path_prefix"),
            ({"match": {"host": "example.com"}, "rewrite": {}}, ".rewrite"),
            ({"match": {"host": "example.com"}, "rewrite": {"scheme": "https"}}, ".rewrite.scheme"),
            ({"match": {"host": "example.com"}, "rewrite": {"scheme": "HTTP"}}, ".rewrite.scheme"),
            ({"match": {"host": "example.com"}, "rewrite": {"path_prefix": "bad"}}, ".rewrite.path_prefix"),
            ({"match": {"host": "example.com"}, "rewrite": {"path_prefix": "/new"}}, ".rewrite.path_prefix"),
        ]
        for route, suffix in cases:
            with self.subTest(route=route):
                self.assert_invalid({"x": {"routes": [route]}}, "profiles.x.routes[0]" + suffix)

    def test_deterministic_errors_and_pipeline(self):
        profiles = {"first": {"routes": [{"match": {"host": "BAD HOST"}, "rewrite": {}}]},
                    "second": {"routes": [{}]}}
        self.assert_invalid(profiles, "profiles.first.routes[0].match.host")
        root = {"application": {"active_profiles": ["missing"]}, "profiles": profiles}
        with patch("local_proxy.config._read_toml", return_value=root):
            with self.assertRaisesRegex(ConfigError, r"^application\.active_profiles\[0\]:"):
                load_config("config.toml")


class PathPrefixValidationTests(unittest.TestCase):
    def root_with_prefix(self, field, prefix):
        route = {"match": {"host": "source.example", "path_prefix": "/old"},
                 "rewrite": {"path_prefix": "/new"}}
        route[field]["path_prefix"] = prefix
        return {"application": {"active_profiles": ["test"]},
                "profiles": {"test": {"routes": [route]}}}

    def test_valid_prefixes_are_preserved(self):
        prefixes = ("/assets/", "/new/path", "/-_.~/%2F/%ab", "/!$&'()*+,;=:@", "/")
        for field in ("match", "rewrite"):
            for prefix in prefixes:
                with self.subTest(field=field, prefix=prefix):
                    root = self.root_with_prefix(field, prefix)
                    with patch("local_proxy.config._read_toml", return_value=root):
                        route = load_config("config.toml").profiles[0].routes[0]
                    self.assertEqual(getattr(route, field).path_prefix, prefix)

    def test_invalid_prefixes_are_rejected_for_both_fields(self):
        prefixes = ("/new?query", "/new#fragment", "/%", "/%2G", "/%2", "/a b",
                    "/a\tb", "/a\nb", "/a\x00b", "/a\x7fb", "/فارسی", "", "assets/", "/a[b]")
        for field in ("match", "rewrite"):
            for prefix in prefixes:
                with self.subTest(field=field, prefix=prefix):
                    root = self.root_with_prefix(field, prefix)
                    with patch("local_proxy.config._read_toml", return_value=root):
                        with self.assertRaises(ConfigError) as caught:
                            load_config("config.toml")
                    self.assertTrue(str(caught.exception).startswith(f"profiles.test.routes[0].{field}.path_prefix:"))

    def test_toml_rewrite_fragment_fails_before_model_creation(self):
        content = b'''[application]
active_profiles = ["test"]
[profiles.test]
[[profiles.test.routes]]
match = { host = "source.example", path_prefix = "/old" }
rewrite = { path_prefix = "/new#fragment" }
'''
        with patch("builtins.open", return_value=io.BytesIO(content)), \
             patch("local_proxy.config._build_config") as build_config:
            with self.assertRaisesRegex(ConfigError, r"profiles\.test\.routes\[0\]\.rewrite\.path_prefix"):
                load_config("config.toml")
            build_config.assert_not_called()
