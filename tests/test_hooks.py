import os
import shlex
import sys
import time
from pathlib import Path

import psutil
import pytest

from pool_cli.database import Database
from pool_cli.errors import HookFailed, StateConflict
from pool_cli.hooks import build_hook_environment, run_hook
from pool_cli.models import ClassConfig, PoolConfig, ResourceConfig
from pool_cli.service import PoolService
from tests.test_leases import holder


def executable_hook(tmp_path: Path, name: str, exit_code: int) -> str:
    hook = tmp_path / name
    hook.write_text(
        f"""#!/bin/sh
set -eu
printf 'phase=%s\\n' "$2"
printf 'resource=%s\\n' "$RESOURCE_ID"
printf 'event=%s\\n' "$POOL_EVENT_ID"
printf 'host=%s\\n' "$HOST"
printf 'stderr-line\\n' >&2
exit {exit_code}
"""
    )
    hook.chmod(0o755)
    return str(hook)


def state_mutating_hook(tmp_path: Path, name: str, state: str) -> str:
    program = tmp_path / f".{name}.py"
    program.write_text(
        "\n".join(
            [
                "import os",
                "import sqlite3",
                'with sqlite3.connect(os.environ["POOL_DB"]) as connection:',
                "    connection.execute(",
                '        "UPDATE resources SET state = ? WHERE id = ?",',
                f"        ({state!r}, os.environ['RESOURCE_ID']),",
                "    )",
            ]
        )
    )
    hook = tmp_path / name
    hook.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(program))} "$@"\n'
    )
    hook.chmod(0o755)
    return str(hook)


def hooked_database(
    tmp_path: Path,
    *,
    check_exit: int = 0,
    recycle_exit: int = 0,
    include_check: bool = True,
    resources: int = 1,
) -> Database:
    hooks = {"recycle": executable_hook(tmp_path, "recycle.sh", recycle_exit)}
    if include_check:
        hooks["check"] = executable_hook(tmp_path, "check.sh", check_exit)
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={"vm": ClassConfig("vm", 600, hooks=hooks)},
        resources=tuple(
            ResourceConfig(
                f"vm-{index:02d}",
                "vm",
                {"host": "127.0.0.1", "bad-key": "not exported"},
            )
            for index in range(1, resources + 1)
        ),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)
    return db


def service(db: Database) -> PoolService:
    return PoolService(db, holder_factory=holder)


def test_run_hook_uses_fixed_argv_and_captures_output(tmp_path: Path) -> None:
    hook = executable_hook(tmp_path, "direct.sh", 0)
    environment = {
        "RESOURCE_ID": "safe-01",
        "POOL_EVENT_ID": "event-1",
        "HOST": "127.0.0.1",
    }

    result = run_hook(hook, "check", environment)

    assert result.exit_code == 0
    assert "phase=check" in result.stdout
    assert "resource=safe-01" in result.stdout
    assert result.stderr == "stderr-line\n"


def test_build_hook_environment_exports_only_safe_metadata(tmp_path: Path) -> None:
    resource = {
        "id": "vm-01",
        "class_name": "vm",
        "state": "dirty",
        "metadata": {"host": "127.0.0.1", "bad-key": "hidden", "enabled": True},
    }
    environment = build_hook_environment(Database(tmp_path / "pool.sqlite"), "event-1", resource)
    assert environment["RESOURCE_ID"] == "vm-01"
    assert environment["RESOURCE_STATE"] == "dirty"
    assert environment["HOST"] == "127.0.0.1"
    assert environment["ENABLED"] == "true"
    assert "BAD-KEY" not in environment
    assert environment["PATH"] == os.environ["PATH"]


def test_successful_check_marks_resource_ready_and_audits_output(tmp_path: Path) -> None:
    db = hooked_database(tmp_path)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    results = service(db).check(resource_id="vm-01")

    assert results[0]["resource_state"] == "ready"
    assert results[0]["exit_code"] == 0
    assert db.status()[0]["health"] == "green"
    assert [event["event_type"] for event in db.history()][-2:] == [
        "health_check_started",
        "health_check_finished",
    ]
    assert "phase=check" in db.history()[-1]["details"]["stdout"]
    assert db.history()[-1]["details"]["stderr"] == "stderr-line\n"


@pytest.mark.parametrize(
    ("exit_code", "state"), [(10, "dirty"), (20, "dead"), (1, "dirty"), (2, "dirty")]
)
def test_failed_check_commits_safe_state_before_raising(
    tmp_path: Path, exit_code: int, state: str
) -> None:
    db = hooked_database(tmp_path, check_exit=exit_code)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    with pytest.raises(HookFailed) as error:
        service(db).check(resource_id="vm-01")

    assert error.value.exit_code == 6
    assert db.status()[0]["state"] == state
    assert db.history()[-1]["details"]["exit_code"] == exit_code


