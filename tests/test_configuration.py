from pathlib import Path

import pytest

from pool_cli.configuration import ConfigurationService
from pool_cli.database import Database, utc_now
from pool_cli.errors import StateConflict
from pool_cli.models import ClassConfig, DatabaseConfig, PoolConfig, ResourceConfig


def inventory(
    tmp_path: Path,
    *,
    auto_migrate: bool = False,
    resources: tuple[ResourceConfig, ...] | None = None,
    class_name: str = "vm",
    default_ttl: int = 600,
    hooks: dict[str, str] | None = None,
) -> PoolConfig:
    return PoolConfig(
        source=tmp_path / "pool.toml",
        classes={
            class_name: ClassConfig(
                class_name,
                default_ttl,
                hook_timeout=120,
                hooks=hooks or {"check": "/tmp/check"},
            )
        },
        resources=resources
        if resources is not None
        else (
            ResourceConfig("vm-01", class_name, {"host": "127.0.0.1"}),
            ResourceConfig("vm-02", class_name, {"host": "127.0.0.2"}),
        ),
        database=DatabaseConfig(auto_migrate=auto_migrate),
    )


def initialized(tmp_path: Path) -> tuple[Database, PoolConfig, ConfigurationService]:
    config = inventory(tmp_path)
    database = Database(tmp_path / "pool.sqlite")
    database.initialize(config)
    return database, config, ConfigurationService(database)


def action_for(
    actions: list[dict[str, object]], action: str, target_type: str, target_id: str
) -> dict[str, object]:
    return next(
        item
        for item in actions
        if item["action"] == action
        and item["target_type"] == target_type
        and item["target_id"] == target_id
    )


def test_show_returns_effective_database_configuration(tmp_path: Path) -> None:
    _, config, service = initialized(tmp_path)

    shown = service.show()

    assert shown["database"] == {"auto_migrate": False}
    assert shown["classes"]["vm"]["default_ttl_seconds"] == 600
    assert shown["classes"]["vm"]["hooks"] == {"check": "/tmp/check"}
    assert shown["resources"]["vm-01"] == {
        "class_name": "vm",
        "state": "ready",
        "health": "unknown",
        "metadata": {"host": "127.0.0.1"},
        "configuration_disabled": False,
        "active_lease": False,
    }
    assert service.plan(config) == []


def test_apply_updates_policy_class_hooks_and_metadata(tmp_path: Path) -> None:
    _, _, service = initialized(tmp_path)
    desired = inventory(
        tmp_path,
        auto_migrate=True,
        default_ttl=900,
        hooks={"check": "/tmp/new-check", "recycle": "/tmp/recycle"},
        resources=(
            ResourceConfig("vm-01", "vm", {"host": "127.0.0.10", "port": 2222}),
            ResourceConfig("vm-02", "vm", {"host": "127.0.0.2"}),
        ),
    )

    actions = service.apply(desired)

    action_for(actions, "update", "database", "auto_migrate")
    action_for(actions, "update", "class", "vm")
    action_for(actions, "update", "resource", "vm-01")
    shown = service.show()
    assert shown["database"] == {"auto_migrate": True}
    assert shown["classes"]["vm"]["default_ttl_seconds"] == 900
    assert shown["classes"]["vm"]["hooks"] == {
        "check": "/tmp/new-check",
        "recycle": "/tmp/recycle",
    }
    assert shown["resources"]["vm-01"]["metadata"] == {
        "host": "127.0.0.10",
        "port": 2222,
    }
    assert service.plan(desired) == []


def test_apply_dry_run_reports_disable_without_writing(tmp_path: Path) -> None:
    database, _, service = initialized(tmp_path)
    desired = inventory(
        tmp_path,
        resources=(ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),),
    )

    actions = service.apply(desired, dry_run=True)

    disabled = action_for(actions, "disable", "resource", "vm-02")
    assert disabled["details"] == {
        "reason": "absent from TOML",
        "history_preserved": True,
    }
    assert database.status("vm")[1]["state"] == "ready"


