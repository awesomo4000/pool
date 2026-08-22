"""Machine-safe and human-readable output helpers."""

import json
import re
import shlex
from typing import Any

_MAX_STRUCTURED_PURPOSE_DEPTH = 100
_SAFE_VARIABLE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_REQUIRED_LEASE_FIELDS = (
    ("LEASE_ID", "lease_id"),
    ("RESOURCE_ID", "resource_id"),
    ("RESOURCE_CLASS", "resource_class"),
    ("EXPIRES_AT", "expires_at"),
    ("HOLDER_UUID", "holder_uuid"),
    ("POOL_DB", "pool_db"),
)


def render_lease_shell(lease: dict[str, Any]) -> str:
    """Render a lease as assignments safe for eval by a POSIX shell."""
    assignments = [(name, _shell_value(lease[key])) for name, key in _REQUIRED_LEASE_FIELDS]
    reserved = {name for name, _ in assignments}
    metadata = lease.get("metadata", {})
    for key in sorted(metadata):
        variable = key.upper()
        if _SAFE_VARIABLE.fullmatch(variable) is None or variable in reserved:
            continue
        assignments.append((variable, _shell_value(metadata[key])))
    return "\n".join(f"{key}={shlex.quote(value)}" for key, value in assignments) + "\n"


def render_json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def _shell_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def enrich_purpose(value: object) -> object:
    """Parse a purpose string as JSON when it encodes an object or array.

    Plain strings, numbers, booleans, and null are returned as-is so that
    ``--purpose "just a note"`` is never accidentally coerced.
    """
    if not isinstance(value, str):
        return value
    try:
        parsed = json.loads(value)
    except (json.JSONDecodeError, RecursionError, ValueError):
        return value
    if isinstance(parsed, (dict, list)) and _within_structured_purpose_depth(parsed):
        return parsed
    return value


def _within_structured_purpose_depth(value: dict[object, object] | list[object]) -> bool:
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if depth > _MAX_STRUCTURED_PURPOSE_DEPTH:
            return False
        if isinstance(item, dict):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            pending.extend((child, depth + 1) for child in item)
    return True