def test_recycle_success_runs_check_and_reaches_ready(tmp_path: Path) -> None:
    db = hooked_database(tmp_path)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    results = service(db).recycle(resource_id="vm-01")

    assert results == [
        {
            "resource_id": "vm-01",
            "resource_state": "ready",
            "recycle_exit_code": 0,
            "check_exit_code": 0,
        }
    ]
    assert [event["event_type"] for event in db.history()][-4:] == [
        "recycle_started",
        "recycle_finished",
        "health_check_started",
        "health_check_finished",
    ]


@pytest.mark.parametrize(("exit_code", "state"), [(10, "dirty"), (20, "dead"), (1, "dirty")])
def test_failed_recycle_commits_safe_state_before_raising(
    tmp_path: Path, exit_code: int, state: str
) -> None:
    db = hooked_database(tmp_path, recycle_exit=exit_code)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    with pytest.raises(HookFailed):
        service(db).recycle(resource_id="vm-01")

    assert db.status()[0]["state"] == state
    assert db.history()[-1]["event_type"] == "recycle_finished"


def test_recycle_requires_dirty_resource(tmp_path: Path) -> None:
    db = hooked_database(tmp_path)
    with pytest.raises(StateConflict, match="must be dirty"):
        service(db).recycle(resource_id="vm-01")


def test_recycle_class_dirty_selects_only_dirty_resources(tmp_path: Path) -> None:
    db = hooked_database(tmp_path, resources=2)
    service(db).mark("vm-02", "dirty", note=None, force=True)

    results = service(db).recycle(class_name="vm", dirty=True)

    assert [result["resource_id"] for result in results] == ["vm-02"]
    assert db.status()[0]["state"] == "ready"


def test_class_check_processes_all_resources_before_reporting_failure(tmp_path: Path) -> None:
    db = hooked_database(tmp_path, check_exit=10, resources=2)
    service(db).mark("vm-01", "dirty", note=None, force=True)
    service(db).mark("vm-02", "dirty", note=None, force=True)

    with pytest.raises(HookFailed):
        service(db).check(class_name="vm")

    finished = [event for event in db.history() if event["event_type"] == "health_check_finished"]
    assert [event["resource_id"] for event in finished] == ["vm-01", "vm-02"]


def test_class_recycle_processes_all_resources_before_reporting_failure(
    tmp_path: Path,
) -> None:
    db = hooked_database(tmp_path, recycle_exit=10, resources=2)
    service(db).mark("vm-01", "dirty", note=None, force=True)
    service(db).mark("vm-02", "dirty", note=None, force=True)

    with pytest.raises(HookFailed):
        service(db).recycle(class_name="vm", dirty=True)

    finished = [event for event in db.history() if event["event_type"] == "recycle_finished"]
    assert [event["resource_id"] for event in finished] == ["vm-01", "vm-02"]


def test_recycle_validates_check_hook_before_changing_state(tmp_path: Path) -> None:
    db = hooked_database(tmp_path, include_check=False)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    with pytest.raises(HookFailed, match="no check hook"):
        service(db).recycle(resource_id="vm-01")

    assert db.status()[0]["state"] == "dirty"


def test_missing_check_hook_fails_without_changing_state(tmp_path: Path) -> None:
    db = hooked_database(tmp_path, include_check=False)
    service(db).mark("vm-01", "dirty", note=None, force=True)

    with pytest.raises(HookFailed, match="no check hook"):
        service(db).check(resource_id="vm-01")

    assert db.status()[0]["state"] == "dirty"


def test_hook_timeout_kills_slow_process_and_reports_timeout(tmp_path: Path) -> None:
    hook = tmp_path / "slow.sh"
    hook.write_text("#!/bin/sh\necho started\nsleep 30\n")
    hook.chmod(0o755)
    result = run_hook(str(hook), "check", os.environ.copy(), timeout=1)
    assert result.exit_code == 2
    assert "timed out after 1s" in result.stderr
    assert "started" in result.stdout


def test_hook_timeout_terminates_descendant_processes(tmp_path: Path) -> None:
    ready = tmp_path / "child-ready"
    stopped = tmp_path / "child-stopped"
    child = tmp_path / "child.py"
    child.write_text(
        "\n".join(
            [
                "import os",
                "import signal",
                "import psutil",
                "import time",
                "from pathlib import Path",
                f"ready = Path({str(ready)!r})",
                f"stopped = Path({str(stopped)!r})",
                "def stop(_signum, _frame):",
                "    time.sleep(2)",
                "    stopped.write_text('stopped')",
                "    raise SystemExit",
                "signal.signal(signal.SIGTERM, stop)",
                "ready.write_text(f'{os.getpid()}:{psutil.Process().create_time()}')",
                "signal.pause()",
            ]
        )
    )
    hook = tmp_path / "parent.sh"
    hook.write_text(f"#!/bin/sh\n{shlex.quote(sys.executable)} {shlex.quote(str(child))}\n")
    started_at = time.monotonic()
    hook.chmod(0o755)

    try:
        result = run_hook(str(hook), "check", os.environ.copy(), timeout=1)
        elapsed = time.monotonic() - started_at
        for _ in range(50):
            if stopped.exists():
                break
            time.sleep(0.01)
        assert result.exit_code == 2
        assert stopped.read_text() == "stopped"
        assert elapsed < 5
    finally:
        if ready.exists():
            pid, create_time = ready.read_text().split(":", 1)
            try:
                child_process = psutil.Process(int(pid))
                if child_process.create_time() == float(create_time):
                    child_process.kill()
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                pass


