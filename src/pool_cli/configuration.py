"""Explicit inspection, planning, and application of pool configuration."""

from typing import Any

from pool_cli.database import Database
from pool_cli.errors import StateConflict
from pool_cli.models import ClassConfig, PoolConfig, ResourceConfig


class ConfigurationService:
    """Compare desired TOML configuration with effective SQLite configuration."""

    def __init__(self, database: Database) -> None:
        self.database = database

    def show(self) -> dict[str, Any]:
        return self.database.configuration_snapshot()

    def plan(self, config: PoolConfig) -> list[dict[str, object]]:
        return self._plan(self.database.configuration_snapshot(), config)

    def apply(
        self,
        config: PoolConfig,
        *,
        dry_run: bool = False,
    ) -> list[dict[str, object]]:
        if dry_run:
            return self.plan(config)
        with self.database.write() as connection:
            current = self.database.configuration_snapshot(connection)
            actions = self._plan(current, config)
            conflicts = [action for action in actions if action["action"] == "conflict"]
            if conflicts:
                identifiers = ", ".join(str(action["target_id"]) for action in conflicts)
                raise StateConflict(f"configuration conflicts with active leases: {identifiers}")
            self.database.apply_configuration(connection, config, actions)
            return actions

    def set_auto_migrate(self, enabled: bool) -> dict[str, bool]:
        return self.database.set_auto_migrate(enabled)

    @staticmethod
    def _plan(
        current: dict[str, Any],
        desired: PoolConfig,
    ) -> list[dict[str, object]]:
        actions: list[dict[str, object]] = []
        if current["database"]["auto_migrate"] != desired.database.auto_migrate:
            actions.append(
                _action(
                    "update",
                    "database",
                    "auto_migrate",
                    before=current["database"]["auto_migrate"],
                    after=desired.database.auto_migrate,
                )
            )

        for class_name in sorted(desired.classes):
            desired_class = _class_value(desired.classes[class_name])
            current_class = current["classes"].get(class_name)
            if current_class is None:
                actions.append(_action("add", "class", class_name, after=desired_class))
            elif current_class != desired_class:
                actions.append(
                    _action(
                        "update",
                        "class",
                        class_name,
                        before=current_class,
                        after=desired_class,
                    )
                )

        desired_resources = {resource.id: resource for resource in desired.resources}
        current_resources = current["resources"]
        for resource_id in sorted(set(current_resources) | set(desired_resources)):
            current_resource = current_resources.get(resource_id)
            desired_resource = desired_resources.get(resource_id)
            if current_resource is None and desired_resource is not None:
                actions.append(
                    _action(
                        "add",
                        "resource",
                        resource_id,
                        after=_resource_value(desired_resource),
                    )
                )
                continue
            if current_resource is not None and desired_resource is None:
                if current_resource["active_lease"]:
                    actions.append(
                        _action(
                            "conflict",
                            "resource",
                            resource_id,
                            reason="active lease",
                        )
                    )
                elif (
                    current_resource["configuration_disabled"]
                    and current_resource["state"] == "disabled"
                ):
                    pass
                else:
                    actions.append(
                        _action(
                            "disable",
                            "resource",
                            resource_id,
                            reason="absent from TOML",
                            history_preserved=True,
                        )
                    )
                continue
            if current_resource is None or desired_resource is None:
                continue

            if current_resource["configuration_disabled"]:
                if current_resource["active_lease"]:
                    actions.append(
                        _action(
                            "conflict",
                            "resource",
                            resource_id,
                            reason="active lease",
                        )
                    )
                else:
                    actions.append(
                        _action(
                            "enable_dirty",
                            "resource",
                            resource_id,
                            reason="reintroduced in TOML",
                            state="dirty",
                        )
                    )
                continue

            class_changed = current_resource["class_name"] != desired_resource.class_name
            metadata_changed = current_resource["metadata"] != desired_resource.metadata
            if class_changed and current_resource["active_lease"]:
                actions.append(
                    _action(
                        "conflict",
                        "resource",
                        resource_id,
                        reason="active lease prevents class change",
                    )
                )
            elif class_changed or metadata_changed:
                details: dict[str, object] = {
                    "before": {
                        "class_name": current_resource["class_name"],
                        "metadata": current_resource["metadata"],
                    },
                    "after": _resource_value(desired_resource),
                }
                if class_changed:
                    details["state"] = "dirty"
                actions.append(
                    {
                        "action": "update",
                        "target_type": "resource",
                        "target_id": resource_id,
                        "details": details,
                    }
                )

        return actions


def _action(
    action: str,
    target_type: str,
    target_id: str,
    **details: object,
) -> dict[str, object]:
    return {
        "action": action,
        "target_type": target_type,
        "target_id": target_id,
        "details": details,
    }


def _class_value(config: ClassConfig) -> dict[str, object]:
    return {
        "name": config.name,
        "default_ttl_seconds": config.default_ttl_seconds,
        "stale_policy": config.stale_policy,
        "direct_ready_on_clean_release": config.direct_ready_on_clean_release,
        "hook_timeout": config.hook_timeout,
        "hooks": config.hooks,
    }


def _resource_value(config: ResourceConfig) -> dict[str, object]:
    return {
        "class_name": config.class_name,
        "metadata": config.metadata,
    }
