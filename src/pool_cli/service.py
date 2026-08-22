"""Resource lease workflows independent of command-line presentation."""

import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pool_cli.database import Database, make_id
from pool_cli.errors import (
    ConfigurationError,
    HookFailed,
    NoResourceAvailable,
    NotFound,
    NotOwned,
    StateConflict,
)
from pool_cli.hooks import build_hook_environment, run_hook
from pool_cli.identity import caller_owns, capture_holder, holder_liveness
from pool_cli.models import Holder, Liveness

_RELEASE_RESULTS = frozenset({"clean", "dirty", "crashed", "failed", "dead"})
_ADMIN_STATES = frozenset({"ready", "dirty", "dead", "disabled"})


class PoolService:
    """Coordinate transactional state transitions and external effects."""

    def __init__(
        self,
        database: Database,
        *,
        holder_factory: Callable[[], Holder] = capture_holder,
        now: Callable[[], datetime] | None = None,
        liveness: Callable[[Holder], Liveness] = holder_liveness,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.database = database
        self._holder_factory = holder_factory
        self._now = now or (lambda: datetime.now(UTC))
        self._liveness = liveness
        self._monotonic = monotonic
        self._sleep = sleep

    def lease(
        self,
        class_name: str,
        *,
        ttl_seconds: int | None = None,
        purpose: str | None = None,
        wait: bool = False,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        if ttl_seconds is not None and ttl_seconds <= 0:
            raise ConfigurationError("lease TTL must be positive")
        deadline = (
            self._monotonic() + timeout_seconds if wait and timeout_seconds is not None else None
        )
        while True:
            try:
                return self._lease_once(class_name, ttl_seconds, purpose)
            except NoResourceAvailable:
                if not wait:
                    raise
                if deadline is not None and self._monotonic() >= deadline:
                    raise
                delay = 0.25
                if deadline is not None:
                    delay = min(delay, max(0.0, deadline - self._monotonic()))
                if delay <= 0:
                    raise
                self._sleep(delay)

    def renew(
        self, lease_id: str, *, ttl_seconds: int | None = None, force: bool = False
    ) -> dict[str, Any]:
        timestamp = self._timestamp()
        caller = self._holder_factory()
        with self.database.write() as connection:
            lease = self._require_lease(connection, lease_id)
            self._require_active_owned(lease, caller, force)
            if lease["resource_state"] != "leased":
                raise StateConflict(f"resource for lease {lease_id} is not leased")
            ttl = ttl_seconds if ttl_seconds is not None else int(lease["ttl_seconds"])
            if ttl <= 0:
                raise ConfigurationError("lease TTL must be positive")
            expires_at = self._timestamp(self._now() + timedelta(seconds=ttl))
            if not self.database.update_lease(
                connection,
                lease_id,
                updated_at=timestamp,
                expires_at=expires_at,
                ttl_seconds=ttl,
                expected_state="active",
            ):
                raise StateConflict(f"lease changed concurrently: {lease_id}")
            self.database.add_event(
                connection,
                event_type="lease_renewed",
                resource_id=lease["resource_id"],
                lease_id=lease_id,
                holder=lease["holder"],
                details={"expires_at": expires_at, "ttl_seconds": ttl},
                occurred_at=timestamp,
            )
            if force:
                self._forced_event(connection, lease, caller, "renew", timestamp)
        return {
            "lease_id": lease_id,
            "resource_id": lease["resource_id"],
            "expires_at": expires_at,
            "ttl_seconds": ttl,
        }

    def release(
        self,
        lease_id: str,
        *,
        result: str,
        artifact: str | None = None,
        note: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if result not in _RELEASE_RESULTS:
            raise ConfigurationError(f"invalid release result: {result}")
        timestamp = self._timestamp()
        caller = self._holder_factory()
        with self.database.write() as connection:
            lease = self._require_lease(connection, lease_id)
            self._require_active_owned(lease, caller, force)
            if lease["resource_state"] != "leased":
                raise StateConflict(f"resource for lease {lease_id} is not leased")
            resource_state = self._release_resource_state(lease, result)
            health = "red" if resource_state == "dead" else None
            if not self.database.update_lease(
                connection,
                lease_id,
                updated_at=timestamp,
                state="released",
                result=result,
                artifact=artifact,
                note=note,
                expected_state="active",
            ):
                raise StateConflict(f"lease changed concurrently: {lease_id}")
            if not self.database.update_resource(
                connection,
                lease["resource_id"],
                state=resource_state,
                health=health,
                updated_at=timestamp,
                expected_state="leased",
            ):
                raise StateConflict(f"resource changed concurrently: {lease['resource_id']}")
            self.database.add_event(
                connection,
                event_type="lease_released",
                resource_id=lease["resource_id"],
                lease_id=lease_id,
                holder=lease["holder"],
                result=result,
                note=note,
                artifact=artifact,
                details={"resource_state": resource_state},
                occurred_at=timestamp,
            )
            if force:
                self._forced_event(connection, lease, caller, "release", timestamp)
        return {
            "lease_id": lease_id,
            "resource_id": lease["resource_id"],
            "lease_state": "released",
            "resource_state": resource_state,
            "result": result,
        }

    def reap(self) -> list[dict[str, Any]]:
        return self._reap_candidates(self.database.active_leases())

    def _reap_candidates(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        now = self._now()
        timestamp = self._timestamp(now)
        results: list[dict[str, Any]] = []
        for candidate in candidates:
            expires_at = self._parse_timestamp(candidate["expires_at"])
            if now > expires_at:
                lease_state = "expired"
                event_type = "lease_expired"
            else:
                holder = Holder.from_dict(candidate["holder"])
                if self._liveness(holder) != "dead":
                    continue
                lease_state = "reclaimed"
                event_type = "lease_reclaimed"

            with self.database.write() as connection:
                current = self.database.get_lease(connection, candidate["id"])
                if (
                    current is None
                    or current["state"] != "active"
                    or current["revision"] != candidate["revision"]
                ):
                    continue
                if lease_state == "expired" and now <= self._parse_timestamp(current["expires_at"]):
                    continue
                if not self.database.update_lease(
                    connection,
                    current["id"],
                    updated_at=timestamp,
                    state=lease_state,
                    result=lease_state,
                    expected_state="active",
                ):
                    continue
                if not self.database.update_resource(
                    connection,
                    current["resource_id"],
                    state="dirty",
                    updated_at=timestamp,
                    expected_state="leased",
                ):
                    raise StateConflict(f"resource changed concurrently: {current['resource_id']}")
                self.database.add_event(
                    connection,
                    event_type=event_type,
                    resource_id=current["resource_id"],
                    lease_id=current["id"],
                    holder=current["holder"],
                    result=lease_state,
                    details={"resource_state": "dirty"},
                    occurred_at=timestamp,
                )
            results.append(
                {
                    "lease_id": candidate["id"],
                    "resource_id": candidate["resource_id"],
                    "lease_state": lease_state,
                    "resource_state": "dirty",
                }
            )
        return results

    def mark(
        self,
        resource_id: str,
        state: str,
        *,
        note: str | None,
        force: bool,
    ) -> dict[str, Any]:
        if not force:
            raise StateConflict("mark requires --force")
        if state not in _ADMIN_STATES:
            raise StateConflict(f"cannot mark a resource {state}")
        timestamp = self._timestamp()
        caller = self._holder_factory()
        with self.database.write() as connection:
            resource = self.database.get_resource(connection, resource_id)
            if resource is None:
                raise NotFound(f"resource not found: {resource_id}")
            if resource["state"] == "leased":
                raise StateConflict(f"resource has an active lease: {resource_id}")
            previous = resource["state"]
            health = "red" if state == "dead" else None
            self.database.update_resource(
                connection,
                resource_id,
                state=state,
                health=health,
                updated_at=timestamp,
                expected_state=previous,
            )
            self.database.add_event(
                connection,
                event_type="resource_marked",
                resource_id=resource_id,
                holder=caller.as_dict(),
                result=state,
                note=note,
                details={"previous_state": previous},
                occurred_at=timestamp,
            )
            self.database.add_event(
                connection,
                event_type="forced_action",
                resource_id=resource_id,
                holder=caller.as_dict(),
                result="mark",
                note=note,
                details={"previous_state": previous, "resource_state": state},
                occurred_at=timestamp,
            )
        return {
            "resource_id": resource_id,
            "previous_state": previous,
            "resource_state": state,
        }

    def check(
        self,
        *,
        resource_id: str | None = None,
        class_name: str | None = None,
        all_resources: bool = False,
        on_progress: Callable[[str, int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        resources = self._select_resources(
            resource_id=resource_id,
            class_name=class_name,
            all_resources=all_resources,
            states={"ready", "dirty", "dead"},
        )
        return self._run_hook_batch(
            resources,
            lambda resource: self._check_one(resource, allowed_states={resource["state"]}),
            "check",
            on_progress=on_progress,
        )

    def recycle(
        self,
        *,
        resource_id: str | None = None,
        class_name: str | None = None,
        dirty: bool = False,
        on_progress: Callable[[str, int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        if (resource_id is None) == (class_name is None):
            raise ConfigurationError("select one resource or one class")
        if class_name is not None and not dirty:
            raise ConfigurationError("class recycling requires --dirty")
        resources = self.database.list_resources(
            resource_id=resource_id,
            class_name=class_name,
            states={"dirty"} if class_name is not None else None,
        )
        if resource_id is not None:
            if not resources:
                raise NotFound(f"resource not found: {resource_id}")
            if resources[0]["state"] != "dirty":
                raise StateConflict(f"resource must be dirty to recycle: {resource_id}")
        return self._run_hook_batch(
            resources,
            self._recycle_one,
            "recycle",
            on_progress=on_progress,
        )

    @staticmethod
    def _run_hook_batch(
        resources: list[dict[str, Any]],
        operation: Callable[[dict[str, Any]], dict[str, Any]],
        phase: str,
        *,
        on_progress: Callable[[str, int, int], None] | None = None,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        failures: list[str] = []
        total = len(resources)
        for index, resource in enumerate(resources, 1):
            if on_progress is not None:
                on_progress(resource["id"], index, total)
            try:
                results.append(operation(resource))
            except HookFailed as exc:
                failures.append(str(exc))
        if failures:
            raise HookFailed(f"{phase} failed for {len(failures)} resource(s): {failures[0]}")
        return results

    def _select_resources(
        self,
        *,
        resource_id: str | None,
        class_name: str | None,
        all_resources: bool,
        states: set[str],
    ) -> list[dict[str, Any]]:
        if sum((resource_id is not None, class_name is not None, all_resources)) != 1:
            raise ConfigurationError("select one resource, one class, or --all")
        resources = self.database.list_resources(
            resource_id=resource_id,
            class_name=class_name,
            states=None if resource_id is not None else states,
        )
        if resource_id is not None:
            if not resources:
                raise NotFound(f"resource not found: {resource_id}")
            if resources[0]["state"] not in states:
                raise StateConflict(
                    f"resource {resource_id} cannot be checked from state {resources[0]['state']}"
                )
        return resources

    def _check_one(self, resource: dict[str, Any], *, allowed_states: set[str]) -> dict[str, Any]:
        executable = resource["class"]["hooks"].get("check")
        if executable is None:
            raise HookFailed(f"no check hook configured for class {resource['class_name']}")
        started_at = self._timestamp()
        event_id = make_id("event", started_at)
        original_state = resource["state"]
        with self.database.write() as connection:
            current = self.database.get_resource(connection, resource["id"])
            if current is None:
                raise NotFound(f"resource not found: {resource['id']}")
            if current["state"] not in allowed_states:
                raise StateConflict(
                    f"resource {resource['id']} changed from state {original_state}"
                )
            if not self.database.update_resource(
                connection,
                resource["id"],
                state="checking",
                updated_at=started_at,
                expected_state=current["state"],
            ):
                raise StateConflict(f"resource changed concurrently: {resource['id']}")
            self.database.add_event(
                connection,
                event_type="health_check_started",
                resource_id=resource["id"],
                details={"previous_state": current["state"]},
                occurred_at=started_at,
                event_id=event_id,
            )
        environment = build_hook_environment(self.database, event_id, resource)
        hook_timeout = resource["class"]["hook_timeout"]
        result = run_hook(executable, "check", environment, timeout=hook_timeout)
        final_state, health = self._check_result_state(result.exit_code)
        finished_at = self._timestamp()
        with self.database.write() as connection:
            state_updated = self.database.update_resource(
                connection,
                resource["id"],
                state=final_state,
                health=health,
                updated_at=finished_at,
                expected_state="checking",
            )
            recorded_state = final_state
            if not state_updated:
                current = self.database.get_resource(connection, resource["id"])
                recorded_state = current["state"] if current is not None else None
            self.database.add_event(
                connection,
                event_type="health_check_finished",
                resource_id=resource["id"],
                result=str(result.exit_code),
                details={
                    "exit_code": result.exit_code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "resource_state": recorded_state,
                    "attempted_resource_state": final_state,
                    "state_updated": state_updated,
                },
                occurred_at=finished_at,
            )
        if not state_updated:
            raise StateConflict(f"resource changed during check: {resource['id']}")
        if result.exit_code != 0:
            raise HookFailed(
                f"check hook failed for {resource['id']} with exit code {result.exit_code}"
            )
        return {
            "resource_id": resource["id"],
            "resource_state": final_state,
            "exit_code": result.exit_code,
        }

    def _recycle_one(self, resource: dict[str, Any]) -> dict[str, Any]:
        executable = resource["class"]["hooks"].get("recycle")
        if executable is None:
            raise HookFailed(f"no recycle hook configured for class {resource['class_name']}")
        if resource["class"]["hooks"].get("check") is None:
            raise HookFailed(f"no check hook configured for class {resource['class_name']}")
        started_at = self._timestamp()
        event_id = make_id("event", started_at)
        with self.database.write() as connection:
            current = self.database.get_resource(connection, resource["id"])
            if current is None:
                raise NotFound(f"resource not found: {resource['id']}")
            if current["state"] != "dirty":
                raise StateConflict(f"resource must be dirty to recycle: {resource['id']}")
            self.database.update_resource(
                connection,
                resource["id"],
                state="recycling",
                updated_at=started_at,
                expected_state="dirty",
            )
            self.database.add_event(
                connection,
                event_type="recycle_started",
                resource_id=resource["id"],
                occurred_at=started_at,
                event_id=event_id,
            )
        environment = build_hook_environment(self.database, event_id, resource)
        hook_timeout = resource["class"]["hook_timeout"]
        result = run_hook(executable, "recycle", environment, timeout=hook_timeout)
        final_state = self._recycle_result_state(result.exit_code)
        finished_at = self._timestamp()
        with self.database.write() as connection:
            state_updated = self.database.update_resource(
                connection,
                resource["id"],
                state=final_state,
                health="red" if final_state == "dead" else None,
                updated_at=finished_at,
                expected_state="recycling",
            )
            recorded_state = final_state
            if not state_updated:
                current = self.database.get_resource(connection, resource["id"])
                recorded_state = current["state"] if current is not None else None
            self.database.add_event(
                connection,
                event_type="recycle_finished",
                resource_id=resource["id"],
                result=str(result.exit_code),
                details={
                    "exit_code": result.exit_code,
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "resource_state": recorded_state,
                    "attempted_resource_state": final_state,
                    "state_updated": state_updated,
                },
                occurred_at=finished_at,
            )
        if not state_updated:
            raise StateConflict(f"resource changed during recycle: {resource['id']}")
        if result.exit_code != 0:
            raise HookFailed(
                f"recycle hook failed for {resource['id']} with exit code {result.exit_code}"
            )
        refreshed = self.database.list_resources(resource_id=resource["id"])[0]
        checked = self._check_one(refreshed, allowed_states={"recycling"})
        return {
            "resource_id": resource["id"],
            "resource_state": checked["resource_state"],
            "recycle_exit_code": result.exit_code,
            "check_exit_code": checked["exit_code"],
        }

    @staticmethod
    def _check_result_state(exit_code: int) -> tuple[str, str]:
        if exit_code == 0:
            return "ready", "green"
        if exit_code == 20:
            return "dead", "red"
        return "dirty", "yellow"

    @staticmethod
    def _recycle_result_state(exit_code: int) -> str:
        if exit_code == 0:
            return "recycling"
        if exit_code == 20:
            return "dead"
        return "dirty"

    def _lease_once(
        self, class_name: str, ttl_seconds: int | None, purpose: str | None
    ) -> dict[str, Any]:
        holder = self._holder_factory()
        acquired = self._now()
        acquired_at = self._timestamp(acquired)
        with self.database.write() as connection:
            class_config = self.database.get_class(connection, class_name)
            if class_config is None:
                raise NotFound(f"resource class not found: {class_name}")
            resource = self.database.select_ready_resource(connection, class_name)
            if resource is None:
                raise NoResourceAvailable(f"no ready resource available in class {class_name}")
            ttl = ttl_seconds or int(class_config["default_ttl_seconds"])
            expires_at = self._timestamp(acquired + timedelta(seconds=ttl))
            lease_id = make_id("lease", acquired_at)
            if not self.database.update_resource(
                connection,
                resource["id"],
                state="leased",
                updated_at=acquired_at,
                expected_state="ready",
            ):
                raise StateConflict(f"resource changed concurrently: {resource['id']}")
            self.database.insert_lease(
                connection,
                lease_id=lease_id,
                resource_id=resource["id"],
                holder=holder.as_dict(),
                acquired_at=acquired_at,
                expires_at=expires_at,
                ttl_seconds=ttl,
                purpose=purpose,
            )
            self.database.add_event(
                connection,
                event_type="lease_acquired",
                resource_id=resource["id"],
                lease_id=lease_id,
                holder=holder.as_dict(),
                details={"expires_at": expires_at, "purpose": purpose, "ttl_seconds": ttl},
                occurred_at=acquired_at,
            )
        return {
            "lease_id": lease_id,
            "resource_id": resource["id"],
            "resource_class": class_name,
            "acquired_at": acquired_at,
            "expires_at": expires_at,
            "ttl_seconds": ttl,
            "purpose": purpose,
            "holder_uuid": holder.uuid,
            "pool_db": str(self.database.path),
            "metadata": resource["metadata"],
        }

    def _require_lease(self, connection: Any, lease_id: str) -> dict[str, Any]:
        lease = self.database.get_lease(connection, lease_id)
        if lease is None:
            raise NotFound(f"lease not found: {lease_id}")
        return lease

    @staticmethod
    def _release_resource_state(lease: dict[str, Any], result: str) -> str:
        if result == "dead":
            return "dead"
        if result == "clean" and lease["direct_ready_on_clean_release"]:
            return "ready"
        return "dirty"

    @staticmethod
    def _require_active_owned(lease: dict[str, Any], caller: Holder, force: bool) -> None:
        if lease["state"] != "active":
            raise StateConflict(f"lease is not active: {lease['id']}")
        stored = Holder.from_dict(lease["holder"])
        if not force and not caller_owns(stored, caller, os.environ.get("POOL_HOLDER_UUID")):
            raise NotOwned(f"lease is owned by another holder: {lease['id']}")

    def _forced_event(
        self,
        connection: Any,
        lease: dict[str, Any],
        caller: Holder,
        action: str,
        timestamp: str,
    ) -> None:
        self.database.add_event(
            connection,
            event_type="forced_action",
            resource_id=lease["resource_id"],
            lease_id=lease["id"],
            holder=caller.as_dict(),
            result=action,
            occurred_at=timestamp,
        )

    @staticmethod
    def _parse_timestamp(value: str) -> datetime:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    def _timestamp(self, value: datetime | None = None) -> str:
        current = value or self._now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=UTC)
        return current.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
