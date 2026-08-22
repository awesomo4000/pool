"""Direct executable hook invocation and environment construction."""

import os
import re
import signal
import subprocess
import time
from contextlib import suppress
from typing import Any

from pool_cli.database import Database
from pool_cli.models import HookResult

_SAFE_VARIABLE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_RESERVED = frozenset(
    {"POOL_DB", "POOL_EVENT_ID", "RESOURCE_ID", "RESOURCE_CLASS", "RESOURCE_STATE"}
)

_HOOK_TERMINATION_GRACE_SECONDS = 5.0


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
        process = subprocess.Popen(
            [executable, "--phase", phase],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_process_group(process)
            stdout, stderr = process.communicate()
            timeout_message = f"hook timed out after {timeout}s"
            stderr = f"{stderr.rstrip()}\n{timeout_message}" if stderr else timeout_message
            return HookResult(exit_code=2, stdout=stdout, stderr=stderr)
    except OSError as exc:
        return HookResult(exit_code=2, stdout="", stderr=str(exc))
    return HookResult(process.returncode, stdout, stderr)


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)

    deadline = time.monotonic() + _HOOK_TERMINATION_GRACE_SECONDS
    while time.monotonic() < deadline:
        process.poll()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        time.sleep(0.01)

    with suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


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
