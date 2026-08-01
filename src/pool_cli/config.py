"""Strict YAML inventory loading."""

import re
from pathlib import Path
from typing import Any

import yaml

from pool_cli.errors import ConfigurationError
from pool_cli.models import ClassConfig, PoolConfig, ResourceConfig, Scalar

_DURATION = re.compile(r"^([1-9][0-9]*)([smhd])$")
_DURATION_MULTIPLIER = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_TOP_LEVEL_KEYS = frozenset({"classes", "resources"})
_CLASS_KEYS = frozenset({"default_ttl", "stale_policy", "direct_ready_on_clean_release", "hooks"})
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


def load_config(path: Path) -> PoolConfig:
    """Load and validate a pool inventory from YAML."""
    source = path.expanduser().resolve()
    try:
        raw = yaml.safe_load(source.read_text())
    except OSError as exc:
        raise ConfigurationError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"invalid YAML in {path}: {exc}") from exc

    root = _mapping(raw, "configuration")
    _reject_unknown(root, _TOP_LEVEL_KEYS, "top-level option")
    raw_classes = _mapping(root.get("classes"), "classes")
    raw_resources = root.get("resources")
    if not isinstance(raw_resources, list):
        raise ConfigurationError("resources must be a list")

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
        hooks = _parse_hooks(options.get("hooks", {}), source.parent, name)
        classes[name] = ClassConfig(
            name=name,
            default_ttl_seconds=parse_duration(options.get("default_ttl", "10m")),
            stale_policy=stale_policy,
            direct_ready_on_clean_release=direct_ready,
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

    return PoolConfig(source=source, classes=classes, resources=tuple(resources))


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
        if item is not None and not isinstance(item, (str, int, float, bool)):
            raise ConfigurationError(f"metadata value for {resource_id!r}.{key} must be a scalar")
        result[key] = item
    return result
