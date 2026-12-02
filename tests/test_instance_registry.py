"""Tests for named proxy instance discovery and path resolution."""

from __future__ import annotations

import unittest
import os
from pathlib import Path
from unittest.mock import MagicMock, patch

from local_proxy.instance_registry import (
    configs_directory,
    discover_instance_registry,
    discover_instance_paths,
    find_instance_name_collisions,
    InstanceRegistrySnapshot,
    resolve_instance_path,
    validate_instance_name,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class InstanceRegistryTests(unittest.TestCase):
    def test_configs_directory_is_project_relative_and_independent_of_cwd(self):
        with patch.dict(os.environ, {}, clear=True):
            expected = PROJECT_ROOT / "configs"
            self.assertEqual(configs_directory(), expected)

    def test_configs_directory_uses_absolute_environment_path(self):
        configured = Path("custom-configs").resolve()
        with patch.dict(os.environ, {"LOCAL_PROXY_CONFIG_DIR": str(configured)}):
            self.assertEqual(configs_directory(), configured)

    def test_relative_environment_path_is_rejected(self):
        with patch.dict(os.environ, {"LOCAL_PROXY_CONFIG_DIR": "configs"}):
            with self.assertRaisesRegex(ValueError, "absolute path"):
                configs_directory()

    def test_empty_environment_path_is_rejected(self):
        with patch.dict(os.environ, {"LOCAL_PROXY_CONFIG_DIR": "  "}):
            with self.assertRaisesRegex(ValueError, "must not be empty"):
                configs_directory()

    def test_valid_instance_names(self):
        for name in ("android-sdk", "cline_routeway", "instance1", "A1"):
            with self.subTest(name=name):
                validate_instance_name(name)

    def test_invalid_instance_names_are_rejected(self):
        for name in ("", ".", "..", "android/sdk", "android sdk", "android.toml", "é", 1):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_instance_name(name)

    def test_resolve_returns_existing_named_config_without_reading_content(self):
        directory = MagicMock()
        expected = Path("C:/project/configs/Android-SDK.toml")
        directory.is_symlink.return_value = False
        directory.is_dir.return_value = True
        directory.iterdir.return_value = (expected,)
        with patch("local_proxy.instance_registry.configs_directory", return_value=directory), \
             patch.object(Path, "is_symlink", return_value=False), \
             patch.object(Path, "is_file", return_value=True):
            self.assertEqual(resolve_instance_path("android-sdk"), expected)

    def test_resolve_rejects_missing_config(self):
        directory = MagicMock()
        directory.is_symlink.return_value = False
        directory.is_dir.return_value = True
        directory.iterdir.return_value = ()
        with patch("local_proxy.instance_registry.configs_directory", return_value=directory):
            with self.assertRaises(FileNotFoundError):
                resolve_instance_path("missing")

    def test_resolve_is_case_insensitive_and_preserves_original_filename(self):
        path = Path("C:/project/configs/Android-SDK.toml")
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=(path,)):
            self.assertEqual(resolve_instance_path("android-sdk"), path)

    def test_resolve_rejects_case_insensitive_name_collision(self):
        paths = (Path("C:/project/configs/Android-SDK.toml"),
                 Path("C:/project/configs/android-sdk.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            with self.assertRaisesRegex(ValueError, "conflicting instance names"):
                resolve_instance_path("android-sdk")

    def test_find_instance_name_collisions_groups_case_insensitively(self):
        paths = (Path("C:/project/configs/Android-SDK.toml"),
                 Path("C:/project/configs/android-sdk.toml"),
                 Path("C:/project/configs/other.toml"))
        self.assertEqual(find_instance_name_collisions(paths), (paths[:2],))

    def test_discover_instance_registry_returns_non_conflicting_paths(self):
        paths = (Path("C:/project/configs/b.toml"),
                 Path("C:/project/configs/A.toml"),
                 Path("C:/project/configs/bad name.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            result = discover_instance_registry()

        self.assertIsInstance(result, InstanceRegistrySnapshot)
        self.assertEqual(result.non_conflicting_paths,
                         (Path("C:/project/configs/A.toml"), Path("C:/project/configs/b.toml")))
        self.assertEqual(result.conflicting_groups, ())

    def test_discover_instance_registry_keeps_unrelated_paths_with_one_conflict(self):
        paths = (Path("C:/project/configs/other.toml"),
                 Path("C:/project/configs/Android-SDK.toml"),
                 Path("C:/project/configs/android-sdk.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            result = discover_instance_registry()

        self.assertEqual(result.non_conflicting_paths,
                         (Path("C:/project/configs/other.toml"),))
        self.assertEqual(result.conflicting_groups, (
            (Path("C:/project/configs/Android-SDK.toml"),
             Path("C:/project/configs/android-sdk.toml")),
        ))

    def test_discover_instance_registry_orders_multiple_conflict_groups(self):
        paths = (Path("C:/project/configs/Zulu.toml"),
                 Path("C:/project/configs/alpha.toml"),
                 Path("C:/project/configs/zulu.toml"),
                 Path("C:/project/configs/ALPHA.toml"),
                 Path("C:/project/configs/unique.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            result = discover_instance_registry()

        self.assertEqual(result.non_conflicting_paths, (Path("C:/project/configs/unique.toml"),))
        self.assertEqual(result.conflicting_groups, (
            (Path("C:/project/configs/ALPHA.toml"), Path("C:/project/configs/alpha.toml")),
            (Path("C:/project/configs/Zulu.toml"), Path("C:/project/configs/zulu.toml")),
        ))

    def test_discover_instance_registry_excludes_invalid_filenames(self):
        paths = (Path("C:/project/configs/bad name.toml"),
                 Path("C:/project/configs/bad.name.toml"),
                 Path("C:/project/configs/valid_name.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            result = discover_instance_registry()

        self.assertEqual(result.non_conflicting_paths,
                         (Path("C:/project/configs/valid_name.toml"),))
        self.assertEqual(result.conflicting_groups, ())

    def test_discover_instance_registry_is_immutable(self):
        result = InstanceRegistrySnapshot((), ())
        with self.assertRaises(AttributeError):
            result.non_conflicting_paths = ()

    def test_discover_reports_case_insensitive_name_collision(self):
        paths = (Path("C:/project/configs/Android-SDK.toml"),
                 Path("C:/project/configs/android-sdk.toml"))
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=paths):
            with self.assertRaisesRegex(ValueError, "conflicting instance names"):
                discover_instance_paths()

    def test_resolve_rejects_symlink_candidate(self):
        symlink = Path("C:/project/configs/android-sdk.toml")
        with patch("local_proxy.instance_registry.configs_directory",
                   return_value=Path("C:/project/configs")), \
             patch("local_proxy.instance_registry._config_files", return_value=()), \
             patch.object(Path, "is_symlink", return_value=True):
            with self.assertRaises(FileNotFoundError):
                resolve_instance_path("android-sdk")

    def test_discover_returns_toml_files_in_filename_order(self):
        class FakePath:
            def __init__(self, name, is_file):
                self.name = name
                self.suffix = Path(name).suffix
                self._is_file = is_file

            @property
            def stem(self):
                return Path(self.name).stem

            def is_file(self):
                return self._is_file

            def is_symlink(self):
                return False

        directory = MagicMock()
        directory.is_dir.return_value = True
        directory.is_symlink.return_value = False
        a_file = FakePath("a.toml", True)
        z_file = FakePath("z.toml", True)
        ignored_file = FakePath("ignored.txt", True)
        subdirectory = FakePath("subdir.toml", False)
        with patch("local_proxy.instance_registry.configs_directory", return_value=directory):
            directory.iterdir.return_value = (z_file, ignored_file, subdirectory, a_file)
            self.assertEqual(discover_instance_paths(), (a_file, z_file))

    def test_discover_rejects_symlink_files_and_preserves_original_names(self):
        class FakePath:
            def __init__(self, name, is_file=True, is_symlink=False):
                self.name = name
                self.suffix = Path(name).suffix
                self._is_file = is_file
                self._is_symlink = is_symlink

            @property
            def stem(self):
                return Path(self.name).stem

            def is_file(self):
                return self._is_file

            def is_symlink(self):
                return self._is_symlink

        directory = MagicMock()
        directory.is_dir.return_value = True
        directory.is_symlink.return_value = False
        regular = FakePath("Android-SDK.toml")
        symlink = FakePath("outside.toml", is_symlink=True)
        with patch("local_proxy.instance_registry.configs_directory", return_value=directory):
            directory.iterdir.return_value = (symlink, regular)
            self.assertEqual(discover_instance_paths(), (regular,))

    def test_discover_returns_empty_when_configs_directory_is_missing(self):
        directory = MagicMock()
        directory.is_dir.return_value = False
        with patch("local_proxy.instance_registry.configs_directory", return_value=directory):
            self.assertEqual(discover_instance_paths(), ())


if __name__ == "__main__":
    unittest.main()
