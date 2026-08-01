# TOML configuration and `.pool` initialization design

## Goal

Use TOML as the only inventory format and keep all default runtime setup under `.pool/`.

## Default paths

- Inventory: `.pool/pool.toml`
- Database: `.pool/pool.sqlite`
- `POOL_DB` continues to override the default database path.
- `--config` and `--db` continue to support explicit paths.

## `pool init` behavior

`pool init` no longer requires `--config`.

When the selected configuration file does not exist, `pool init` creates its parent directory and writes a commented starter inventory. It reports the new path and exits successfully without creating a database. The user edits the file, then runs `pool init` again to validate the inventory and create the database.

An explicit missing `--config` path receives the same scaffold behavior. Existing files are never overwritten. An existing initialized database is never replaced or merged.

JSON scaffold output contains the configuration path, `created: true`, and `database: null`. Database initialization output contains the configuration path, database path, class count, resource count, and `created: false`.

## TOML shape

```toml
[classes.test-vm]
default_ttl = "15m"
stale_policy = "dirty"
direct_ready_on_clean_release = false

[classes.test-vm.hooks]
check = "../pool-hooks/check.sh"
recycle = "../pool-hooks/recycle.sh"

[[resources]]
id = "test-vm-01"
class = "test-vm"

[resources.metadata]
host = "127.0.0.1"
ssh_port = 2222
```

Hook paths containing `/` remain relative to the configuration file. Bare executable names continue to use `PATH` lookup. Metadata remains limited to strings, integers, floats, and booleans; TOML date/time values, arrays, and nested tables are rejected.

The starter file contains commented examples rather than active fake resources. Loading an inventory with no classes or no resources fails with a direct configuration error, preventing creation of an unusable empty database.

## Dependencies and compatibility

Parsing uses Python 3.11's `tomllib`. The project removes the external configuration-parser dependency and all references to the previous format. This is a clean cutover: existing inventory files must be rewritten as TOML before upgrading.

## Verification

Tests cover TOML parsing and validation, relative hooks, starter creation, no-overwrite behavior, default paths, explicit paths, JSON scaffold output, empty-inventory rejection, dependency removal, and the full init/lease/release/hook workflow. A repository-wide search must find no references to the removed format or parser.
