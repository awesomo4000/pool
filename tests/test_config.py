from pathlib import Path

import pytest

from pool_cli.config import load_config, parse_duration
from pool_cli.errors import ConfigurationError


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("1s", 1), ("15m", 900), ("2h", 7200), ("3d", 259200)],
)
def test_parse_duration_units(value: str, seconds: int) -> None:
    assert parse_duration(value) == seconds


@pytest.mark.parametrize("value", ["", "0s", "-1m", "1.5h", "12", "yes", True])
def test_parse_duration_rejects_invalid_values(value: object) -> None:
    with pytest.raises(ConfigurationError):
        parse_duration(value)  # type: ignore[arg-type]


def test_load_config_resolves_hooks_and_preserves_scalar_metadata(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes:
  vm:
    default_ttl: 15m
    stale_policy: dirty
    direct_ready_on_clean_release: true
    hooks:
      check: hooks/check.sh
      recycle: pool-recycle
      pre_lease: hooks/pre-lease
resources:
  - id: vm-01
    class: vm
    metadata:
      host: 127.0.0.1
      port: 2222
      enabled: true
      optional:
      unsafe-key: kept
"""
    )

    loaded = load_config(config)

    class_config = loaded.classes["vm"]
    assert class_config.default_ttl_seconds == 900
    assert class_config.direct_ready_on_clean_release is True
    assert class_config.hooks["check"] == str((tmp_path / "hooks/check.sh").resolve())
    assert class_config.hooks["recycle"] == "pool-recycle"
    assert loaded.resources[0].metadata == {
        "host": "127.0.0.1",
        "port": 2222,
        "enabled": True,
        "optional": None,
        "unsafe-key": "kept",
    }


def test_load_config_rejects_duplicate_resource_ids(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes: {vm: {default_ttl: 10m}}
resources:
  - {id: vm-01, class: vm}
  - {id: vm-01, class: vm}
"""
    )

    with pytest.raises(ConfigurationError, match="duplicate resource id"):
        load_config(config)


def test_load_config_rejects_unknown_resource_class(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes: {vm: {default_ttl: 10m}}
resources:
  - {id: rig-01, class: rig}
"""
    )

    with pytest.raises(ConfigurationError, match="unknown class"):
        load_config(config)


def test_load_config_rejects_nested_metadata(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes: {vm: {default_ttl: 10m}}
resources:
  - id: vm-01
    class: vm
    metadata: {nested: {not: scalar}}
"""
    )

    with pytest.raises(ConfigurationError, match="metadata value"):
        load_config(config)


def test_load_config_rejects_unknown_hook_phase(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes:
  vm:
    default_ttl: 10m
    hooks: {surprise: hook.sh}
resources: [{id: vm-01, class: vm}]
"""
    )

    with pytest.raises(ConfigurationError, match="hook phase"):
        load_config(config)


def test_load_config_rejects_unknown_keys(tmp_path: Path) -> None:
    config = tmp_path / "pool.yaml"
    config.write_text(
        """
classes: {vm: {default_ttl: 10m, extra: nope}}
resources: [{id: vm-01, class: vm, extra: nope}]
"""
    )

    with pytest.raises(ConfigurationError, match="unknown class option"):
        load_config(config)
