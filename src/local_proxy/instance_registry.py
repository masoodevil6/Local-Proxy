"""Discovery and path resolution for named proxy instance configurations."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path


_INSTANCE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z", re.ASCII)
_CONFIG_DIR_ENV = "LOCAL_PROXY_CONFIG_DIR"


@dataclass(frozen=True, slots=True)
class InstanceRegistrySnapshot:
    """Immutable discovery result split into usable paths and conflicts."""

    non_conflicting_paths: tuple[Path, ...]
    conflicting_groups: tuple[tuple[Path, ...], ...]


def _source_checkout_root() -> Path:
    module_path = Path(__file__).resolve()
    project_root = module_path.parents[2]
    if not ((project_root / "pyproject.toml").is_file()
            and (project_root / "src").is_dir()):
        raise ValueError(
            "configuration directory is not discoverable; "
            f"set {_CONFIG_DIR_ENV} to an absolute path"
        )
    return project_root


def configs_directory() -> Path:
    """Return the configured directory containing named configurations."""
    configured = os.environ.get(_CONFIG_DIR_ENV)
    if configured is not None:
        configured = configured.strip()
        if not configured:
            raise ValueError(f"{_CONFIG_DIR_ENV} must not be empty")
        path = Path(configured).expanduser()
        if not path.is_absolute():
            raise ValueError(f"{_CONFIG_DIR_ENV} must be an absolute path")
        return path
    return _source_checkout_root() / "configs"


def validate_instance_name(name: str) -> None:
    """Validate an instance name before using it in a configuration path."""
    if not isinstance(name, str) or _INSTANCE_NAME.fullmatch(name) is None:
        raise ValueError("invalid proxy instance name")


def _config_files(directory: Path) -> tuple[Path, ...]:
    if directory.is_symlink() or not directory.is_dir():
        return ()
    return tuple(sorted(
        (
            path for path in directory.iterdir()
            if path.suffix.casefold() == ".toml"
            and not path.is_symlink()
            and path.is_file()
        ),
        key=lambda path: (path.name.casefold(), path.name),
    ))


def find_instance_name_collisions(
    paths: Iterable[Path],
) -> tuple[tuple[Path, ...], ...]:
    """Return groups of config files whose names collide case-insensitively."""
    grouped: dict[str, list[Path]] = {}
    for path in paths:
        grouped.setdefault(path.stem.casefold(), []).append(path)
    return tuple(
        tuple(group)
        for group in grouped.values()
        if len(group) > 1
    )


def discover_instance_registry() -> InstanceRegistrySnapshot:
    """Discover valid TOML files without aborting on name conflicts."""
    paths = _config_files(configs_directory())
    valid_paths: list[Path] = []
    grouped: dict[str, list[Path]] = {}
    for path in paths:
        try:
            validate_instance_name(path.stem)
        except ValueError:
            continue
        valid_paths.append(path)
        grouped.setdefault(path.stem.casefold(), []).append(path)

    conflicts: list[tuple[Path, ...]] = []
    non_conflicting: list[Path] = []
    for key in sorted(grouped):
        group = tuple(sorted(grouped[key], key=lambda path: (path.name.casefold(), path.name)))
        if len(group) > 1:
            conflicts.append(group)
        else:
            non_conflicting.extend(group)

    return InstanceRegistrySnapshot(
        non_conflicting_paths=tuple(non_conflicting),
        conflicting_groups=tuple(conflicts),
    )


def resolve_instance_path(name: str) -> Path:
    """Resolve an existing named instance file without reading its TOML content."""
    validate_instance_name(name)
    directory = configs_directory()
    matches = tuple(
        path for path in _config_files(directory)
        if path.stem.casefold() == name.casefold()
    )
    if len(matches) > 1:
        raise ValueError(f"conflicting instance names for {name!r}")
    if not matches:
        raise FileNotFoundError(directory / f"{name}.toml")
    return matches[0]


def discover_instance_paths() -> tuple[Path, ...]:
    """Return candidate TOML files in deterministic filename order."""
    paths = _config_files(configs_directory())
    collisions = find_instance_name_collisions(paths)
    if collisions:
        names = ", ".join(
            "/".join(path.name for path in group)
            for group in collisions
        )
        raise ValueError(f"conflicting instance names: {names}")
    return paths
