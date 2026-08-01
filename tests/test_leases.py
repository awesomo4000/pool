from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from pool_cli.database import Database
from pool_cli.errors import NoResourceAvailable, NotOwned
from pool_cli.identity import caller_owns
from pool_cli.models import ClassConfig, Holder, PoolConfig, ResourceConfig
from pool_cli.service import PoolService

BASE_TIME = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)


def holder(uuid: str = "holder-one", *, pid: int = 101) -> Holder:
    return Holder(
        user="tester",
        host="test-host",
        pid=pid,
        parent_pid=1,
        process_start=1234.5,
        terminal="/tmp/test-terminal",
        cwd="/tmp/test-work",
        command_line="test-shell",
        uuid=uuid,
    )


def initialized_database(tmp_path: Path, *, direct_ready: bool = False) -> Database:
    config = PoolConfig(
        source=tmp_path / "pool.toml",
        classes={"vm": ClassConfig("vm", 600, direct_ready_on_clean_release=direct_ready)},
        resources=(
            ResourceConfig(
                "vm-01",
                "vm",
                {"host": "127.0.0.1", "label": "value with spaces", "bad-key": "kept"},
            ),
        ),
    )
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(config)
    return db


def service(db: Database, identity: Holder | None = None, now: datetime = BASE_TIME) -> PoolService:
    current_holder = identity or holder()
    return PoolService(db, holder_factory=lambda: current_holder, now=lambda: now)


def test_lease_returns_resource_metadata_and_ttl(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)

    lease = service(db).lease("vm", ttl_seconds=900, purpose="integration test")

    assert lease["resource_id"] == "vm-01"
    assert lease["resource_class"] == "vm"
    assert lease["ttl_seconds"] == 900
    assert lease["purpose"] == "integration test"
    assert lease["holder_uuid"] == "holder-one"
    assert lease["pool_db"] == str(db.path)
    assert lease["metadata"]["bad-key"] == "kept"
    assert lease["expires_at"] == "2026-08-01T12:15:00Z"
    assert db.status()[0]["state"] == "leased"
    assert db.history()[-1]["event_type"] == "lease_acquired"


def test_lease_uses_class_default_ttl(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm")
    assert lease["expires_at"] == "2026-08-01T12:10:00Z"


def test_lease_raises_when_no_resource_is_ready(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    pool = service(db)
    pool.lease("vm")

    with pytest.raises(NoResourceAvailable) as error:
        pool.lease("vm")

    assert error.value.exit_code == 3


def test_concurrent_callers_never_receive_the_same_resource(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    barrier = Barrier(2)

    def acquire(index: int) -> tuple[str, str]:
        barrier.wait()
        try:
            lease = service(db, holder(f"holder-{index}", pid=100 + index)).lease("vm")
            return "ok", str(lease["resource_id"])
        except NoResourceAvailable:
            return "unavailable", ""

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(acquire, (1, 2)))

    assert sorted(results) == [("ok", "vm-01"), ("unavailable", "")]


def test_renew_requires_owner_and_uses_current_time(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm")
    later = BASE_TIME + timedelta(minutes=5)

    renewed = service(db, now=later).renew(str(lease["lease_id"]), ttl_seconds=120)

    assert renewed["expires_at"] == "2026-08-01T12:07:00Z"
    assert renewed["ttl_seconds"] == 120
    assert db.history()[-1]["event_type"] == "lease_renewed"


def test_renew_rejects_different_holder_but_force_is_audited(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm")
    other = service(db, holder("holder-two", pid=202))

    with pytest.raises(NotOwned) as error:
        other.renew(str(lease["lease_id"]))
    assert error.value.exit_code == 5

    other.renew(str(lease["lease_id"]), force=True)
    assert [event["event_type"] for event in db.history()][-2:] == [
        "lease_renewed",
        "forced_action",
    ]


def test_holder_uuid_environment_is_an_exact_owner_match() -> None:
    original = holder("holder-one", pid=101)
    different_process = holder("holder-two", pid=202)
    assert caller_owns(original, different_process, "holder-one") is True
    assert caller_owns(original, different_process, "wrong") is False
    assert caller_owns(original, holder("new-uuid", pid=101), None) is True
    assert caller_owns(original, holder("new-uuid", pid=101), "wrong") is True


@pytest.mark.parametrize(
    ("result", "resource_state"),
    [
        ("clean", "dirty"),
        ("dirty", "dirty"),
        ("crashed", "dirty"),
        ("failed", "dirty"),
        ("dead", "dead"),
    ],
)
def test_release_applies_conservative_result_policy(
    tmp_path: Path, result: str, resource_state: str
) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm")

    released = service(db).release(
        str(lease["lease_id"]),
        result=result,
        artifact="/tmp/test-artifact",
        note="test note",
    )

    assert released["lease_state"] == "released"
    assert released["resource_state"] == resource_state
    assert db.history()[-1]["artifact"] == "/tmp/test-artifact"


def test_clean_release_can_return_directly_to_ready(tmp_path: Path) -> None:
    db = initialized_database(tmp_path, direct_ready=True)
    lease = service(db).lease("vm")
    released = service(db).release(str(lease["lease_id"]), result="clean")
    assert released["resource_state"] == "ready"
