# TOML configuration and `.pool` initialization design

## Goal

Use TOML as the human-editable desired inventory, keep default setup under `.pool/`, and make SQLite the sole runtime source of truth after explicit initialization or configuration application.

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

## Runtime authority and schema policy

Normal lease, status, hook, and administrative commands read only SQLite. TOML edits never mutate a live pool implicitly. The stable `pool_metadata` table stores `database.auto_migrate`; new databases import it from TOML and existing databases without the key treat it as `false`.

Every normal database connection compares the stored schema version with the version required by the running CLI. An older database migrates transactionally only when the stored policy is `true`; otherwise the command fails before its requested operation and prints the exact `pool db upgrade --db FILE` command. A database newer than the CLI always fails with guidance to upgrade the CLI.

`pool db version` reports versions without migrating. `pool db upgrade` explicitly applies each required migration in order. Its optional `--config FILE` imports only the future auto-migration policy; it does not synchronize inventory.

Hook subprocesses receive `SIGTERM` as a process group when their configured execution timeout expires. Pool waits up to five seconds for cooperative cleanup, returning earlier when the group exits, then escalates the remaining group to `SIGKILL`.

## TOML shape

```toml
[database]
auto_migrate = false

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

## Configuration inspection and application

`config show` renders the effective database policy, classes, hooks, resources, and metadata as human-readable tables; `--json` emits the same structure for scripts. The remaining commands compare that effective configuration with TOML:

```sh
pool config show --db .pool/pool.sqlite
pool config diff --config .pool/pool.toml --db .pool/pool.sqlite
pool config apply --config .pool/pool.toml --db .pool/pool.sqlite --dry-run
pool config apply --config .pool/pool.toml --db .pool/pool.sqlite
pool config set auto-migrate true --db .pool/pool.sqlite
```

`config diff` and `config apply --dry-run` share one planner and perform no writes. `config apply` executes the complete plan in one transaction. It updates the stored database policy, class lease settings, hooks, resource classes, and metadata; adds new resources as `ready`; and removes obsolete hooks.

A database resource absent from TOML is preserved but set to `disabled`, with an explicit `DISABLE ... absent from TOML; history preserved` action in human output and a structured action in JSON. Pool records configuration-disabled resource IDs in `pool_metadata`, allowing a later apply to distinguish them from deliberate administrative disables. An absent actively leased resource is a conflict that aborts the complete apply. A resource reintroduced after configuration-based disabling becomes `dirty` so it must pass health recovery before leasing. Changing the class of an actively leased resource is also a conflict; a non-leased class change succeeds and makes the resource `dirty`.

Operational states otherwise remain unchanged. Historical classes retained only by disabled archival resources are not repeatedly reported as drift. After a successful apply, a repeated diff is empty.

## Dependencies and compatibility

Parsing uses Python 3.11's `tomllib`. The project removes the external configuration-parser dependency and all references to the previous format. This is a clean cutover: existing inventory files must be rewritten as TOML before upgrading.

## Verification

Tests cover TOML parsing and validation, relative hooks, starter creation, no-overwrite behavior, default and explicit paths, JSON scaffold output, empty-inventory rejection, schema mismatch failures, manual and opted-in upgrades, newer-schema rejection, configuration show/diff/dry-run/apply, conspicuous resource disabling, transactional conflict rollback, five-second subprocess cleanup, and the full init/lease/release/hook workflow.
