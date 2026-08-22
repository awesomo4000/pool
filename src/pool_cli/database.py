"""SQLite persistence and transaction boundaries."""

import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pool_cli.errors import DatabaseVersionError, StateConflict
from pool_cli.models import PoolConfig

_SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS pool_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS classes (
    name TEXT PRIMARY KEY,
    default_ttl_seconds INTEGER NOT NULL CHECK (default_ttl_seconds > 0),
    stale_policy TEXT NOT NULL CHECK (stale_policy IN ('dirty')),
    direct_ready_on_clean_release INTEGER NOT NULL CHECK (direct_ready_on_clean_release IN (0, 1)),
    hook_timeout INTEGER NOT NULL DEFAULT 120 CHECK (hook_timeout > 0)
);
CREATE TABLE IF NOT EXISTS class_hooks (
    class_name TEXT NOT NULL REFERENCES classes(name) ON DELETE CASCADE,
    phase TEXT NOT NULL,
    executable TEXT NOT NULL,
    PRIMARY KEY (class_name, phase)
);
CREATE TABLE IF NOT EXISTS resources (
    id TEXT PRIMARY KEY,
    class_name TEXT NOT NULL REFERENCES classes(name),
    state TEXT NOT NULL CHECK (state IN (
        'ready', 'leased', 'dirty', 'checking', 'recycling', 'dead', 'disabled'
    )),
    health TEXT NOT NULL DEFAULT 'unknown',
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS resources_class_state ON resources(class_name, state, id);
CREATE TABLE IF NOT EXISTS resource_metadata (
    resource_id TEXT NOT NULL REFERENCES resources(id) ON DELETE CASCADE,
    key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    PRIMARY KEY (resource_id, key)
);
CREATE TABLE IF NOT EXISTS leases (
    id TEXT PRIMARY KEY,
    resource_id TEXT NOT NULL REFERENCES resources(id),
    holder_json TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ttl_seconds INTEGER NOT NULL CHECK (ttl_seconds > 0),
    purpose TEXT,
    command TEXT,
    state TEXT NOT NULL CHECK (state IN ('active', 'released', 'expired', 'reclaimed', 'lost')),
    result TEXT,
    artifact TEXT,
    note TEXT,
    updated_at TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS leases_one_active_resource
    ON leases(resource_id) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS leases_state_expiry ON leases(state, expires_at);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    occurred_at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    resource_id TEXT REFERENCES resources(id),
    lease_id TEXT,
    holder_json TEXT,
    result TEXT,
    note TEXT,
    artifact TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_resource ON events(resource_id, sequence);
CREATE INDEX IF NOT EXISTS events_lease ON events(lease_id, sequence);
"""


class Database:
    """Own all SQL and expose explicit read/write operations."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()

    def _raw_connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA journal_mode = WAL")
        except BaseException:
            connection.close()
            raise
        return connection

    def _read_only_connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            f"{self.path.as_uri()}?mode=ro",
            uri=True,
            timeout=5.0,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
        except BaseException:
            connection.close()
            raise
        return connection

    def connect(self) -> sqlite3.Connection:
        connection = self._raw_connect()
        try:
            current_version, auto_migrate = self._schema_state(connection)
            if current_version is None:
                return connection
            if current_version > _SCHEMA_VERSION:
                raise DatabaseVersionError(self.path, current_version, _SCHEMA_VERSION)
            if current_version < _SCHEMA_VERSION:
                if not auto_migrate:
                    raise DatabaseVersionError(self.path, current_version, _SCHEMA_VERSION)
                self._upgrade_connection(connection, current_version)
        except BaseException:
            connection.close()
            raise
        return connection

    def schema_status(self) -> dict[str, int | bool]:
        connection = self._read_only_connect()
        try:
            current_version, auto_migrate = self._schema_state(connection)
            if current_version is None:
                raise StateConflict(f"pool database is not initialized: {self.path}")
            return {
                "current_version": current_version,
                "required_version": _SCHEMA_VERSION,
                "auto_migrate": auto_migrate,
            }
        finally:
            connection.close()

    def upgrade(self, *, auto_migrate: bool | None = None) -> dict[str, int | bool]:
        connection = self._raw_connect()
        try:
            current_version, stored_auto_migrate = self._schema_state(connection)
            if current_version is None:
                raise StateConflict(f"pool database is not initialized: {self.path}")
            if current_version > _SCHEMA_VERSION:
                raise DatabaseVersionError(self.path, current_version, _SCHEMA_VERSION)
            from_version = current_version
            if current_version < _SCHEMA_VERSION or auto_migrate is not None:
                self._upgrade_connection(
                    connection,
                    current_version,
                    auto_migrate=auto_migrate,
                )
            effective_auto_migrate = stored_auto_migrate if auto_migrate is None else auto_migrate
            return {
                "from_version": from_version,
                "to_version": _SCHEMA_VERSION,
                "migrated": from_version < _SCHEMA_VERSION,
                "auto_migrate": effective_auto_migrate,
            }
        finally:
            connection.close()

    def _schema_state(self, connection: sqlite3.Connection) -> tuple[int | None, bool]:
        has_metadata = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'pool_metadata'"
        ).fetchone()
        if has_metadata is None:
            return None, False
        metadata = dict(
            connection.execute(
                """
                SELECT key, value
                FROM pool_metadata
                WHERE key IN ('initialized', 'schema_version', 'database.auto_migrate')
                """
            )
        )
        version_value = metadata.get("schema_version")
        if version_value is None:
            current_version = 1 if metadata.get("initialized") == "1" else None
        else:
            try:
                current_version = int(version_value)
            except ValueError as exc:
                raise StateConflict(
                    f"database has invalid schema version {version_value!r}: {self.path}"
                ) from exc
        return current_version, metadata.get("database.auto_migrate") == "true"

    def _upgrade_connection(
        self,
        connection: sqlite3.Connection,
        current_version: int,
        *,
        auto_migrate: bool | None = None,
    ) -> None:
        connection.execute("BEGIN IMMEDIATE")
        try:
            locked_version, _ = self._schema_state(connection)
            if locked_version is None:
                raise StateConflict(f"pool database is not initialized: {self.path}")
            if locked_version > _SCHEMA_VERSION:
                raise DatabaseVersionError(
                    self.path,
                    locked_version,
                    _SCHEMA_VERSION,
                )
            current_version = locked_version
            while current_version < _SCHEMA_VERSION:
                if current_version == 1:
                    self._migrate_v1_to_v2(connection)
                else:
                    raise StateConflict(
                        f"no migration from database schema version {current_version}"
                    )
                current_version += 1
                connection.execute(
                    """
                    INSERT INTO pool_metadata (key, value)
                    VALUES ('schema_version', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(current_version),),
                )
            if auto_migrate is not None:
                connection.execute(
                    """
                    INSERT INTO pool_metadata (key, value)
                    VALUES ('database.auto_migrate', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(auto_migrate).lower(),),
                )
            connection.commit()
        except BaseException:
            connection.rollback()
            raise

    @staticmethod
    def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(classes)")}
        if "hook_timeout" not in columns:
            connection.execute(
                """
                ALTER TABLE classes
                ADD COLUMN hook_timeout INTEGER NOT NULL DEFAULT 120
                    CHECK (hook_timeout > 0)
                """
            )

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self, config: PoolConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = self.connect()
        try:
            connection.executescript(_SCHEMA)
            connection.commit()
        finally:
            connection.close()

        with self.write() as connection:
            initialized = connection.execute(
                """
                SELECT EXISTS(SELECT 1 FROM pool_metadata WHERE key = 'initialized')
                     + EXISTS(SELECT 1 FROM classes)
                     + EXISTS(SELECT 1 FROM resources)
                     + EXISTS(SELECT 1 FROM events)
                """
            ).fetchone()[0]
            if initialized:
                raise StateConflict(f"pool database already initialized: {self.path}")
            connection.executemany(
                "INSERT INTO pool_metadata (key, value) VALUES (?, ?)",
                [
                    ("initialized", "1"),
                    ("schema_version", str(_SCHEMA_VERSION)),
                    ("database.auto_migrate", str(config.database.auto_migrate).lower()),
                ],
            )
            for class_config in config.classes.values():
                connection.execute(
                    """
                    INSERT INTO classes (
                        name, default_ttl_seconds, stale_policy,
                        direct_ready_on_clean_release, hook_timeout
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        class_config.name,
                        class_config.default_ttl_seconds,
                        class_config.stale_policy,
                        int(class_config.direct_ready_on_clean_release),
                        class_config.hook_timeout,
                    ),
                )
                connection.executemany(
                    "INSERT INTO class_hooks (class_name, phase, executable) VALUES (?, ?, ?)",
                    [
                        (class_config.name, phase, executable)
                        for phase, executable in class_config.hooks.items()
                    ],
                )
            for resource in config.resources:
                timestamp = utc_now()
                connection.execute(
                    """
                    INSERT INTO resources (id, class_name, state, health, updated_at)
                    VALUES (?, ?, 'ready', 'unknown', ?)
                    """,
                    (resource.id, resource.class_name, timestamp),
                )
                connection.executemany(
                    """
                    INSERT INTO resource_metadata (resource_id, key, value_json)
                    VALUES (?, ?, ?)
                    """,
                    [
                        (resource.id, key, json.dumps(value, separators=(",", ":")))
                        for key, value in resource.metadata.items()
                    ],
                )
                self.add_event(
                    connection,
                    event_type="resource_added",
                    resource_id=resource.id,
                    details={"class": resource.class_name, "metadata": resource.metadata},
                    occurred_at=timestamp,
                )

    def status(self, class_name: str | None = None) -> list[dict[str, Any]]:
        query = """
            SELECT r.id AS resource_id, r.class_name AS resource_class,
                   r.state, r.health, l.id AS lease_id, l.expires_at
            FROM resources AS r
            LEFT JOIN leases AS l
              ON l.resource_id = r.id AND l.state = 'active'
        """
        parameters: tuple[object, ...] = ()
        if class_name is not None:
            query += " WHERE r.class_name = ?"
            parameters = (class_name,)
        query += " ORDER BY r.id"
        with self.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
            return [self._status_row(connection, row) for row in rows]

    def history(
        self, resource_id: str | None = None, lease_id: str | None = None
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[str] = []
        if resource_id is not None:
            clauses.append("resource_id = ?")
            parameters.append(resource_id)
        if lease_id is not None:
            clauses.append("lease_id = ?")
            parameters.append(lease_id)
        query = "SELECT * FROM events"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY sequence"
        with self.connect() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return [self._event_row(row) for row in rows]

    def active_leases(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            identifiers = connection.execute(
                "SELECT id FROM leases WHERE state = 'active' ORDER BY acquired_at, id"
            ).fetchall()
            return [
                lease
                for row in identifiers
                if (lease := self.get_lease(connection, row["id"])) is not None
            ]

    def list_resources(
        self,
        *,
        resource_id: str | None = None,
        class_name: str | None = None,
        states: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        parameters: list[object] = []
        if resource_id is not None:
            clauses.append("id = ?")
            parameters.append(resource_id)
        if class_name is not None:
            clauses.append("class_name = ?")
            parameters.append(class_name)
        if states:
            placeholders = ", ".join("?" for _ in states)
            clauses.append(f"state IN ({placeholders})")
            parameters.extend(sorted(states))
        query = "SELECT id FROM resources"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY id"
        with self.connect() as connection:
            identifiers = connection.execute(query, parameters).fetchall()
            return [
                resource
                for row in identifiers
                if (resource := self.get_resource(connection, row["id"])) is not None
            ]

    def configuration_snapshot(
        self,
        connection: sqlite3.Connection | None = None,
    ) -> dict[str, Any]:
        owns_connection = connection is None
        active_connection = connection or self.connect()
        try:
            metadata = dict(
                active_connection.execute(
                    """
                    SELECT key, value FROM pool_metadata
                    WHERE key IN ('database.auto_migrate', 'config.disabled_resources')
                    """
                )
            )
            try:
                configuration_disabled = set(
                    json.loads(metadata.get("config.disabled_resources", "[]"))
                )
            except (json.JSONDecodeError, TypeError):
                configuration_disabled = set()
            class_names = active_connection.execute(
                "SELECT name FROM classes ORDER BY name"
            ).fetchall()
            classes = {
                row["name"]: self.get_class(active_connection, row["name"]) for row in class_names
            }
            resource_rows = active_connection.execute(
                """
                SELECT r.id, r.class_name, r.state, r.health,
                       EXISTS(
                           SELECT 1 FROM leases AS l
                           WHERE l.resource_id = r.id AND l.state = 'active'
                       ) AS active_lease
                FROM resources AS r
                ORDER BY r.id
                """
            ).fetchall()
            resources = {
                row["id"]: {
                    "class_name": row["class_name"],
                    "state": row["state"],
                    "health": row["health"],
                    "metadata": self._metadata(active_connection, row["id"]),
                    "configuration_disabled": row["id"] in configuration_disabled,
                    "active_lease": bool(row["active_lease"]),
                }
                for row in resource_rows
            }
            return {
                "database": {"auto_migrate": metadata.get("database.auto_migrate") == "true"},
                "classes": classes,
                "resources": resources,
            }
        finally:
            if owns_connection:
                active_connection.close()

    def apply_configuration(
        self,
        connection: sqlite3.Connection,
        config: PoolConfig,
        actions: list[dict[str, object]],
    ) -> None:
        timestamp = utc_now()
        resources_by_id = {resource.id: resource for resource in config.resources}
        for class_config in config.classes.values():
            connection.execute(
                """
                INSERT INTO classes (
                    name, default_ttl_seconds, stale_policy,
                    direct_ready_on_clean_release, hook_timeout
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    default_ttl_seconds = excluded.default_ttl_seconds,
                    stale_policy = excluded.stale_policy,
                    direct_ready_on_clean_release = excluded.direct_ready_on_clean_release,
                    hook_timeout = excluded.hook_timeout
                """,
                (
                    class_config.name,
                    class_config.default_ttl_seconds,
                    class_config.stale_policy,
                    int(class_config.direct_ready_on_clean_release),
                    class_config.hook_timeout,
                ),
            )
            connection.execute(
                "DELETE FROM class_hooks WHERE class_name = ?",
                (class_config.name,),
            )
            connection.executemany(
                "INSERT INTO class_hooks (class_name, phase, executable) VALUES (?, ?, ?)",
                [
                    (class_config.name, phase, executable)
                    for phase, executable in class_config.hooks.items()
                ],
            )

        disabled_resources = {
            resource_id
            for resource_id, resource in self.configuration_snapshot(connection)[
                "resources"
            ].items()
            if resource["configuration_disabled"]
        }
        for action in actions:
            if action["target_type"] != "resource":
                continue
            resource_id = str(action["target_id"])
            operation = action["action"]
            if operation == "add":
                resource = resources_by_id[resource_id]
                connection.execute(
                    """
                    INSERT INTO resources (id, class_name, state, health, updated_at)
                    VALUES (?, ?, 'ready', 'unknown', ?)
                    """,
                    (resource.id, resource.class_name, timestamp),
                )
                self._replace_resource_metadata(connection, resource.id, resource.metadata)
                self.add_event(
                    connection,
                    event_type="config_resource_added",
                    resource_id=resource_id,
                    details={
                        "class": resource.class_name,
                        "metadata": resource.metadata,
                    },
                    occurred_at=timestamp,
                )
            elif operation == "disable":
                connection.execute(
                    """
                    UPDATE resources
                    SET state = 'disabled', updated_at = ?
                    WHERE id = ?
                    """,
                    (timestamp, resource_id),
                )
                disabled_resources.add(resource_id)
                self.add_event(
                    connection,
                    event_type="config_resource_disabled",
                    resource_id=resource_id,
                    details={
                        "reason": "absent from TOML",
                        "history_preserved": True,
                    },
                    occurred_at=timestamp,
                )
            elif operation == "enable_dirty":
                resource = resources_by_id[resource_id]
                connection.execute(
                    """
                    UPDATE resources
                    SET class_name = ?, state = 'dirty', updated_at = ?
                    WHERE id = ?
                    """,
                    (resource.class_name, timestamp, resource_id),
                )
                self._replace_resource_metadata(
                    connection,
                    resource_id,
                    resource.metadata,
                )
                disabled_resources.discard(resource_id)
                self.add_event(
                    connection,
                    event_type="config_resource_enabled_dirty",
                    resource_id=resource_id,
                    details={
                        "class": resource.class_name,
                        "metadata": resource.metadata,
                    },
                    occurred_at=timestamp,
                )
            elif operation == "update":
                resource = resources_by_id[resource_id]
                state = action["details"].get("state")
                if state is None:
                    connection.execute(
                        """
                        UPDATE resources
                        SET class_name = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (resource.class_name, timestamp, resource_id),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE resources
                        SET class_name = ?, state = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (resource.class_name, state, timestamp, resource_id),
                    )
                self._replace_resource_metadata(
                    connection,
                    resource_id,
                    resource.metadata,
                )
                self.add_event(
                    connection,
                    event_type="config_resource_updated",
                    resource_id=resource_id,
                    details=action["details"],
                    occurred_at=timestamp,
                )

        connection.execute(
            """
            INSERT INTO pool_metadata (key, value)
            VALUES ('database.auto_migrate', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (str(config.database.auto_migrate).lower(),),
        )
        connection.execute(
            """
            INSERT INTO pool_metadata (key, value)
            VALUES ('config.disabled_resources', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (json.dumps(sorted(disabled_resources), separators=(",", ":")),),
        )

    def set_auto_migrate(self, enabled: bool) -> dict[str, bool]:
        with self.write() as connection:
            connection.execute(
                """
                INSERT INTO pool_metadata (key, value)
                VALUES ('database.auto_migrate', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(enabled).lower(),),
            )
        return {"auto_migrate": enabled}

    @staticmethod
    def _replace_resource_metadata(
        connection: sqlite3.Connection,
        resource_id: str,
        metadata: dict[str, object],
    ) -> None:
        connection.execute(
            "DELETE FROM resource_metadata WHERE resource_id = ?",
            (resource_id,),
        )
        connection.executemany(
            """
            INSERT INTO resource_metadata (resource_id, key, value_json)
            VALUES (?, ?, ?)
            """,
            [
                (resource_id, key, json.dumps(value, separators=(",", ":")))
                for key, value in metadata.items()
            ],
        )

    def get_class(self, connection: sqlite3.Connection, class_name: str) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT name, default_ttl_seconds, stale_policy,
                   direct_ready_on_clean_release, hook_timeout
            FROM classes WHERE name = ?
            """,
            (class_name,),
        ).fetchone()
        if row is None:
            return None
        hooks = connection.execute(
            "SELECT phase, executable FROM class_hooks WHERE class_name = ?",
            (class_name,),
        ).fetchall()
        return {
            "name": row["name"],
            "default_ttl_seconds": row["default_ttl_seconds"],
            "stale_policy": row["stale_policy"],
            "direct_ready_on_clean_release": bool(row["direct_ready_on_clean_release"]),
            "hook_timeout": row["hook_timeout"],
            "hooks": {item["phase"]: item["executable"] for item in hooks},
        }

    def get_resource(
        self, connection: sqlite3.Connection, resource_id: str
    ) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT id, class_name, state, health, updated_at
            FROM resources WHERE id = ?
            """,
            (resource_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["metadata"] = self._metadata(connection, resource_id)
        result["class"] = self.get_class(connection, row["class_name"])
        return result

    def select_ready_resource(
        self, connection: sqlite3.Connection, class_name: str
    ) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT id FROM resources
            WHERE class_name = ? AND state = 'ready'
            ORDER BY id LIMIT 1
            """,
            (class_name,),
        ).fetchone()
        return self.get_resource(connection, row["id"]) if row is not None else None

    def insert_lease(
        self,
        connection: sqlite3.Connection,
        *,
        lease_id: str,
        resource_id: str,
        holder: dict[str, object],
        acquired_at: str,
        expires_at: str,
        ttl_seconds: int,
        purpose: str | None,
        command: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO leases (
                id, resource_id, holder_json, acquired_at, expires_at,
                ttl_seconds, purpose, command, state, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
            """,
            (
                lease_id,
                resource_id,
                _json_or_none(holder),
                acquired_at,
                expires_at,
                ttl_seconds,
                purpose,
                command,
                acquired_at,
            ),
        )

    def get_lease(self, connection: sqlite3.Connection, lease_id: str) -> dict[str, Any] | None:
        row = connection.execute(
            """
            SELECT l.*, r.class_name, r.state AS resource_state,
                   c.default_ttl_seconds, c.direct_ready_on_clean_release
            FROM leases AS l
            JOIN resources AS r ON r.id = l.resource_id
            JOIN classes AS c ON c.name = r.class_name
            WHERE l.id = ?
            """,
            (lease_id,),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["holder"] = json.loads(result.pop("holder_json"))
        result["metadata"] = self._metadata(connection, row["resource_id"])
        result["direct_ready_on_clean_release"] = bool(result["direct_ready_on_clean_release"])
        return result

    def update_resource(
        self,
        connection: sqlite3.Connection,
        resource_id: str,
        *,
        state: str,
        updated_at: str,
        health: str | None = None,
        expected_state: str | None = None,
    ) -> bool:
        assignments = "state = ?, updated_at = ?"
        parameters: list[object] = [state, updated_at]
        if health is not None:
            assignments += ", health = ?"
            parameters.append(health)
        query = f"UPDATE resources SET {assignments} WHERE id = ?"
        parameters.append(resource_id)
        if expected_state is not None:
            query += " AND state = ?"
            parameters.append(expected_state)
        cursor = connection.execute(query, parameters)
        return cursor.rowcount == 1

    def update_lease(
        self,
        connection: sqlite3.Connection,
        lease_id: str,
        *,
        updated_at: str,
        expires_at: str | None = None,
        ttl_seconds: int | None = None,
        state: str | None = None,
        result: str | None = None,
        artifact: str | None = None,
        note: str | None = None,
        expected_state: str | None = None,
    ) -> bool:
        values: dict[str, object] = {"updated_at": updated_at}
        optional = {
            "expires_at": expires_at,
            "ttl_seconds": ttl_seconds,
            "state": state,
            "result": result,
            "artifact": artifact,
            "note": note,
        }
        values.update({key: value for key, value in optional.items() if value is not None})
        assignments = "revision = revision + 1, " + ", ".join(f"{key} = ?" for key in values)
        parameters = list(values.values())
        query = f"UPDATE leases SET {assignments} WHERE id = ?"
        parameters.append(lease_id)
        if expected_state is not None:
            query += " AND state = ?"
            parameters.append(expected_state)
        cursor = connection.execute(query, parameters)
        return cursor.rowcount == 1

    def add_event(
        self,
        connection: sqlite3.Connection,
        *,
        event_type: str,
        resource_id: str | None = None,
        lease_id: str | None = None,
        holder: dict[str, object] | None = None,
        result: str | None = None,
        note: str | None = None,
        artifact: str | None = None,
        details: dict[str, object] | None = None,
        occurred_at: str | None = None,
        event_id: str | None = None,
    ) -> str:
        timestamp = occurred_at or utc_now()
        identifier = event_id or make_id("event", timestamp)
        connection.execute(
            """
            INSERT INTO events (
                id, occurred_at, event_type, resource_id, lease_id, holder_json,
                result, note, artifact, details_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                identifier,
                timestamp,
                event_type,
                resource_id,
                lease_id,
                _json_or_none(holder),
                result,
                note,
                artifact,
                json.dumps(details or {}, separators=(",", ":"), sort_keys=True),
            ),
        )
        return identifier

    @staticmethod
    def _metadata(connection: sqlite3.Connection, resource_id: str) -> dict[str, Any]:
        rows = connection.execute(
            "SELECT key, value_json FROM resource_metadata WHERE resource_id = ? ORDER BY key",
            (resource_id,),
        ).fetchall()
        return {row["key"]: json.loads(row["value_json"]) for row in rows}

    @staticmethod
    def _status_row(connection: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        metadata_rows = connection.execute(
            "SELECT key, value_json FROM resource_metadata WHERE resource_id = ? ORDER BY key",
            (row["resource_id"],),
        ).fetchall()
        return {
            "resource_id": row["resource_id"],
            "resource_class": row["resource_class"],
            "state": row["state"],
            "health": row["health"],
            "lease_id": row["lease_id"],
            "expires_at": row["expires_at"],
            "metadata": {item["key"]: json.loads(item["value_json"]) for item in metadata_rows},
        }

    @staticmethod
    def _event_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": row["id"],
            "timestamp": row["occurred_at"],
            "event_type": row["event_type"],
            "resource_id": row["resource_id"],
            "lease_id": row["lease_id"],
            "holder": json.loads(row["holder_json"]) if row["holder_json"] else None,
            "result": row["result"],
            "note": row["note"],
            "artifact": row["artifact"],
            "details": json.loads(row["details_json"]),
        }


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def make_id(prefix: str, timestamp: str | None = None) -> str:
    value = timestamp or utc_now()
    date = value[:10].replace("-", "")
    return f"{prefix}-{date}-{secrets.token_hex(4)}"


def _json_or_none(value: dict[str, object] | None) -> str | None:
    if value is None:
        return None
    return json.dumps(value, separators=(",", ":"), sort_keys=True)
