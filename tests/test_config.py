import tempfile
import tomllib
from pathlib import Path

import pytest

from pool_cli.config import (
    DEFAULT_CONFIG_PATH,
    load_config,
    parse_duration,
    write_starter_config,
)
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


def test_default_config_path_is_under_pool_directory() -> None:
    assert Path(".pool/pool.toml") == DEFAULT_CONFIG_PATH


def test_load_config_resolves_hooks_and_preserves_scalar_metadata(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "15m"
stale_policy = "dirty"
direct_ready_on_clean_release = true

[classes.vm.hooks]
check = "hooks/check.sh"
recycle = "pool-recycle"
pre_lease = "hooks/pre-lease"

[[resources]]
id = "vm-01"
class = "vm"

[resources.metadata]
host = "127.0.0.1"
port = 2222
enabled = true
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
    }


def test_load_config_rejects_duplicate_resource_ids(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"

[[resources]]
id = "vm-01"
class = "vm"

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    with pytest.raises(ConfigurationError, match="duplicate resource id"):
        load_config(config)


def test_load_config_rejects_unknown_resource_class(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"

[[resources]]
id = "rig-01"
class = "rig"
"""
    )

    with pytest.raises(ConfigurationError, match="unknown class"):
        load_config(config)


@pytest.mark.parametrize(
    "metadata",
    [
        'tags = ["one", "two"]',
        "observed_at = 2026-08-01T12:00:00Z",
        'nested = {not = "scalar"}',
    ],
)
def test_load_config_rejects_non_scalar_metadata(tmp_path: Path, metadata: str) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        f"""
[classes.vm]
default_ttl = "10m"

[[resources]]
id = "vm-01"
class = "vm"

[resources.metadata]
{metadata}
"""
    )

    with pytest.raises(ConfigurationError, match="metadata value"):
        load_config(config)


def test_load_config_rejects_unknown_hook_phase(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"

[classes.vm.hooks]
surprise = "hook.sh"

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    with pytest.raises(ConfigurationError, match="hook phase"):
        load_config(config)


def test_load_config_rejects_unknown_keys(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"
extra = "nope"

[[resources]]
id = "vm-01"
class = "vm"
extra = "nope"
"""
    )

    with pytest.raises(ConfigurationError, match="unknown class option"):
        load_config(config)


def test_load_config_rejects_malformed_toml(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text("[classes.vm\ndefault_ttl =")

    with pytest.raises(ConfigurationError, match="invalid TOML"):
        load_config(config)


@pytest.mark.parametrize(
    "content",
    [
        "resources = []\n[classes]\n",
        'resources = []\n[classes.vm]\ndefault_ttl = "10m"\n',
    ],
)
def test_load_config_rejects_empty_inventory(tmp_path: Path, content: str) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(content)

    with pytest.raises(ConfigurationError, match="at least one"):
        load_config(config)


def test_write_starter_config_creates_parent_and_commented_template(tmp_path: Path) -> None:
    path = tmp_path / ".pool" / "pool.toml"

    created = write_starter_config(path)

    assert created == path.resolve()
    parsed = tomllib.loads(path.read_text())
    assert parsed == {"classes": {}}
    assert "[[resources]]" in path.read_text()
    assert all(
        line.startswith("#") or not line.strip().startswith(("id =", "class ="))
        for line in path.read_text().splitlines()
    )


def test_write_starter_config_never_overwrites_existing_file(tmp_path: Path) -> None:
    path = tmp_path / "pool.toml"
    path.write_text("original")

    with pytest.raises(ConfigurationError, match="already exists"):
        write_starter_config(path)

    assert path.read_text() == "original"


def test_write_starter_config_translates_parent_creation_error(tmp_path: Path) -> None:
    parent = tmp_path / "not-a-directory"
    parent.write_text("occupied")

    with pytest.raises(ConfigurationError, match="cannot create config"):
        write_starter_config(parent / "pool.toml")


def test_write_starter_config_leaves_no_destination_after_write_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "pool.toml"
    original = tempfile.NamedTemporaryFile

    class FailingTemporaryFile:
        def __init__(self, *args: object, **kwargs: object) -> None:
            self.file = original(*args, **kwargs)
            self.name = self.file.name

        def __enter__(self) -> "FailingTemporaryFile":
            self.file.__enter__()
            return self

        def __exit__(self, *args: object) -> None:
            self.file.__exit__(*args)

        def write(self, _content: str) -> None:
            raise OSError("simulated full filesystem")

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", FailingTemporaryFile)

    with pytest.raises(ConfigurationError, match="cannot create config"):
        write_starter_config(path)

    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


def test_hook_timeout_defaults_to_two_minutes(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"

[[resources]]
id = "vm-01"
class = "vm"
"""
    )
    loaded = load_config(config)
    assert loaded.classes["vm"].hook_timeout == 120


def test_hook_timeout_accepts_duration_string(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"
hook_timeout = "30s"

[[resources]]
id = "vm-01"
class = "vm"
"""
    )
    loaded = load_config(config)
    assert loaded.classes["vm"].hook_timeout == 30


def test_hook_timeout_accepts_integer_seconds(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"
hook_timeout = 45

[[resources]]
id = "vm-01"
class = "vm"
"""
    )
    loaded = load_config(config)
    assert loaded.classes["vm"].hook_timeout == 45


def test_hook_timeout_rejects_invalid_value(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]
default_ttl = "10m"
hook_timeout = "bad"

[[resources]]
id = "vm-01"
class = "vm"
"""
    )
    with pytest.raises(ConfigurationError):
        load_config(config)


@pytest.mark.parametrize("value", ["true", "false"])
def test_hook_timeout_rejects_boolean(tmp_path: Path, value: str) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        f"""
[classes.vm]
default_ttl = "10m"
hook_timeout = {value}

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    with pytest.raises(ConfigurationError, match="hook_timeout"):
        load_config(config)


@pytest.mark.parametrize(("value", "expected"), [("true", True), ("false", False)])
def test_database_auto_migrate_accepts_boolean(
    tmp_path: Path, value: str, expected: bool
) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        f"""
[database]
auto_migrate = {value}

[classes.vm]

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    assert load_config(config).database.auto_migrate is expected


def test_database_auto_migrate_defaults_false(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        """
[classes.vm]

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    assert load_config(config).database.auto_migrate is False


@pytest.mark.parametrize("database", ['auto_migrate = "yes"', "extra = true"])
def test_database_settings_reject_invalid_options(tmp_path: Path, database: str) -> None:
    config = tmp_path / "pool.toml"
    config.write_text(
        f"""
[database]
{database}

[classes.vm]

[[resources]]
id = "vm-01"
class = "vm"
"""
    )

    with pytest.raises(ConfigurationError, match="database"):
        load_config(config)
