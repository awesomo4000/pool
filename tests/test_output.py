import json
import shlex
import sys

from pool_cli.output import enrich_purpose, render_json, render_lease_shell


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


def test_enrich_purpose_parses_json_object() -> None:
    result = enrich_purpose('{"job_id": "job-123", "attempt": "1"}')
    assert result == {"job_id": "job-123", "attempt": "1"}


def test_enrich_purpose_parses_json_array() -> None:
    result = enrich_purpose("[1, 2, 3]")
    assert result == [1, 2, 3]


def test_enrich_purpose_preserves_plain_string() -> None:
    assert enrich_purpose("just a note") == "just a note"


def test_enrich_purpose_preserves_bare_number_string() -> None:
    # A bare number like "42" shouldn't be coerced to int
    assert enrich_purpose("42") == "42"


def test_enrich_purpose_preserves_none() -> None:
    assert enrich_purpose(None) is None


def test_enrich_purpose_preserves_invalid_json() -> None:
    assert enrich_purpose("{not valid json") == "{not valid json"


def test_enrich_purpose_preserves_json_beyond_recursion_limit() -> None:
    depth = sys.getrecursionlimit() + 100
    value = "[" * depth + "]" * depth

    assert enrich_purpose(value) == value
