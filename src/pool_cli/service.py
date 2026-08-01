"""Resource lease workflows independent of command-line presentation."""

import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from pool_cli.database import Database, make_id
from pool_cli.errors import (
    ConfigurationError,
    NoResourceAvailable,
    NotFound,
    NotOwned,
    StateConflict,
)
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
                    or current["updated_at"] != candidate["updated_at"]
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
