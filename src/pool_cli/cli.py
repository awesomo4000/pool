"""Click command-line interface for pool."""

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import click

from pool_cli.config import (
    DEFAULT_CONFIG_PATH,
    load_config,
    parse_duration,
    write_starter_config,
)
from pool_cli.configuration import ConfigurationService
from pool_cli.database import Database
from pool_cli.errors import ConfigurationError, PoolError
from pool_cli.output import enrich_purpose, render_json, render_lease_shell
from pool_cli.service import PoolService

P = ParamSpec("P")
R = TypeVar("R")


class PoolGroup(click.Group):
    """Map domain failures to their stable process exit codes."""

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except PoolError as exc:
            click.echo(f"pool: {exc}", err=True)
            ctx.exit(exc.exit_code)
        except sqlite3.Error as exc:
            click.echo(f"pool: database error: {exc}", err=True)
            ctx.exit(1)


def db_option(function: Callable[P, R]) -> Callable[P, R]:
    option = click.option(
        "--db",
        "database_path",
        type=click.Path(path_type=Path, dir_okay=False),
        envvar="POOL_DB",
        default=Path(".pool/pool.sqlite"),
        show_default=True,
        help="Pool SQLite database.",
    )
    return option(function)


def json_option(function: Callable[P, R]) -> Callable[P, R]:
    return click.option("--json", "json_output", is_flag=True, help="Emit JSON.")(function)


def _duration_callback(
    _context: click.Context, parameter: click.Parameter, value: str | None
) -> int | None:
    if value is None:
        return None
    try:
        return parse_duration(value)
    except ConfigurationError as exc:
        raise click.BadParameter(str(exc), param=parameter) from None


@click.group(cls=PoolGroup, context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option()
def main() -> None:
    """Lease named resources from a local Unix pool."""


@main.group("db")
def database_group() -> None:
    """Inspect and upgrade the pool database schema."""


@database_group.command("version")
@db_option
@json_option
def database_version_command(database_path: Path, json_output: bool) -> None:
    """Report database and CLI schema versions without migrating."""
    result = Database(database_path).schema_status()
    message = (
        f"Database schema {result['current_version']}; CLI requires "
        f"{result['required_version']}; auto-migrate "
        f"{str(result['auto_migrate']).lower()}"
    )
    _emit(result, json_output, message)


@database_group.command("upgrade")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    help="Import database migration policy from TOML after upgrading.",
)
@db_option
@json_option
def database_upgrade_command(
    config_path: Path | None,
    database_path: Path,
    json_output: bool,
) -> None:
    """Explicitly upgrade the database to the latest schema."""
    auto_migrate = (
        load_config(config_path).database.auto_migrate if config_path is not None else None
    )
    result = Database(database_path).upgrade(auto_migrate=auto_migrate)
    action = "Upgraded" if result["migrated"] else "Database already uses"
    _emit(
        result,
        json_output,
        f"{action} schema {result['to_version']} in {Path(database_path).expanduser().resolve()}",
    )


@main.group("config")
def configuration_group() -> None:
    """Inspect and explicitly apply pool configuration."""


@configuration_group.command("show")
@db_option
@json_option
def configuration_show_command(database_path: Path, json_output: bool) -> None:
    """Show the effective configuration stored in SQLite."""
    result = ConfigurationService(Database(database_path)).show()
    click.echo(
        render_json(result) if json_output else _render_effective_config(result),
        nl=False,
    )


@configuration_group.command("diff")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    default=DEFAULT_CONFIG_PATH,
    show_default=True,
)
@db_option
@json_option
def configuration_diff_command(
    config_path: Path,
    database_path: Path,
    json_output: bool,
) -> None:
    """Show changes needed to apply TOML without writing them."""
    actions = ConfigurationService(Database(database_path)).plan(load_config(config_path))
    _emit_configuration_actions(actions, json_output)


@configuration_group.command("apply")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False, exists=True),
    default=DEFAULT_CONFIG_PATH,
    show_default=True,
)
@click.option("--dry-run", is_flag=True, help="Show the plan without writing it.")
@db_option
@json_option
def configuration_apply_command(
    config_path: Path,
    dry_run: bool,
    database_path: Path,
    json_output: bool,
) -> None:
    """Transactionally apply desired TOML configuration."""
    actions = ConfigurationService(Database(database_path)).apply(
        load_config(config_path),
        dry_run=dry_run,
    )
    _emit_configuration_actions(actions, json_output)


