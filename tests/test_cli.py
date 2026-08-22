import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from pool_cli.cli import main
from tests.test_database import create_legacy_database


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


def write_config(tmp_path: Path, *, check_exit: int = 0) -> Path:
    check = tmp_path / "check.sh"
    check.write_text(f"#!/bin/sh\necho checked-$RESOURCE_ID\nexit {check_exit}\n")
    check.chmod(0o755)
    recycle = tmp_path / "recycle.sh"
    recycle.write_text("#!/bin/sh\necho recycled-$RESOURCE_ID\nexit 0\n")
    recycle.chmod(0o755)
    config = tmp_path / "pool.toml"
    config.write_text(
        f"""
[classes.vm]
default_ttl = "10m"

[classes.vm.hooks]
check = "{check}"
recycle = "{recycle}"

[[resources]]
id = "vm-01"
class = "vm"

[resources.metadata]
host = "127.0.0.1"
label = "value with spaces"
"unsafe-key" = "json-only"
"""
    )
    return config


def assignment(output: str, key: str) -> str:
    raw = dict(line.split("=", 1) for line in output.splitlines())[key]
    return shlex.split(raw)[0]


def initialize(runner: CliRunner, tmp_path: Path, *, check_exit: int = 0) -> tuple[Path, Path]:
    config = write_config(tmp_path, check_exit=check_exit)
    database = tmp_path / "pool.sqlite"
    result = runner.invoke(main, ["init", "--config", str(config), "--db", str(database), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["resources"] == 1
    return config, database


def test_help_lists_complete_command_set(runner: CliRunner) -> None:
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    for command in (
        "init",
        "status",
        "lease",
        "renew",
        "release",
        "reap",
        "check",
        "recycle",
        "mark",
        "db",
        "config",
        "history",
    ):
        assert command in result.output


def test_init_without_options_creates_default_starter_only(runner: CliRunner) -> None:
    with runner.isolated_filesystem():
        result = runner.invoke(main, ["init", "--json"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == {
            "config": str(Path(".pool/pool.toml").resolve()),
            "created": True,
            "database": None,
        }
        assert Path(".pool/pool.toml").exists()
        assert not Path(".pool/pool.sqlite").exists()


def test_second_default_init_uses_edited_starter(runner: CliRunner, tmp_path: Path) -> None:
    inventory = write_config(tmp_path).read_text()
    with runner.isolated_filesystem():
        first = runner.invoke(main, ["init"])
        assert first.exit_code == 0, first.output
        Path(".pool/pool.toml").write_text(inventory)

        second = runner.invoke(main, ["init", "--json"])

        assert second.exit_code == 0, second.output
        result = json.loads(second.output)
        assert result["config"] == str(Path(".pool/pool.toml").resolve())
        assert result["database"] == str(Path(".pool/pool.sqlite").resolve())
        assert result["created"] is False
        assert result["resources"] == 1
        assert Path(".pool/pool.sqlite").exists()


def test_init_scaffolds_explicit_missing_config(runner: CliRunner, tmp_path: Path) -> None:
    config = tmp_path / "custom" / "inventory.toml"
    database = tmp_path / "custom.sqlite"

    result = runner.invoke(
        main,
        ["init", "--config", str(config), "--db", str(database), "--json"],
    )

    assert result.exit_code == 0, result.output
    assert config.exists()
    assert not database.exists()
    assert json.loads(result.output)["config"] == str(config.resolve())


def test_db_option_overrides_environment(runner: CliRunner, tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.sqlite"
    environment = tmp_path / "environment.sqlite"
    result = runner.invoke(
        main,
        [
            "init",
            "--config",
            str(write_config(tmp_path)),
            "--db",
            str(explicit),
        ],
        env={"POOL_DB": str(environment)},
    )
    assert result.exit_code == 0, result.output
    assert explicit.exists()
    assert not environment.exists()


def test_environment_database_and_project_default(runner: CliRunner, tmp_path: Path) -> None:
    config = write_config(tmp_path)
    environment = tmp_path / "environment.sqlite"
    result = runner.invoke(
        main,
        ["init", "--config", str(config)],
        env={"POOL_DB": str(environment)},
    )
    assert result.exit_code == 0, result.output
    assert environment.exists()

    with runner.isolated_filesystem():
        local_config = Path("pool.toml")
        local_config.write_text(config.read_text())
        result = runner.invoke(main, ["init", "--config", str(local_config)])
        assert result.exit_code == 0, result.output
        assert Path(".pool/pool.sqlite").exists()


def test_empty_human_status_still_prints_header(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(main, ["status", "--class", "missing", "--db", str(database)])
    assert result.exit_code == 0, result.output
    assert result.output.startswith("RESOURCE")


def test_complete_lease_release_status_history_workflow(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)

    status = runner.invoke(main, ["status", "--db", str(database)])
    assert status.exit_code == 0
    assert "RESOURCE" in status.output
    assert "vm-01" in status.output

    leased = runner.invoke(
        main,
        [
            "lease",
            "vm",
            "--purpose",
            "integration test",
            "--ttl",
            "2m",
            "--db",
            str(database),
        ],
    )
    assert leased.exit_code == 0, leased.output
    lease_id = assignment(leased.output, "LEASE_ID")
    assert assignment(leased.output, "LABEL") == "value with spaces"
    assert "UNSAFE-KEY" not in leased.output

    renewed = runner.invoke(
        main,
        ["renew", lease_id, "--ttl", "3m", "--db", str(database), "--json"],
    )
    assert renewed.exit_code == 0, renewed.output
    assert json.loads(renewed.output)["ttl_seconds"] == 180

    released = runner.invoke(
        main,
        [
            "release",
            lease_id,
            "--result",
            "crashed",
            "--artifact",
            "/tmp/test-artifact",
            "--note",
            "test note",
            "--db",
            str(database),
            "--json",
        ],
    )
    assert released.exit_code == 0, released.output
    assert json.loads(released.output)["resource_state"] == "dirty"

    history = runner.invoke(main, ["history", "vm-01", "--db", str(database), "--json"])
    events = json.loads(history.output)
    assert history.exit_code == 0
    assert [event["event_type"] for event in events][-3:] == [
        "lease_acquired",
        "lease_renewed",
        "lease_released",
    ]


def test_eval_lease_can_be_renewed_from_the_same_shell(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    python = shlex.quote(sys.executable)
    db = shlex.quote(str(database))
    script = (
        f'eval "$({python} -m pool_cli lease vm --db {db})"; '
        f'{python} -m pool_cli renew "$LEASE_ID" --db {db}'
    )

    result = subprocess.run(
        ["sh", "-eu", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "Renewed" in result.stdout


def test_reap_reclaims_lease_after_invoking_script_exits(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = subprocess.run(
        [
            "sh",
            "-eu",
            "-c",
            f"{shlex.quote(sys.executable)} -m pool_cli lease vm "
            f"--db {shlex.quote(str(database))} --json; :",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr

    reaped = runner.invoke(main, ["reap", "--db", str(database), "--json"])
    assert reaped.exit_code == 0, reaped.output
    assert json.loads(reaped.output)[0]["lease_state"] == "reclaimed"


def test_reap_does_not_collapse_distinct_nested_shells(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    inner_script = (
        f"{shlex.quote(sys.executable)} -m pool_cli lease vm "
        f"--db {shlex.quote(str(database))} --json >/dev/null; :"
    )
    outer = subprocess.Popen(
        ["sh", "-c", 'sh -eu -c "$INNER_SCRIPT"; echo ready; sleep 10'],
        env={**os.environ, "INNER_SCRIPT": inner_script},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert outer.stdout is not None
        assert outer.stdout.readline().strip() == "ready"
        reaped = runner.invoke(main, ["reap", "--db", str(database), "--json"])
        assert reaped.exit_code == 0, reaped.output
        assert json.loads(reaped.output)[0]["lease_state"] == "reclaimed"
    finally:
        outer.terminate()
        outer.wait(timeout=5)


def test_json_lease_retains_unsafe_metadata(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(main, ["lease", "vm", "--db", str(database), "--json"])
    assert result.exit_code == 0
    assert json.loads(result.output)["metadata"]["unsafe-key"] == "json-only"


def test_mark_check_and_recycle_commands(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    marked = runner.invoke(
        main,
        [
            "mark",
            "vm-01",
            "dirty",
            "--force",
            "--note",
            "prepare test",
            "--db",
            str(database),
            "--json",
        ],
    )
    assert marked.exit_code == 0, marked.output

    checked = runner.invoke(main, ["check", "vm-01", "--db", str(database), "--json"])
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.output)[0]["resource_state"] == "ready"

    runner.invoke(main, ["mark", "vm-01", "dirty", "--force", "--db", str(database)])
    recycled = runner.invoke(main, ["recycle", "vm-01", "--db", str(database), "--json"])
    assert recycled.exit_code == 0, recycled.output
    assert json.loads(recycled.output)[0]["resource_state"] == "ready"


def test_reap_expires_stale_lease(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    leased = runner.invoke(main, ["lease", "vm", "--db", str(database)])
    lease_id = assignment(leased.output, "LEASE_ID")
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE leases SET expires_at = '2000-01-01T00:00:00Z' WHERE id = ?",
            (lease_id,),
        )

    reaped = runner.invoke(main, ["reap", "--db", str(database), "--json"])
    assert reaped.exit_code == 0, reaped.output
    assert json.loads(reaped.output)[0]["lease_state"] == "expired"


def test_specified_exit_codes(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    missing = runner.invoke(main, ["renew", "missing", "--db", str(database)])
    assert missing.exit_code == 4

    leased = runner.invoke(main, ["lease", "vm", "--db", str(database)])
    lease_id = assignment(leased.output, "LEASE_ID")
    unavailable = runner.invoke(main, ["lease", "vm", "--db", str(database)])
    assert unavailable.exit_code == 3

    python = shlex.quote(sys.executable)
    db = shlex.quote(str(database))
    not_owned = subprocess.run(
        [
            "sh",
            "-c",
            f"{python} -m pool_cli renew {shlex.quote(lease_id)} --db {db}; "
            "status=$?; exit $status",
        ],
        capture_output=True,
        text=True,
        check=False,
        start_new_session=True,
    )
    assert not_owned.returncode == 5

    released = runner.invoke(
        main,
        ["release", lease_id, "--result", "dirty", "--force", "--db", str(database)],
    )
    assert released.exit_code == 0
    conflict = runner.invoke(main, ["renew", lease_id, "--force", "--db", str(database)])
    assert conflict.exit_code == 7


def test_hook_failure_uses_exit_code_six(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path, check_exit=10)
    result = runner.invoke(main, ["check", "vm-01", "--db", str(database)])
    assert result.exit_code == 6
    assert "exit code 10" in result.output


@pytest.mark.parametrize(
    "arguments",
    [
        ["lease", "vm", "--ttl", "bad"],
        ["check", "vm-01", "--all"],
        ["recycle", "vm-01", "--class", "vm"],
    ],
)
def test_invalid_arguments_use_exit_code_two(
    runner: CliRunner, tmp_path: Path, arguments: list[str]
) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(main, [*arguments, "--db", str(database)])
    assert result.exit_code == 2


def test_status_human_shows_ttl_column(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    runner.invoke(main, ["lease", "vm", "--ttl", "5m", "--db", str(database)])
    result = runner.invoke(main, ["status", "--db", str(database)])
    assert result.exit_code == 0
    lines = result.output.splitlines()
    header = lines[0]
    leased_line = next(line for line in lines if "leased" in line)
    ttl = leased_line[header.index("TTL") : header.index("HEALTH")].strip()
    assert re.fullmatch(r"(?:[0-4]m(?: [0-5]?\d?s)?|[0-9]+s)", ttl)


def test_status_json_includes_ttl_remaining_seconds(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    runner.invoke(main, ["lease", "vm", "--ttl", "5m", "--db", str(database)])
    result = runner.invoke(main, ["status", "--db", str(database), "--json"])
    rows = json.loads(result.output)
    leased = next(row for row in rows if row["state"] == "leased")
    assert "ttl_remaining_seconds" in leased
    assert 0 < leased["ttl_remaining_seconds"] <= 300


def test_lease_json_purpose_parsed_as_object(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(
        main,
        [
            "lease",
            "vm",
            "--ttl",
            "5m",
            "--purpose",
            '{"job_id": "job-123", "client": "worker"}',
            "--db",
            str(database),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    lease = json.loads(result.output)
    assert lease["purpose"] == {"job_id": "job-123", "client": "worker"}


def test_lease_plain_purpose_stays_string(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(
        main,
        [
            "lease",
            "vm",
            "--ttl",
            "5m",
            "--purpose",
            "routine maintenance",
            "--db",
            str(database),
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    lease = json.loads(result.output)
    assert lease["purpose"] == "routine maintenance"


def test_history_resource_option_filters(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(
        main, ["history", "--resource", "vm-01", "--db", str(database), "--json"]
    )
    assert result.exit_code == 0
    events = json.loads(result.output)
    assert all(e["resource_id"] == "vm-01" for e in events)


def test_history_combined_resource_and_lease_filters(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    leased = runner.invoke(main, ["lease", "vm", "--ttl", "5m", "--db", str(database), "--json"])
    lease_id = json.loads(leased.output)["lease_id"]
    result = runner.invoke(
        main,
        ["history", "--resource", "vm-01", "--lease", lease_id, "--db", str(database), "--json"],
    )
    assert result.exit_code == 0
    events = json.loads(result.output)
    assert len(events) >= 1
    assert all(e["resource_id"] == "vm-01" for e in events)
    assert all(e["lease_id"] == lease_id for e in events)


def test_history_positional_arg_backward_compatible(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    result = runner.invoke(main, ["history", "vm-01", "--db", str(database), "--json"])
    assert result.exit_code == 0
    events = json.loads(result.output)
    assert all(e["resource_id"] == "vm-01" for e in events)


def test_recycle_progress_reports_resources_on_stderr(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)
    # Mark dirty so recycle has work to do
    runner.invoke(main, ["mark", "vm-01", "dirty", "--force", "--db", str(database)])
    result = runner.invoke(
        main, ["recycle", "--class", "vm", "--dirty", "--db", str(database)], catch_exceptions=False
    )
    assert result.exit_code == 0, result.output
    # Progress goes to stderr; CliRunner mixes output but the format should be present
    assert "[1/1] vm-01" in result.output


def test_db_version_reports_legacy_schema_without_migrating(
    runner: CliRunner, tmp_path: Path
) -> None:
    database = tmp_path / "pool.sqlite"
    create_legacy_database(database, auto_migrate=True)

    result = runner.invoke(main, ["db", "version", "--db", str(database), "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "current_version": 1,
        "required_version": 2,
        "auto_migrate": True,
    }
    with sqlite3.connect(database) as connection:
        assert "hook_timeout" not in {
            row[1] for row in connection.execute("PRAGMA table_info(classes)")
        }


def test_db_upgrade_migrates_legacy_schema(runner: CliRunner, tmp_path: Path) -> None:
    database = tmp_path / "pool.sqlite"
    create_legacy_database(database)

    result = runner.invoke(main, ["db", "upgrade", "--db", str(database), "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "from_version": 1,
        "to_version": 2,
        "migrated": True,
        "auto_migrate": False,
    }
    assert runner.invoke(main, ["db", "version", "--db", str(database)]).exit_code == 0


def test_db_upgrade_imports_auto_migrate_policy(runner: CliRunner, tmp_path: Path) -> None:
    config = write_config(tmp_path)
    text = config.read_text()
    config.write_text("[database]\nauto_migrate = true\n\n" + text)
    database = tmp_path / "pool.sqlite"
    create_legacy_database(database)

    result = runner.invoke(
        main,
        [
            "db",
            "upgrade",
            "--db",
            str(database),
            "--config",
            str(config),
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["auto_migrate"] is True
    assert (
        json.loads(runner.invoke(main, ["db", "version", "--db", str(database), "--json"]).output)[
            "auto_migrate"
        ]
        is True
    )


def test_schema_mismatch_error_names_manual_upgrade_command(
    runner: CliRunner, tmp_path: Path
) -> None:
    database = tmp_path / "pool database.sqlite"
    create_legacy_database(database)

    result = runner.invoke(main, ["status", "--db", str(database)])

    assert result.exit_code == 1
    assert "automatic migration is disabled" in result.output
    assert f"pool db upgrade --db '{database}'" in result.output


def test_config_show_json_reports_effective_database_config(
    runner: CliRunner, tmp_path: Path
) -> None:
    _, database = initialize(runner, tmp_path)

    result = runner.invoke(main, ["config", "show", "--db", str(database), "--json"])

    assert result.exit_code == 0, result.output
    shown = json.loads(result.output)
    assert shown["database"] == {"auto_migrate": False}
    assert shown["classes"]["vm"]["hooks"]["check"].endswith("check.sh")
    assert shown["resources"]["vm-01"]["metadata"]["host"] == "127.0.0.1"


def test_config_apply_dry_run_and_apply_make_disable_explicit(
    runner: CliRunner, tmp_path: Path
) -> None:
    config = write_config(tmp_path)
    desired = tmp_path / "desired.toml"
    desired.write_text(config.read_text())
    config.write_text(
        config.read_text()
        + """

[[resources]]
id = "vm-02"
class = "vm"
"""
    )
    database = tmp_path / "pool.sqlite"
    initialized = runner.invoke(
        main,
        ["init", "--config", str(config), "--db", str(database)],
    )
    assert initialized.exit_code == 0, initialized.output

    diff = runner.invoke(
        main,
        [
            "config",
            "diff",
            "--config",
            str(desired),
            "--db",
            str(database),
            "--json",
        ],
    )
    dry_run = runner.invoke(
        main,
        [
            "config",
            "apply",
            "--config",
            str(desired),
            "--db",
            str(database),
            "--dry-run",
        ],
    )

    assert diff.exit_code == 0, diff.output
    assert json.loads(diff.output)[0]["action"] == "disable"
    assert "DISABLE resource vm-02" in dry_run.output
    assert "absent from TOML" in dry_run.output
    assert "history preserved" in dry_run.output
    before = json.loads(runner.invoke(main, ["status", "--db", str(database), "--json"]).output)
    assert next(row for row in before if row["resource_id"] == "vm-02")["state"] == "ready"

    applied = runner.invoke(
        main,
        [
            "config",
            "apply",
            "--config",
            str(desired),
            "--db",
            str(database),
        ],
    )

    assert applied.exit_code == 0, applied.output
    assert "DISABLE resource vm-02" in applied.output
    after = json.loads(runner.invoke(main, ["status", "--db", str(database), "--json"]).output)
    assert next(row for row in after if row["resource_id"] == "vm-02")["state"] == "disabled"


def test_config_set_auto_migrate_updates_database_policy(runner: CliRunner, tmp_path: Path) -> None:
    _, database = initialize(runner, tmp_path)

    result = runner.invoke(
        main,
        ["config", "set", "auto-migrate", "true", "--db", str(database), "--json"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"auto_migrate": True}
    version = runner.invoke(main, ["db", "version", "--db", str(database), "--json"])
    assert json.loads(version.output)["auto_migrate"] is True
