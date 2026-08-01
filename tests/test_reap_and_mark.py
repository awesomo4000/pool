from datetime import timedelta
from pathlib import Path

import pytest

from pool_cli.errors import StateConflict
from pool_cli.service import PoolService
from tests.test_leases import BASE_TIME, holder, initialized_database, service


def reaper(db, *, minutes: int, liveness: str) -> PoolService:
    return PoolService(
        db,
        holder_factory=holder,
        now=lambda: BASE_TIME + timedelta(minutes=minutes),
        liveness=lambda _holder: liveness,
    )


def test_expiration_wins_even_when_holder_is_alive(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm", ttl_seconds=60)

    results = reaper(db, minutes=2, liveness="alive").reap()

    assert results == [
        {
            "lease_id": lease["lease_id"],
            "resource_id": "vm-01",
            "lease_state": "expired",
            "resource_state": "dirty",
        }
    ]
    assert db.status()[0]["state"] == "dirty"
    assert db.history()[-1]["event_type"] == "lease_expired"


def test_proven_dead_holder_is_reclaimed_before_expiry(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm", ttl_seconds=600)

    results = reaper(db, minutes=1, liveness="dead").reap()

    assert results[0]["lease_id"] == lease["lease_id"]
    assert results[0]["lease_state"] == "reclaimed"
    assert results[0]["resource_state"] == "dirty"
    assert db.history()[-1]["event_type"] == "lease_reclaimed"


def test_unknown_holder_stays_active_until_ttl(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    service(db).lease("vm", ttl_seconds=600)

    assert reaper(db, minutes=1, liveness="unknown").reap() == []
    assert db.status()[0]["state"] == "leased"


def test_reap_skips_a_lease_changed_after_candidate_scan(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    lease = service(db).lease("vm", ttl_seconds=60)
    pool = reaper(db, minutes=2, liveness="alive")
    candidates = db.active_leases()
    service(db, now=BASE_TIME + timedelta(minutes=1)).renew(str(lease["lease_id"]), ttl_seconds=600)

    assert pool._reap_candidates(candidates) == []
    assert db.status()[0]["state"] == "leased"


def test_mark_requires_force_and_records_audit_events(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    pool = service(db)

    with pytest.raises(StateConflict, match="requires --force"):
        pool.mark("vm-01", "dirty", note="maintenance", force=False)

    marked = pool.mark("vm-01", "disabled", note="maintenance", force=True)

    assert marked == {
        "resource_id": "vm-01",
        "previous_state": "ready",
        "resource_state": "disabled",
    }
    assert [event["event_type"] for event in db.history()][-2:] == [
        "resource_marked",
        "forced_action",
    ]
    assert db.history()[-2]["note"] == "maintenance"


def test_mark_rejects_leased_resource(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    service(db).lease("vm")

    with pytest.raises(StateConflict, match="active lease"):
        service(db).mark("vm-01", "ready", note=None, force=True)


def test_mark_rejects_unsupported_state(tmp_path: Path) -> None:
    db = initialized_database(tmp_path)
    with pytest.raises(StateConflict, match="cannot mark"):
        service(db).mark("vm-01", "leased", note=None, force=True)
