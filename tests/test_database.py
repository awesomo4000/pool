import sqlite3
from pathlib import Path

import pytest

from pool_cli.database import Database
from pool_cli.errors import DatabaseVersionError, StateConflict
from pool_cli.models import ClassConfig, DatabaseConfig, PoolConfig, ResourceConfig


@pytest.fixture
def pool_config(tmp_path: Path) -> PoolConfig:
    return PoolConfig(
        source=tmp_path / "pool.toml",
        classes={
            "vm": ClassConfig(
                name="vm",
                default_ttl_seconds=900,
                hooks={"check": "/tmp/check-vm", "recycle": "recycle-vm"},
            ),
            "rig": ClassConfig(name="rig", default_ttl_seconds=300),
        },
        resources=(
            ResourceConfig("vm-02", "vm", {"host": "127.0.0.1", "port": 2223}),
            ResourceConfig("rig-01", "rig", {"device": "/tmp/test-rig"}),
            ResourceConfig("vm-01", "vm", {"host": "127.0.0.1", "port": 2222}),
        ),
    )


def test_initialize_records_inventory_and_events(tmp_path: Path, pool_config: PoolConfig) -> None:
    db = Database(tmp_path / "nested" / "pool.sqlite")

    db.initialize(pool_config)

    rows = db.status()
    assert [row["resource_id"] for row in rows] == ["rig-01", "vm-01", "vm-02"]
    assert rows[1] == {
        "resource_id": "vm-01",
        "resource_class": "vm",
        "state": "ready",
        "health": "unknown",
        "lease_id": None,
        "expires_at": None,
        "metadata": {"host": "127.0.0.1", "port": 2222},
    }
    assert [event["event_type"] for event in db.history()] == [
        "resource_added",
        "resource_added",
        "resource_added",
    ]
    assert [event["resource_id"] for event in db.history()] == [
        "vm-02",
        "rig-01",
        "vm-01",
    ]


@pytest.mark.parametrize("auto_migrate", [False, True])
def test_initialize_records_schema_and_migration_policy(
    tmp_path: Path, pool_config: PoolConfig, auto_migrate: bool
) -> None:
    configured = PoolConfig(
        source=pool_config.source,
        classes=pool_config.classes,
        resources=pool_config.resources,
        database=DatabaseConfig(auto_migrate=auto_migrate),
    )
    db = Database(tmp_path / "pool.sqlite")

    db.initialize(configured)

    with sqlite3.connect(db.path) as connection:
        metadata = dict(connection.execute("SELECT key, value FROM pool_metadata"))
    assert metadata["schema_version"] == "2"
    assert metadata["database.auto_migrate"] == str(auto_migrate).lower()


def test_status_filters_by_class(tmp_path: Path, pool_config: PoolConfig) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)

    assert [row["resource_id"] for row in db.status("vm")] == ["vm-01", "vm-02"]


def test_history_filters_by_resource_and_lease(tmp_path: Path, pool_config: PoolConfig) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)
    with db.write() as connection:
        db.add_event(
            connection,
            event_type="test_event",
            resource_id="vm-01",
            lease_id="lease-test",
            holder={"uuid": "holder-test"},
            result="ok",
            note="recorded",
            artifact="/tmp/test-artifact",
            details={"answer": 42},
        )

    resource_events = db.history(resource_id="vm-01")
    lease_events = db.history(lease_id="lease-test")
    assert [event["event_type"] for event in resource_events] == [
        "resource_added",
        "test_event",
    ]
    assert lease_events == [resource_events[-1]]
    assert lease_events[0]["holder"] == {"uuid": "holder-test"}
    assert lease_events[0]["details"] == {"answer": 42}


def test_initialize_rejects_database_with_inventory(
    tmp_path: Path, pool_config: PoolConfig
) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)

    with pytest.raises(StateConflict, match="already initialized"):
        db.initialize(pool_config)


def test_initialize_rejects_classes_only_database(tmp_path: Path) -> None:
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={"empty": ClassConfig("empty", 60)},
        resources=(),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)

    with pytest.raises(StateConflict, match="already initialized"):
        db.initialize(config)


