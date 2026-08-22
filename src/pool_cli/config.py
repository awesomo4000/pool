"""Strict TOML inventory loading and starter creation."""

import os
import re
import tempfile
import tomllib
from contextlib import suppress
from pathlib import Path
from typing import Any

from pool_cli.errors import ConfigurationError
from pool_cli.models import ClassConfig, DatabaseConfig, PoolConfig, ResourceConfig, Scalar

DEFAULT_CONFIG_PATH = Path(".pool/pool.toml")

_STARTER_CONFIG = """# pool resource inventory
#
# Define one or more resource classes, then add resources belonging to them.
# Hook paths containing a slash are relative to this file.
#
# [database]
# auto_migrate = false

[classes]

# Example class:
# [classes.test-vm]
# default_ttl = "15m"
# stale_policy = "dirty"
# direct_ready_on_clean_release = false
# hook_timeout = "2m"
#
# [classes.test-vm.hooks]
# check = "../pool-hooks/check.sh"
# recycle = "../pool-hooks/recycle.sh"
#
# Example resource:
# [[resources]]
# id = "test-vm-01"
# class = "test-vm"
#
# [resources.metadata]
# host = "127.0.0.1"
# ssh_port = 2222
"""

_DURATION = re.compile(r"^([1-9][0-9]*)([smhd])$")
_DURATION_MULTIPLIER = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_TOP_LEVEL_KEYS = frozenset({"database", "classes", "resources"})
_CLASS_KEYS = frozenset(
    {"default_ttl", "stale_policy", "direct_ready_on_clean_release", "hook_timeout", "hooks"}
)
_DATABASE_KEYS = frozenset({"auto_migrate"})
_RESOURCE_KEYS = frozenset({"id", "class", "metadata"})
_HOOK_PHASES = frozenset(
    {"check", "recycle", "pre_lease", "post_release", "on_expire", "on_dead_holder"}
)


def parse_duration(value: str) -> int:
    """Parse a positive integer duration with an s/m/h/d suffix."""
    if not isinstance(value, str):
        raise ConfigurationError("duration must be a string such as 10m")
    match = _DURATION.fullmatch(value)
    if match is None:
        raise ConfigurationError(f"invalid duration: {value!r}")
    amount, unit = match.groups()
    return int(amount) * _DURATION_MULTIPLIER[unit]