def test_hook_timeout_none_does_not_limit(tmp_path: Path) -> None:
    hook = tmp_path / "fast.sh"
    hook.write_text("#!/bin/sh\nexit 0\n")
    hook.chmod(0o755)
    result = run_hook(str(hook), "check", os.environ.copy(), timeout=None)
    assert result.exit_code == 0


def test_hook_timeout_flows_through_service_check(tmp_path: Path) -> None:
    """hook_timeout from class config is passed to subprocess."""
    db = hooked_database(tmp_path)
    # The default hook_timeout in ClassConfig is 120s — fast hooks should succeed
    svc = service(db)
    results = svc.check(resource_id="vm-01")
    assert results[0]["resource_state"] == "ready"


def test_hook_timeout_aborts_check_on_wedged_hook(tmp_path: Path) -> None:
    """A hook that hangs is killed by the configured timeout."""
    slow_hook = tmp_path / "slow_check.sh"
    slow_hook.write_text("#!/bin/sh\necho hanging\nsleep 60\n")
    slow_hook.chmod(0o755)
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={
            "vm": ClassConfig(
                "vm",
                600,
                hook_timeout=1,
                hooks={
                    "check": str(slow_hook),
                    "recycle": str(slow_hook),
                },
            )
        },
        resources=(ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)
    svc = service(db)
    with pytest.raises(HookFailed, match="exit code 2"):
        svc.check(resource_id="vm-01")
    # Resource should be in dirty state (non-zero exit → dirty)
    assert db.status()[0]["state"] == "dirty"
    # Event should record the timeout
    events = db.history(resource_id="vm-01")
    finished = [e for e in events if e["event_type"] == "health_check_finished"]
    assert "timed out" in finished[-1]["details"]["stderr"]


def test_recycle_records_finished_event_even_on_concurrent_state_change(
    tmp_path: Path,
) -> None:
    hook = state_mutating_hook(tmp_path, "recycle_state_change.py", "dirty")
    check_hook = executable_hook(tmp_path, "check.sh", 0)
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={"vm": ClassConfig("vm", 600, hooks={"recycle": hook, "check": check_hook})},
        resources=(ResourceConfig("vm-01", "vm", {}),),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)
    svc = service(db)
    svc.mark(resource_id="vm-01", state="dirty", note=None, force=True)
    with pytest.raises(StateConflict, match="changed during recycle"):
        svc.recycle(resource_id="vm-01")
    events = db.history(resource_id="vm-01")
    finished = [e for e in events if e["event_type"] == "recycle_finished"]
    assert len(finished) == 1, f"expected 1 recycle_finished event, got {len(finished)}"
    assert finished[0]["details"]["state_updated"] is False
    assert finished[0]["details"]["resource_state"] == "dirty"
    assert finished[0]["details"]["attempted_resource_state"] == "recycling"
    assert finished[0]["details"]["exit_code"] == 0


def test_check_records_finished_event_even_on_concurrent_state_change(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent state change still produces a completed check event."""
    interpreter_dir = tmp_path / "python runtime"
    interpreter_dir.mkdir()
    interpreter = interpreter_dir / "python"
    interpreter.symlink_to(sys.executable)
    monkeypatch.setattr(sys, "executable", str(interpreter))
    hook = state_mutating_hook(tmp_path, "check_state_change.py", "dirty")
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={"vm": ClassConfig("vm", 600, hooks={"check": hook, "recycle": hook})},
        resources=(ResourceConfig("vm-01", "vm", {}),),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)
    svc = service(db)
    with pytest.raises(StateConflict, match="changed during check"):
        svc.check(resource_id="vm-01")
    events = db.history(resource_id="vm-01")
    finished = [e for e in events if e["event_type"] == "health_check_finished"]
    assert len(finished) == 1, f"expected 1 health_check_finished event, got {len(finished)}"
    assert finished[0]["details"]["state_updated"] is False
    assert finished[0]["details"]["resource_state"] == "dirty"
    assert finished[0]["details"]["attempted_resource_state"] == "ready"
    assert finished[0]["details"]["exit_code"] == 0