def test_connections_enable_foreign_keys_wal_and_busy_timeout(
    tmp_path: Path, pool_config: PoolConfig
) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)

    with sqlite3.connect(db.path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with db.connect() as connection:
        assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_write_rolls_back_on_error(tmp_path: Path, pool_config: PoolConfig) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)

    with pytest.raises(RuntimeError, match="abort"), db.write() as connection:
        connection.execute("UPDATE resources SET state = 'dirty' WHERE id = 'vm-01'")
        raise RuntimeError("abort")

    assert db.status("vm")[0]["state"] == "ready"


def create_legacy_database(
    path: Path,
    *,
    auto_migrate: bool | None = None,
    schema_version: int | None = None,
) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE pool_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE classes (
                name TEXT PRIMARY KEY,
                default_ttl_seconds INTEGER NOT NULL,
                stale_policy TEXT NOT NULL,
                direct_ready_on_clean_release INTEGER NOT NULL
            );
            CREATE TABLE class_hooks (
                class_name TEXT NOT NULL,
                phase TEXT NOT NULL,
                executable TEXT NOT NULL,
                PRIMARY KEY (class_name, phase)
            );
            INSERT INTO pool_metadata (key, value) VALUES ('initialized', '1');
            INSERT INTO classes (
                name, default_ttl_seconds, stale_policy,
                direct_ready_on_clean_release
            ) VALUES ('vm', 600, 'dirty', 0);
            """
        )
        if auto_migrate is not None:
            connection.execute(
                "INSERT INTO pool_metadata (key, value) VALUES ('database.auto_migrate', ?)",
                (str(auto_migrate).lower(),),
            )
        if schema_version is not None:
            connection.execute(
                "INSERT INTO pool_metadata (key, value) VALUES ('schema_version', ?)",
                (str(schema_version),),
            )


def test_connect_rejects_legacy_database_when_auto_migration_is_disabled(
    tmp_path: Path,
) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path)

    with pytest.raises(DatabaseVersionError) as raised:
        Database(path).connect()

    assert raised.value.current_version == 1
    assert raised.value.required_version == 2
    assert f"pool db upgrade --db {path}" in str(raised.value)
    with sqlite3.connect(path) as connection:
        assert "hook_timeout" not in {
            row[1] for row in connection.execute("PRAGMA table_info(classes)")
        }


def test_connect_migrates_legacy_database_when_policy_opts_in(tmp_path: Path) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path, auto_migrate=True)

    db = Database(path)
    with db.connect() as connection:
        class_config = db.get_class(connection, "vm")
        metadata = dict(connection.execute("SELECT key, value FROM pool_metadata"))

    assert class_config is not None
    assert class_config["hook_timeout"] == 120
    assert metadata["schema_version"] == "2"


def test_upgrade_migrates_legacy_database_explicitly(tmp_path: Path) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path)
    db = Database(path)

    result = db.upgrade()

    assert result == {
        "from_version": 1,
        "to_version": 2,
        "migrated": True,
        "auto_migrate": False,
    }
    with db.connect() as connection:
        assert db.get_class(connection, "vm")["hook_timeout"] == 120


def test_connect_rejects_database_newer_than_cli(tmp_path: Path) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path, schema_version=999)

    with pytest.raises(DatabaseVersionError, match="newer than supported"):
        Database(path).connect()


def test_schema_status_never_migrates(tmp_path: Path) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path, auto_migrate=True)

    assert Database(path).schema_status() == {
        "current_version": 1,
        "required_version": 2,
        "auto_migrate": True,
    }
    with sqlite3.connect(path) as connection:
        assert "hook_timeout" not in {
            row[1] for row in connection.execute("PRAGMA table_info(classes)")
        }


def test_schema_status_preserves_journal_mode(tmp_path: Path) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path)
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"

    Database(path).schema_status()

    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_schema_status_does_not_create_a_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "missing.sqlite"

    with pytest.raises(sqlite3.OperationalError):
        Database(path).schema_status()

    assert not path.exists()


def test_upgrade_rejects_newer_schema_seen_after_write_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "pool.sqlite"
    create_legacy_database(path)
    database = Database(path)
    observed_states = iter(((1, False), (999, False)))
    monkeypatch.setattr(database, "_schema_state", lambda _connection: next(observed_states))

    with pytest.raises(DatabaseVersionError, match="newer than supported"):
        database.upgrade()
