"""آزمون‌های CLI بدون اجرای listener واقعی."""

import contextlib
import io
import logging
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from local_proxy.config import load_config
from local_proxy.errors import ConfigError
from local_proxy.instance_registry import InstanceRegistrySnapshot
from local_proxy.main import main


class MainTests(unittest.TestCase):
    PROJECT_ROOT = Path(__file__).resolve().parents[1]
    SOURCE_ROOT = PROJECT_ROOT / "src"

    @classmethod
    def setUpClass(cls):
        cls.config = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

    @classmethod
    def run_module_process(cls, *arguments: str, cwd: Path, config_dir: str | None = None):
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(cls.SOURCE_ROOT)
        environment.pop("LOCAL_PROXY_CONFIG_DIR", None)
        if config_dir is not None:
            environment["LOCAL_PROXY_CONFIG_DIR"] = config_dir
        return subprocess.run(
            [sys.executable, "-B", "-m", "local_proxy", *arguments],
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

    @classmethod
    def run_code_process(cls, code: str, *, cwd: Path):
        environment = os.environ.copy()
        environment["PYTHONPATH"] = str(cls.SOURCE_ROOT)
        environment.pop("LOCAL_PROXY_CONFIG_DIR", None)
        return subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def run_with_fake_server(self, args):
        fake_server = Mock()
        fake_server.address = ("127.0.0.1", 18081)
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        logger = logging.Logger(f"main-test-{id(fake_server)}")
        with patch("local_proxy.main.load_config", return_value=self.config) as load, \
             patch("local_proxy.main.configure_logging", return_value=logger), \
             patch("local_proxy.main.ProxyServer", return_value=fake_server):
            result = main(args)
        return result, load, fake_server

    def test_custom_config_path_is_used(self):
        result, load, server = self.run_with_fake_server(["--config", "custom.toml"])
        self.assertEqual(result, 0)
        load.assert_called_once_with("custom.toml")
        server.shutdown.assert_called_once_with()

    def test_default_config_path_is_config_toml(self):
        result, load, server = self.run_with_fake_server([])
        self.assertEqual(result, 0)
        load.assert_called_once_with("config.toml")
        server.shutdown.assert_called_once_with()

    def test_invalid_or_missing_config_stops_startup(self):
        stderr = io.StringIO()
        with patch("local_proxy.main.load_config", side_effect=ConfigError("invalid config")), \
             patch("local_proxy.main.configure_logging") as configure, \
             patch("local_proxy.main.ProxyServer") as server, \
             contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["--config", "missing.toml"])
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("invalid config", stderr.getvalue())
        configure.assert_not_called()
        server.assert_not_called()

    def test_run_named_instance_uses_resolved_config_and_server(self):
        fake_server = Mock()
        fake_server.address = ("127.0.0.1", 18082)
        fake_server.serve_forever.side_effect = KeyboardInterrupt
        logger = logging.Logger("named-run-test")
        config_path = Path("C:/project/configs/android-sdk.toml")
        with patch("local_proxy.main.resolve_instance_path", return_value=config_path) as resolve, \
             patch("local_proxy.main.load_config", return_value=self.config) as load, \
             patch("local_proxy.main.configure_logging", return_value=logger), \
             patch("local_proxy.main.ProxyServer", return_value=fake_server) as server:
            result = main(["run", "android-sdk"])

        self.assertEqual(result, 0)
        resolve.assert_called_once_with("android-sdk")
        load.assert_called_once_with(config_path)
        server.assert_called_once_with(self.config, logger)
        fake_server.shutdown.assert_called_once_with()

    def test_run_unknown_instance_stops_before_loading_or_starting_server(self):
        with patch("local_proxy.main.resolve_instance_path",
                   side_effect=FileNotFoundError("missing")) as resolve, \
             patch("local_proxy.main.load_config") as load, \
             patch("local_proxy.main.ProxyServer") as server:
            with self.assertRaises(SystemExit) as raised:
                main(["run", "missing"])

        self.assertEqual(raised.exception.code, 2)
        resolve.assert_called_once_with("missing")
        load.assert_not_called()
        server.assert_not_called()

    def test_run_invalid_instance_name_stops_before_loading_or_starting_server(self):
        with patch("local_proxy.main.resolve_instance_path",
                   side_effect=ValueError("invalid proxy instance name")) as resolve, \
             patch("local_proxy.main.load_config") as load, \
             patch("local_proxy.main.ProxyServer") as server:
            with self.assertRaises(SystemExit) as raised:
                main(["run", "bad/name"])

        self.assertEqual(raised.exception.code, 2)
        resolve.assert_called_once_with("bad/name")
        load.assert_not_called()
        server.assert_not_called()

    def test_run_registry_initialization_error_is_not_classified_as_name_error(self):
        message = "configuration directory is not discoverable; set LOCAL_PROXY_CONFIG_DIR to an absolute path"
        stderr = io.StringIO()
        with patch("local_proxy.main.resolve_instance_path", side_effect=ValueError(message)), \
             patch("local_proxy.main.load_config") as load, \
             patch("local_proxy.main.ProxyServer") as server, \
             contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["run", "android-sdk"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("configuration directory error", stderr.getvalue())
        self.assertIn("LOCAL_PROXY_CONFIG_DIR", stderr.getvalue())
        self.assertNotIn("invalid instance name", stderr.getvalue())
        load.assert_not_called()
        server.assert_not_called()

    def test_run_named_instance_invalid_config_stops_before_server(self):
        config_path = Path("C:/project/configs/broken.toml")
        with patch("local_proxy.main.resolve_instance_path", return_value=config_path), \
             patch("local_proxy.main.load_config", side_effect=ConfigError("invalid config")), \
             patch("local_proxy.main.ProxyServer") as server:
            with self.assertRaises(SystemExit) as raised:
                main(["run", "broken"])

        self.assertEqual(raised.exception.code, 2)
        server.assert_not_called()

    def test_validate_named_instance_does_not_start_logging_or_server(self):
        config_path = Path("C:/project/configs/android-sdk.toml")
        with patch("local_proxy.main.resolve_instance_path", return_value=config_path), \
             patch("local_proxy.main.load_config", return_value=self.config) as load, \
             patch("local_proxy.main.configure_logging") as configure, \
             patch("local_proxy.main.ProxyServer") as server:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["validate", "android-sdk"])

        self.assertEqual(result, 0)
        self.assertIn("Valid: android-sdk", stdout.getvalue())
        load.assert_called_once_with(config_path)
        configure.assert_not_called()
        server.assert_not_called()

    def test_list_reports_valid_invalid_and_bad_names_without_starting_server(self):
        paths = (Path("C:/project/configs/android-sdk.toml"),
                 Path("C:/project/configs/bad name.toml"),
                 Path("C:/project/configs/broken.toml"))

        def load(path):
            if path.name == "broken.toml":
                raise ConfigError("invalid config")
            return self.config

        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot(paths, ())), \
             patch("local_proxy.main.load_config", side_effect=load) as load_mock, \
             patch("local_proxy.main.ProxyServer") as server:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        output = stdout.getvalue()
        self.assertEqual(result, 0)
        self.assertIn("android-sdk", output)
        self.assertIn("Valid", output)
        self.assertIn("bad name", output)
        self.assertIn("Invalid: invalid proxy instance name", output)
        self.assertIn("broken", output)
        self.assertIn("Invalid: invalid config", output)
        self.assertEqual(load_mock.call_count, 2)
        load_mock.assert_any_call(paths[0])
        load_mock.assert_any_call(paths[2])
        server.assert_not_called()

    def test_list_reports_empty_registry_without_starting_server(self):
        with patch(
            "local_proxy.main.discover_instance_registry",
            return_value=InstanceRegistrySnapshot((), ()),
        ), \
             patch("local_proxy.main.ProxyServer") as server:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        self.assertEqual(result, 0)
        self.assertIn("No proxy instance configuration files found", stdout.getvalue())
        server.assert_not_called()

    def test_list_registry_initialization_error_has_no_traceback(self):
        message = "configuration directory is not discoverable; set LOCAL_PROXY_CONFIG_DIR to an absolute path"
        stderr = io.StringIO()
        with patch(
            "local_proxy.main.discover_instance_registry",
            side_effect=ValueError(message),
        ), \
             contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as raised:
                main(["list"])

        self.assertEqual(raised.exception.code, 2)
        self.assertIn("configuration directory error", stderr.getvalue())
        self.assertIn("LOCAL_PROXY_CONFIG_DIR", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_list_reports_one_conflict_and_valid_unrelated_instance(self):
        conflict = (Path("C:/project/configs/Android-SDK.toml"),
                    Path("C:/project/configs/android-sdk.toml"))
        valid = Path("C:/project/configs/other.toml")
        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot((valid,), (conflict,))), \
             patch("local_proxy.main.load_config", return_value=self.config) as load:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        output = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("other", output)
        self.assertIn("Valid", output)
        self.assertIn("Android-SDK.toml, android-sdk.toml", output)
        self.assertIn("Conflict", output)
        load.assert_called_once_with(valid)

    def test_list_reports_multiple_conflicts_and_valid_unrelated_instance(self):
        conflicts = (
            (Path("C:/project/configs/Alpha.toml"), Path("C:/project/configs/alpha.toml")),
            (Path("C:/project/configs/Zulu.toml"), Path("C:/project/configs/zulu.toml")),
        )
        valid = Path("C:/project/configs/other.toml")
        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot((valid,), conflicts)), \
             patch("local_proxy.main.load_config", return_value=self.config) as load:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        output = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("Alpha.toml, alpha.toml", output)
        self.assertIn("Zulu.toml, zulu.toml", output)
        self.assertEqual(load.call_count, 1)
        load.assert_called_once_with(valid)

    def test_list_conflict_only_registry_returns_nonzero_without_loading_conflicts(self):
        conflicts = ((Path("C:/project/configs/Android-SDK.toml"),
                      Path("C:/project/configs/android-sdk.toml")),)
        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot((), conflicts)), \
             patch("local_proxy.main.load_config") as load:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        output = stdout.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("Conflicts", output)
        self.assertIn("Android-SDK.toml, android-sdk.toml", output)
        self.assertNotIn("Valid", output)
        load.assert_not_called()

    def test_list_conflicting_paths_never_reach_load_config(self):
        conflict = (Path("C:/project/configs/Android-SDK.toml"),
                    Path("C:/project/configs/android-sdk.toml"))
        valid = Path("C:/project/configs/valid.toml")
        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot((valid,), (conflict,))), \
             patch("local_proxy.main.load_config", return_value=self.config) as load:
            with contextlib.redirect_stdout(io.StringIO()):
                result = main(["list"])

        self.assertEqual(result, 1)
        load.assert_called_once_with(valid)

    def test_list_no_conflict_behavior_remains_successful(self):
        paths = (Path("C:/project/configs/android-sdk.toml"),)
        with patch("local_proxy.main.discover_instance_registry",
                   return_value=InstanceRegistrySnapshot(paths, ())), \
             patch("local_proxy.main.load_config", return_value=self.config):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = main(["list"])

        self.assertEqual(result, 0)
        self.assertIn("android-sdk", stdout.getvalue())
        self.assertIn("Valid", stdout.getvalue())

    def test_list_conflicting_instances_are_not_marked_valid(self):
        conflicts = ((Path("C:/project/configs/Android-SDK.toml"),
                      Path("C:/project/configs/android-sdk.toml")),)
        stdout = io.StringIO()
        with patch(
            "local_proxy.main.discover_instance_registry",
            return_value=InstanceRegistrySnapshot((), conflicts),
        ), patch("local_proxy.main.load_config") as load, \
             contextlib.redirect_stdout(stdout):
            result = main(["list"])

        self.assertEqual(result, 1)
        self.assertIn("Android-SDK.toml, android-sdk.toml", stdout.getvalue())
        self.assertIn("Conflict", stdout.getvalue())
        self.assertNotIn("Valid", stdout.getvalue())
        load.assert_not_called()

    def test_module_list_success_propagates_zero_exit_code(self):
        result = self.run_module_process("list", cwd=Path(__file__).resolve().parent)

        self.assertEqual(result.returncode, 0)
        self.assertIn("android-sdk", result.stdout)
        self.assertEqual(result.stderr, "")

    def test_module_list_conflict_propagates_nonzero_exit_code(self):
        code = (
            "import runpy; "
            "from pathlib import Path; "
            "from local_proxy.instance_registry import InstanceRegistrySnapshot; "
            "import local_proxy.main as cli; "
            "cli.discover_instance_registry = lambda: InstanceRegistrySnapshot("
            "(), ((Path('Alpha.toml'), Path('alpha.toml')),)); "
            "import sys; sys.argv = ['local-proxy', 'list']; "
            "runpy.run_module('local_proxy', run_name='__main__')"
        )
        result = self.run_code_process(code, cwd=Path(__file__).resolve().parent)

        self.assertEqual(result.returncode, 1)
        self.assertIn("Alpha.toml, alpha.toml", result.stdout)
        self.assertNotIn("Traceback", result.stderr)

    def test_module_invalid_config_directory_returns_exit_code_two(self):
        result = self.run_module_process(
            "list",
            cwd=Path(__file__).resolve().parent,
            config_dir="relative-configs",
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("LOCAL_PROXY_CONFIG_DIR", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_module_missing_instance_validate_returns_exit_code_two(self):
        result = self.run_module_process(
            "validate",
            "missing",
            cwd=Path(__file__).resolve().parent,
        )

        self.assertEqual(result.returncode, 2)
        self.assertIn("instance configuration not found", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_module_validate_android_sdk_propagates_zero_exit_code(self):
        result = self.run_module_process(
            "validate",
            "android-sdk",
            cwd=Path(__file__).resolve().parent,
        )

        self.assertEqual(result.returncode, 0)
        self.assertIn("Valid: android-sdk", result.stdout)
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
