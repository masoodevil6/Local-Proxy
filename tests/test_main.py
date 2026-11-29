"""آزمون‌های CLI بدون اجرای listener واقعی."""

import contextlib
import io
import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from local_proxy.config import load_config
from local_proxy.errors import ConfigError
from local_proxy.main import main


class MainTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_config(Path(__file__).resolve().parents[1] / "config.example.toml")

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


if __name__ == "__main__":
    unittest.main()