def test_apply_disables_absent_resource_and_reintroduction_makes_it_dirty(
    tmp_path: Path,
) -> None:
    database, _, service = initialized(tmp_path)
    without_second = inventory(
        tmp_path,
        resources=(ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),),
    )

    service.apply(without_second)

    assert database.status("vm")[1]["state"] == "disabled"
    assert service.show()["resources"]["vm-02"]["configuration_disabled"] is True
    assert service.plan(without_second) == []
    disabled_event = database.history(resource_id="vm-02")[-1]
    assert disabled_event["event_type"] == "config_resource_disabled"
    assert disabled_event["details"]["reason"] == "absent from TOML"

    reintroduced = inventory(
        tmp_path,
        resources=(
            ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),
            ResourceConfig("vm-02", "vm", {"host": "127.0.0.20"}),
        ),
    )
    actions = service.apply(reintroduced)

    action_for(actions, "enable_dirty", "resource", "vm-02")
    assert database.status("vm")[1]["state"] == "dirty"
    assert service.show()["resources"]["vm-02"]["configuration_disabled"] is False
    assert service.show()["resources"]["vm-02"]["metadata"] == {"host": "127.0.0.20"}
    assert service.plan(reintroduced) == []
    assert database.history(resource_id="vm-02")[-1]["event_type"] == (
        "config_resource_enabled_dirty"
    )


def test_apply_rejects_active_lease_with_stale_configuration_disable_provenance(
    tmp_path: Path,
) -> None:
    database, original, service = initialized(tmp_path)
    without_second = inventory(
        tmp_path,
        resources=(ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),),
    )
    service.apply(without_second)
    timestamp = utc_now()
    with database.write() as connection:
        database.update_resource(
            connection,
            "vm-02",
            expected_state="disabled",
            state="leased",
            updated_at=timestamp,
        )
        database.insert_lease(
            connection,
            lease_id="lease-active",
            resource_id="vm-02",
            holder={"uuid": "holder-1"},
            acquired_at=timestamp,
            expires_at="2099-01-01T00:00:00Z",
            ttl_seconds=600,
            purpose=None,
            command=None,
        )

    omitted_plan = service.plan(without_second)
    action_for(omitted_plan, "conflict", "resource", "vm-02")
    reintroduced_plan = service.plan(original)
    action_for(reintroduced_plan, "conflict", "resource", "vm-02")

    with pytest.raises(StateConflict, match="active lease"):
        service.apply(original)
    current = service.show()["resources"]["vm-02"]
    assert current["state"] == "leased"
    assert current["metadata"] == {"host": "127.0.0.2"}


def test_apply_preserves_administrative_disable(tmp_path: Path) -> None:
    database, config, service = initialized(tmp_path)
    with database.write() as connection:
        database.update_resource(
            connection,
            "vm-01",
            state="disabled",
            updated_at=utc_now(),
        )

    assert service.apply(config) == []
    assert database.status("vm")[0]["state"] == "disabled"


def test_apply_rejects_absent_active_lease_and_rolls_back_every_change(
    tmp_path: Path,
) -> None:
    database, _, service = initialized(tmp_path)
    now = utc_now()
    with database.write() as connection:
        database.update_resource(connection, "vm-02", state="leased", updated_at=now)
        database.insert_lease(
            connection,
            lease_id="lease-active",
            resource_id="vm-02",
            holder={"uuid": "holder"},
            acquired_at=now,
            expires_at="2099-01-01T00:00:00Z",
            ttl_seconds=600,
            purpose=None,
        )
    desired = inventory(
        tmp_path,
        auto_migrate=True,
        default_ttl=900,
        resources=(ResourceConfig("vm-01", "vm", {"host": "127.0.0.1"}),),
    )

    planned = service.plan(desired)
    conflict = action_for(planned, "conflict", "resource", "vm-02")
    assert conflict["details"]["reason"] == "active lease"
    with pytest.raises(StateConflict, match="vm-02"):
        service.apply(desired)

    shown = service.show()
    assert shown["database"] == {"auto_migrate": False}
    assert shown["classes"]["vm"]["default_ttl_seconds"] == 600
    assert shown["resources"]["vm-02"]["state"] == "leased"


def test_apply_changes_nonleased_resource_class_and_marks_it_dirty(tmp_path: Path) -> None:
    database, _, service = initialized(tmp_path)
    desired = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={
            "vm": ClassConfig("vm", 600, hooks={"check": "/tmp/check"}),
            "rig": ClassConfig("rig", 300),
        },
        resources=(
            ResourceConfig("vm-01", "rig", {"host": "127.0.0.1"}),
            ResourceConfig("vm-02", "vm", {"host": "127.0.0.2"}),
        ),
    )

    actions = service.apply(desired)

    changed = action_for(actions, "update", "resource", "vm-01")
    assert changed["details"]["state"] == "dirty"
    resource = next(row for row in database.status() if row["resource_id"] == "vm-01")
    assert resource["resource_class"] == "rig"
    assert resource["state"] == "dirty"


def test_set_auto_migrate_updates_effective_policy(tmp_path: Path) -> None:
    _, _, service = initialized(tmp_path)

    assert service.set_auto_migrate(True) == {"auto_migrate": True}
    assert service.show()["database"] == {"auto_migrate": True}