@configuration_group.command("set")
@click.argument("setting", type=click.Choice(["auto-migrate"]))
@click.argument("value", type=click.Choice(["true", "false"]))
@db_option
@json_option
def configuration_set_command(
    setting: str,
    value: str,
    database_path: Path,
    json_output: bool,
) -> None:
    """Set one effective database configuration value."""
    if setting != "auto-migrate":
        raise click.UsageError(f"unsupported setting: {setting}")
    result = ConfigurationService(Database(database_path)).set_auto_migrate(value == "true")
    _emit(
        result,
        json_output,
        f"Set database auto-migrate to {value}",
    )


@main.command("init")
@click.option(
    "--config",
    "config_path",
    type=click.Path(path_type=Path, dir_okay=False),
    default=DEFAULT_CONFIG_PATH,
    show_default=True,
)
@db_option
@json_option
def init_command(config_path: Path, database_path: Path, json_output: bool) -> None:
    """Create a starter TOML inventory or initialize its database."""
    if not config_path.expanduser().exists():
        created_path = write_starter_config(config_path)
        result = {
            "config": str(created_path),
            "created": True,
            "database": None,
        }
        _emit(
            result,
            json_output,
            f"Created starter config at {created_path}; edit it and run pool init again",
        )
        return

    config = load_config(config_path)
    database = Database(database_path)
    database.initialize(config)
    result = {
        "config": str(config.source),
        "database": str(database.path),
        "created": False,
        "classes": len(config.classes),
        "resources": len(config.resources),
    }
    _emit(result, json_output, f"Initialized {len(config.resources)} resources in {database.path}")


@main.command("status")
@click.option("--class", "class_name", help="Limit output to one resource class.")
@db_option
@json_option
def status_command(class_name: str | None, database_path: Path, json_output: bool) -> None:
    """Show resources and active leases."""
    rows = Database(database_path).status(class_name)
    if json_output:
        for row in rows:
            if row["expires_at"] is not None:
                row["ttl_remaining_seconds"] = _ttl_remaining_seconds(row["expires_at"])
        click.echo(render_json(rows), nl=False)
        return
    click.echo(
        _table(
            ("RESOURCE", "CLASS", "STATE", "LEASE", "EXPIRES", "TTL", "HEALTH"),
            [
                (
                    row["resource_id"],
                    row["resource_class"],
                    row["state"],
                    row["lease_id"] or "-",
                    row["expires_at"] or "-",
                    _format_ttl(row["expires_at"]) if row["expires_at"] else "-",
                    row["health"],
                )
                for row in rows
            ],
        )
    )


@main.command("lease")
@click.argument("class_name")
@click.option("--ttl", callback=_duration_callback, help="Lease TTL such as 10m.")
@click.option("--purpose", help="Human-readable lease purpose.")
@click.option("--wait", is_flag=True, help="Wait for a ready resource.")
@click.option("--timeout", callback=_duration_callback, help="Maximum wait such as 5m.")
@db_option
@json_option
def lease_command(
    class_name: str,
    ttl: int | None,
    purpose: str | None,
    wait: bool,
    timeout: int | None,
    database_path: Path,
    json_output: bool,
) -> None:
    """Acquire one ready resource from CLASS_NAME."""
    lease = PoolService(Database(database_path)).lease(
        class_name,
        ttl_seconds=ttl,
        purpose=purpose,
        wait=wait,
        timeout_seconds=timeout,
    )
    if json_output:
        lease["purpose"] = enrich_purpose(lease.get("purpose"))
    click.echo(render_json(lease) if json_output else render_lease_shell(lease), nl=False)


@main.command("renew")
@click.argument("lease_id")
@click.option("--ttl", callback=_duration_callback, help="New lease TTL such as 10m.")
@click.option("--force", is_flag=True, help="Bypass holder ownership.")
@db_option
@json_option
def renew_command(
    lease_id: str,
    ttl: int | None,
    force: bool,
    database_path: Path,
    json_output: bool,
) -> None:
    """Renew an active lease."""
    result = PoolService(Database(database_path)).renew(lease_id, ttl_seconds=ttl, force=force)
    _emit(result, json_output, f"Renewed {lease_id} until {result['expires_at']}")