def write_starter_config(path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """Atomically create a starter inventory without overwriting an existing file."""
    destination = path.expanduser().resolve()
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConfigurationError(f"cannot create config {destination}: {exc}") from exc

    temporary_path: Path | None = None
    try:
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=destination.parent,
                prefix=f".{destination.name}.",
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                stream.write(_STARTER_CONFIG)
        except OSError as exc:
            raise ConfigurationError(f"cannot create config {destination}: {exc}") from exc

        try:
            os.link(temporary_path, destination)
        except FileExistsError as exc:
            raise ConfigurationError(f"configuration already exists: {destination}") from exc
        except OSError as exc:
            raise ConfigurationError(f"cannot create config {destination}: {exc}") from exc
    finally:
        if temporary_path is not None:
            with suppress(OSError):
                temporary_path.unlink()
    return destination


def load_config(path: Path) -> PoolConfig:
    """Load and validate a pool inventory from TOML."""
    source = path.expanduser().resolve()
    try:
        with source.open("rb") as stream:
            raw = tomllib.load(stream)
    except OSError as exc:
        raise ConfigurationError(f"cannot read config {path}: {exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigurationError(f"invalid TOML in {path}: {exc}") from exc

    root = _mapping(raw, "configuration")
    _reject_unknown(root, _TOP_LEVEL_KEYS, "top-level option")
    database_options = _mapping(root.get("database", {}), "database")
    _reject_unknown(database_options, _DATABASE_KEYS, "unknown database option")
    auto_migrate = database_options.get("auto_migrate", False)
    if not isinstance(auto_migrate, bool):
        raise ConfigurationError("database auto_migrate must be a boolean")
    database = DatabaseConfig(auto_migrate=auto_migrate)
    raw_classes = _mapping(root.get("classes", {}), "classes")
    if not raw_classes:
        raise ConfigurationError("configuration must define at least one class")
    raw_resources = root.get("resources", [])
    if not isinstance(raw_resources, list):
        raise ConfigurationError("resources must be a list")
    if not raw_resources:
        raise ConfigurationError("configuration must define at least one resource")

    classes: dict[str, ClassConfig] = {}
    for name, value in raw_classes.items():
        if not isinstance(name, str) or not name.strip():
            raise ConfigurationError("class names must be nonempty strings")
        options = _mapping(value, f"class {name!r}")
        _reject_unknown(options, _CLASS_KEYS, "unknown class option")
        stale_policy = options.get("stale_policy", "dirty")
        if stale_policy != "dirty":
            raise ConfigurationError(f"class {name!r} stale_policy must be 'dirty'")
        direct_ready = options.get("direct_ready_on_clean_release", False)
        if not isinstance(direct_ready, bool):
            raise ConfigurationError(
                f"class {name!r} direct_ready_on_clean_release must be a boolean"
            )
        hook_timeout_raw = options.get("hook_timeout", "2m")
        if isinstance(hook_timeout_raw, bool) or not isinstance(hook_timeout_raw, (str, int)):
            raise ConfigurationError(f"class {name!r} hook_timeout must be a duration or integer")
        hook_timeout = (
            int(hook_timeout_raw)
            if isinstance(hook_timeout_raw, int)
            else parse_duration(hook_timeout_raw)
        )
        if hook_timeout <= 0:
            raise ConfigurationError(f"class {name!r} hook_timeout must be positive")
        hooks = _parse_hooks(options.get("hooks", {}), source.parent, name)
        classes[name] = ClassConfig(
            name=name,
            default_ttl_seconds=parse_duration(options.get("default_ttl", "10m")),
            stale_policy=stale_policy,
            direct_ready_on_clean_release=direct_ready,
            hook_timeout=hook_timeout,
            hooks=hooks,
        )

    resources: list[ResourceConfig] = []
    resource_ids: set[str] = set()
    for index, value in enumerate(raw_resources):
        options = _mapping(value, f"resource at index {index}")
        _reject_unknown(options, _RESOURCE_KEYS, "unknown resource option")
        resource_id = options.get("id")
        class_name = options.get("class")
        if not isinstance(resource_id, str) or not resource_id.strip():
            raise ConfigurationError(f"resource at index {index} has an invalid id")
        if resource_id in resource_ids:
            raise ConfigurationError(f"duplicate resource id: {resource_id}")
        if not isinstance(class_name, str) or class_name not in classes:
            raise ConfigurationError(
                f"resource {resource_id!r} references unknown class {class_name!r}"
            )
        metadata = _parse_metadata(options.get("metadata", {}), resource_id)
        resource_ids.add(resource_id)
        resources.append(ResourceConfig(resource_id, class_name, metadata))

    return PoolConfig(
        source=source,
        classes=classes,
        resources=tuple(resources),
        database=database,
    )


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigurationError(f"{label} must be a mapping")
    return value


def _reject_unknown(value: dict[str, Any], allowed: frozenset[str], label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ConfigurationError(f"{label}: {unknown[0]}")


def _parse_hooks(value: Any, base: Path, class_name: str) -> dict[str, str]:
    hooks = _mapping(value, f"hooks for class {class_name!r}")
    result: dict[str, str] = {}
    for phase, executable in hooks.items():
        if phase not in _HOOK_PHASES:
            raise ConfigurationError(f"unknown hook phase {phase!r} for class {class_name!r}")
        if not isinstance(executable, str) or not executable.strip():
            raise ConfigurationError(f"hook {phase!r} for class {class_name!r} must be executable")
        if "/" in executable:
            candidate = Path(executable).expanduser()
            if not candidate.is_absolute():
                candidate = base / candidate
            executable = str(candidate.resolve())
        result[phase] = executable
    return result


def _parse_metadata(value: Any, resource_id: str) -> dict[str, Scalar]:
    metadata = _mapping(value, f"metadata for resource {resource_id!r}")
    result: dict[str, Scalar] = {}
    for key, item in metadata.items():
        if not isinstance(key, str):
            raise ConfigurationError(f"metadata key for resource {resource_id!r} must be a string")
        if not isinstance(item, (str, int, float, bool)):
            raise ConfigurationError(f"metadata value for {resource_id!r}.{key} must be a scalar")
        result[key] = item
    return result
