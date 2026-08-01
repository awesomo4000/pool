import json
import shlex

from pool_cli.output import render_json, render_lease_shell


def sample_lease() -> dict[str, object]:
    return {
        "lease_id": "lease-1",
        "resource_id": "vm-01",
        "resource_class": "vm",
        "expires_at": "2026-08-01T00:00:00Z",
        "holder_uuid": "holder-1",
        "pool_db": "/tmp/pool db.sqlite",
        "metadata": {
            "label": "a'b",
            "bad-key": "json only",
            "resource_id": "must not override",
            "count": 2,
            "enabled": True,
            "optional": None,
        },
    }


def test_shell_output_is_safe_and_omits_unsafe_metadata() -> None:
    rendered = render_lease_shell(sample_lease())
    assignments = dict(line.split("=", 1) for line in rendered.splitlines() if line.strip())

    assert shlex.split(assignments["POOL_DB"])[0] == "/tmp/pool db.sqlite"
    assert shlex.split(assignments["LABEL"])[0] == "a'b"
    assert assignments["RESOURCE_ID"] == "vm-01"
    assert assignments["COUNT"] == "2"
    assert assignments["ENABLED"] == "true"
    assert assignments["OPTIONAL"] == "''"
    assert "BAD-KEY" not in assignments


def test_shell_output_contains_required_variables_in_stable_order() -> None:
    keys = [line.split("=", 1)[0] for line in render_lease_shell(sample_lease()).splitlines()]
    assert keys[:6] == [
        "LEASE_ID",
        "RESOURCE_ID",
        "RESOURCE_CLASS",
        "EXPIRES_AT",
        "HOLDER_UUID",
        "POOL_DB",
    ]


def test_json_output_retains_complete_metadata() -> None:
    decoded = json.loads(render_json(sample_lease()))
    assert decoded["metadata"]["bad-key"] == "json only"
    assert decoded["metadata"]["optional"] is None