@main.command("release")
@click.argument("lease_id")
@click.option(
    "--result",
    type=click.Choice(["clean", "dirty", "crashed", "failed", "dead"]),
    required=True,
)
@click.option("--artifact", type=click.Path(path_type=Path, dir_okay=False))
@click.option("--note")
@click.option("--force", is_flag=True, help="Bypass holder ownership.")
@db_option
@json_option
def release_command(
    lease_id: str,
    result: str,
    artifact: Path | None,
    note: str | None,
    force: bool,
    database_path: Path,
    json_output: bool,
) -> None:
    """Release an active lease."""
    released = PoolService(Database(database_path)).release(
        lease_id,
        result=result,
        artifact=str(artifact) if artifact is not None else None,
        note=note,
        force=force,
    )
    _emit(
        released,
        json_output,
        f"Released {lease_id}; resource is {released['resource_state']}",
    )


@main.command("reap")
@db_option
@json_option
def reap_command(database_path: Path, json_output: bool) -> None:
    """Expire stale leases and reclaim proven-dead holders."""
    results = PoolService(Database(database_path)).reap()
    _emit(results, json_output, f"Reaped {len(results)} leases")


@main.command("check")
@click.argument("resource_id", required=False)
@click.option("--class", "class_name", help="Check eligible resources in one class.")
@click.option("--all", "all_resources", is_flag=True, help="Check all eligible resources.")
@db_option
@json_option
def check_command(
    resource_id: str | None,
    class_name: str | None,
    all_resources: bool,
    database_path: Path,
    json_output: bool,
) -> None:
    """Run configured resource health checks."""
    if sum((resource_id is not None, class_name is not None, all_resources)) != 1:
        raise click.UsageError("select one RESOURCE_ID, --class, or --all")
    progress = None if json_output else _hook_progress
    results = PoolService(Database(database_path)).check(
        resource_id=resource_id,
        class_name=class_name,
        all_resources=all_resources,
        on_progress=progress,
    )
    _emit(results, json_output, f"Checked {len(results)} resources")


@main.command("recycle")
@click.argument("resource_id", required=False)
@click.option("--class", "class_name", help="Recycle resources in one class.")
@click.option("--dirty", is_flag=True, help="Select dirty class resources.")
@db_option
@json_option
def recycle_command(
    resource_id: str | None,
    class_name: str | None,
    dirty: bool,
    database_path: Path,
    json_output: bool,
) -> None:
    """Run configured recycle and check hooks."""
    if (resource_id is None) == (class_name is None):
        raise click.UsageError("select one RESOURCE_ID or --class")
    if class_name is not None and not dirty:
        raise click.UsageError("--class recycling requires --dirty")
    progress = None if json_output else _hook_progress
    results = PoolService(Database(database_path)).recycle(
        resource_id=resource_id,
        class_name=class_name,
        dirty=dirty,
        on_progress=progress,
    )
    _emit(results, json_output, f"Recycled {len(results)} resources")


@main.command("mark")
@click.argument("resource_id")
@click.argument("state", type=click.Choice(["ready", "dirty", "dead", "disabled"]))
@click.option("--force", is_flag=True, required=True, help="Confirm administrative override.")
@click.option("--note")
@db_option
@json_option
def mark_command(
    resource_id: str,
    state: str,
    force: bool,
    note: str | None,
    database_path: Path,
    json_output: bool,
) -> None:
    """Force a resource into an administrative state."""
    result = PoolService(Database(database_path)).mark(resource_id, state, note=note, force=force)
    _emit(result, json_output, f"Marked {resource_id} {state}")


