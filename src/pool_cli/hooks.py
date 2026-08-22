"""Direct executable hook invocation and environment construction."""

import os
import re
import subprocess
from typing import Any

from pool_cli.database import Database
from pool_cli.models import HookResult

_SAFE_VARIABLE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_RESERVED = frozenset(
    {"POOL_DB", "POOL_EVENT_ID", "RESOURCE_ID", "RESOURCE_CLASS", "RESOURCE_STATE"}
)


def build_hook_environment(
    database: Database,
    event_id: str,
    resource: dict[str, Any],
    lease: dict[str, Any] | None = None,
) -> dict[str, str]:
    environment = os.environ.copy()
    environment.update(
        {
            "POOL_DB": str(database.path),
            "POOL_EVENT_ID": event_id,
            "RESOURCE_ID": str(resource["id"]),
            "RESOURCE_CLASS": str(resource["class_name"]),
            "RESOURCE_STATE": str(resource["state"]),
        }
    )
    for key, value in resource.get("metadata", {}).items():
        variable = key.upper()
        if _SAFE_VARIABLE.fullmatch(variable) is None or variable in _RESERVED:
            continue
        environment[variable] = _environment_value(value)
    if lease is not None:
        _add_lease_environment(environment, lease)
    return environment


def run_hook(
    executable: str,
    phase: str,
    environment: dict[str, str],
    *,
    timeout: int | None = None,
) -> HookResult:
    try:
        completed = subprocess.run(
            [executable, "--phase", phase],
            env=environment,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout
        captured = (
            raw.decode(errors="replace") if isinstance(raw, bytes) else raw or ""
        )
        return HookResult(
            exit_code=2,
            stdout=captured,
            stderr=f"hook timed out after {timeout}s",
        )
    except OSError as exc:
        return HookResult(exit_code=2, stdout="", stderr=str(exc))
    return HookResult(completed.returncode, completed.stdout, completed.stderr)


def _environment_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _add_lease_environment(environment: dict[str, str], lease: dict[str, Any]) -> None:
    fields = {
        "LEASE_ID": lease.get("id"),
        "LEASE_PURPOSE": lease.get("purpose"),
        "LEASE_RESULT": lease.get("result"),
        "LEASE_ARTIFACT": lease.get("artifact"),
    }
    holder = lease.get("holder", {})
    fields.update(
        {
            "HOLDER_USER": holder.get("user"),
            "HOLDER_HOST": holder.get("host"),
            "HOLDER_PID": holder.get("pid"),
            "HOLDER_UUID": holder.get("uuid"),
        }
    )
    environment.update({key: _environment_value(value) for key, value in fields.items()})