@main.command("history")
@click.argument("resource_id", required=False)
@click.option("--resource", "resource_opt", help="Filter by resource id.")
@click.option("--lease", "lease_id", help="Filter by lease id.")
@db_option
@json_option
def history_command(
    resource_id: str | None,
    resource_opt: str | None,
    lease_id: str | None,
    database_path: Path,
    json_output: bool,
) -> None:
    """Show the append-only audit event history."""
    if resource_id is not None and resource_opt is not None:
        raise click.UsageError("pass RESOURCE_ID as argument or --resource, not both")
    effective_resource = resource_id or resource_opt
    rows = Database(database_path).history(resource_id=effective_resource, lease_id=lease_id)
    if json_output:
        for row in rows:
            details = row.get("details", {})
            if "purpose" in details:
                details["purpose"] = enrich_purpose(details["purpose"])
        click.echo(render_json(rows), nl=False)
        return
    click.echo(
        _table(
            ("TIMESTAMP", "EVENT", "RESOURCE", "LEASE", "RESULT", "NOTE"),
            [
                (
                    row["timestamp"],
                    row["event_type"],
                    row["resource_id"] or "-",
                    row["lease_id"] or "-",
                    row["result"] or "-",
                    row["note"] or "-",
                )
                for row in rows
            ],
        )
    )


def _emit(value: object, json_output: bool, human: str) -> None:
    click.echo(render_json(value), nl=False) if json_output else click.echo(human)


def _render_effective_config(value: dict[str, Any]) -> str:
    classes = value["classes"]
    resources = value["resources"]
    sections = [
        "DATABASE",
        _table(
            ("SETTING", "VALUE"),
            [
                (
                    "auto_migrate",
                    str(value["database"]["auto_migrate"]).lower(),
                )
            ],
        ),
        "",
        "CLASSES",
        _table(
            ("CLASS", "TTL", "STALE", "DIRECT_READY", "HOOK_TIMEOUT", "HOOKS"),
            [
                (
                    class_name,
                    item["default_ttl_seconds"],
                    item["stale_policy"],
                    str(item["direct_ready_on_clean_release"]).lower(),
                    item["hook_timeout"],
                    json.dumps(item["hooks"], sort_keys=True),
                )
                for class_name, item in classes.items()
            ],
        ),
        "",
        "RESOURCES",
        _table(
            ("RESOURCE", "CLASS", "STATE", "CONFIG_DISABLED", "METADATA"),
            [
                (
                    resource_id,
                    item["class_name"],
                    item["state"],
                    str(item["configuration_disabled"]).lower(),
                    json.dumps(item["metadata"], sort_keys=True),
                )
                for resource_id, item in resources.items()
            ],
        ),
    ]
    return "\n".join(sections) + "\n"


def _emit_configuration_actions(
    actions: list[dict[str, object]],
    json_output: bool,
) -> None:
    if json_output:
        click.echo(render_json(actions), nl=False)
        return
    if not actions:
        click.echo("Configuration is in sync")
        return
    for action in actions:
        operation = str(action["action"]).upper()
        target_type = action["target_type"]
        target_id = action["target_id"]
        details = action["details"]
        if operation == "DISABLE":
            click.echo(f"DISABLE {target_type} {target_id}: absent from TOML; history preserved")
        else:
            click.echo(
                f"{operation} {target_type} {target_id}: {json.dumps(details, sort_keys=True)}"
            )


def _table(headers: tuple[str, ...], rows: list[tuple[object, ...]]) -> str:
    text_rows = [tuple(str(value) for value in row) for row in rows]
    widths = [
        max([len(headers[index]), *(len(row[index]) for row in text_rows)])
        for index in range(len(headers))
    ]

    def format_row(row: tuple[str, ...]) -> str:
        return "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip()

    return "\n".join([format_row(headers), *(format_row(row) for row in text_rows)])


def _hook_progress(resource_id: str, index: int, total: int) -> None:
    """Write per-resource progress to stderr so stdout stays machine-clean."""
    click.echo(f"  [{index}/{total}] {resource_id}", err=True)


def _ttl_remaining_seconds(expires_at: str) -> int:
    """Return seconds until expiry, floored at zero."""
    expires = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    remaining = (expires - datetime.now(UTC)).total_seconds()
    return max(0, int(remaining))


def _format_ttl(expires_at: str) -> str:
    """Human-readable TTL remaining such as '3m 20s' or 'expired'."""
    seconds = _ttl_remaining_seconds(expires_at)
    if seconds <= 0:
        return "expired"
    parts: list[str] = []
    if seconds >= 3600:
        parts.append(f"{seconds // 3600}h")
        seconds %= 3600
    if seconds >= 60:
        parts.append(f"{seconds // 60}m")
        seconds %= 60
    if seconds > 0 or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)
