# POOL(1)

## NAME

**pool** — lease named local resources from a shared inventory

## SYNOPSIS

```text
pool init --config FILE [--db FILE]
pool db version [--db FILE] [--json]
pool db upgrade [--db FILE] [--config FILE] [--json]
pool config show [--db FILE] [--json]
pool config diff [--config FILE] [--db FILE] [--json]
pool config apply [--config FILE] [--db FILE] [--dry-run] [--json]
pool config set auto-migrate true|false [--db FILE] [--json]
pool status [--class CLASS] [--json]
pool lease CLASS [--ttl DURATION] [--purpose TEXT] [--wait] [--timeout DURATION]
pool renew LEASE_ID [--ttl DURATION] [--force]
pool release LEASE_ID --result RESULT [--artifact FILE] [--note TEXT] [--force]
pool reap
pool check RESOURCE_ID | --class CLASS | --all
pool recycle RESOURCE_ID | --class CLASS --dirty
pool mark RESOURCE_ID STATE --force [--note TEXT]
pool history [RESOURCE_ID] [--resource RESOURCE_ID] [--lease LEASE_ID] [--json]
```

State commands accept `--db FILE`. Inspection and planning commands accept `--json`.

## DESCRIPTION

**pool** manages leases for finite resources such as test VMs, lab hosts, serial rigs, hardware devices, database schemas, or network tunnels. A client leases a specific resource, renews the lease while it is in use, and releases it when finished. Expired leases and dead local holders can be reclaimed with `pool reap`.

State is kept in a local SQLite database. No daemon is required. Resource-specific work belongs in executable `check` and `recycle` hooks; **pool** only manages inventory, leases, holder identity, state transitions, and history.

Only resources in the `ready` state may be leased. Resources normally become `dirty` after use and must pass a check before returning to `ready`.

## INSTALLATION

Install from a checkout:

```sh
uv tool install .
```

Install from GitHub:

```sh
uv tool install git+https://github.com/awesomo4000/pool.git
```

Run from a development checkout without installing:

```sh
uv sync
uv run pool --help
```

Python 3.11 or newer is required.

## CONFIGURATION

The inventory is a TOML file. Classes define lease policy and hooks; resources provide stable IDs and arbitrary scalar metadata.

```toml
[database]
auto_migrate = false

[classes.test-vm]
default_ttl = "15m"
stale_policy = "dirty"
direct_ready_on_clean_release = false
hook_timeout = "2m"

[classes.test-vm.hooks]
check = "../pool-hooks/check.sh"
recycle = "../pool-hooks/recycle.sh"

[[resources]]
id = "test-vm-01"
class = "test-vm"

[resources.metadata]
host = "127.0.0.1"
ssh_port = 2222

[[resources]]
id = "test-vm-02"
class = "test-vm"

[resources.metadata]
host = "127.0.0.1"
ssh_port = 2223
```

TOML is desired configuration; SQLite is authoritative while commands run. Editing
TOML does not change an initialized pool. Preview and apply changes explicitly:

```sh
pool config diff
pool config apply --dry-run
pool config apply
```

Application is transactional. Resources removed from TOML are preserved and
configuration-disabled rather than deleted. Reintroduced resources become `dirty`.
An active lease prevents removal or a class change and aborts the entire apply.

Database schema migration is also explicit by default:

```sh
pool db version
pool db upgrade
pool config set auto-migrate true
```

The final command opts this database into automatic future migrations. New
databases import the default policy from `[database].auto_migrate`. When migration
is disabled, an older database fails before the requested operation and prints
the exact `pool db upgrade --db FILE` command to run.

Hook paths containing `/` are resolved relative to the configuration file. Bare executable names are found through `PATH`.

The first zero-option initialization creates a commented starter inventory:

```sh
pool init
$EDITOR .pool/pool.toml
pool init
```

The first command creates `.pool/pool.toml` and stops without creating a database. After at least one class and resource are configured, the second command imports the inventory into `.pool/pool.sqlite`. Neither file is overwritten.

Use explicit paths when the project layout differs:

```sh
pool init --config path/to/pool.toml --db path/to/pool.sqlite
```

The database path is selected in this order:

1. `--db FILE`
2. `POOL_DB`
3. `.pool/pool.sqlite`

For example:

```sh
export POOL_DB="$PWD/.pool/pool.sqlite"
pool init
```

## UPGRADING AN EXISTING POOL

This release changes two previously implicit operations into explicit operator
actions:

- Installing a newer CLI does not migrate an existing database unless that
  database has opted into automatic migration.
- Editing `pool.toml` does not change an initialized pool until the configuration
  is applied.

For the default paths, upgrade and synchronize an existing pool with:

```sh
pool db version
pool db upgrade
pool config show
pool config diff
pool config apply --dry-run
pool config apply
```

`pool db version` never migrates or creates a database. If a normal command finds
an older schema while automatic migration is disabled, it stops before doing any
work and prints the exact `pool db upgrade --db FILE` command to run.

Review the configuration plan before applying it. Removed resources are retained
as `disabled` so their leases and history remain available. Reintroduced resources
become `dirty` and require recovery before leasing. Removing, changing the class
of, or reintroducing an actively leased resource is a conflict; the complete
configuration transaction is rolled back.

To opt one database into automatic migrations for future CLI upgrades:

```sh
pool config set auto-migrate true
```

This setting affects schema migrations only. TOML inventory changes always require
an explicit `pool config apply`.

## BASIC USE

Inspect the pool:

```sh
pool status
```

Lease a resource and load its metadata into the current shell:

```sh
eval "$(pool lease test-vm --purpose 'routine maintenance' --ttl 15m)"
```

The output includes `LEASE_ID`, `RESOURCE_ID`, `RESOURCE_CLASS`, `EXPIRES_AT`, `HOLDER_UUID`, `POOL_DB`, and shell-safe resource metadata. For the configuration above, `ssh_port` becomes `SSH_PORT`.

Use the resource:

```sh
ssh -p "$SSH_PORT" "$HOST"
```

Renew the lease if the work continues:

```sh
pool renew "$LEASE_ID" --ttl 15m
```

Release it when finished:

```sh
pool release "$LEASE_ID" --result clean
```

A conservative release leaves the resource `dirty`. Recycle dirty resources and run their checks:

```sh
pool recycle --class test-vm --dirty
```

The usual lifecycle is:

```text
ready -> leased -> dirty -> recycling -> checking -> ready
```

## COMMANDS

### `pool init`

Create a new SQLite database and import an inventory. An initialized database is not silently merged or replaced.

### `pool db version` and `pool db upgrade`

`pool db version` inspects the database and required CLI schema versions without
migrating. `pool db upgrade` applies every required migration transactionally.
Pass `--config FILE` to the upgrade command only when the future auto-migration
policy should also be imported from TOML.

### `pool config show`, `diff`, `apply`, and `set`

`pool config show` reports the effective database configuration. `pool config
diff` and `pool config apply --dry-run` return the same no-write plan. `pool
config apply` writes that plan atomically; conflicts leave all configuration
unchanged. `pool config set auto-migrate true|false` changes the migration policy
stored in that database.

### `pool status`

Show resources, states, health, active leases, and remaining lease time. Use `--class CLASS` to filter the table.

### `pool lease`

Atomically select one ready resource from a class. Without `--wait`, the command exits with status 3 when none is available. With `--wait`, it waits until a resource is ready or `--timeout` expires.

Durations are positive integers followed by `s`, `m`, `h`, or `d`, such as `30s`, `15m`, `2h`, or `1d`.

`--purpose TEXT` records what the holder intends to do with the resource. The original text is stored in SQLite. When the text is a JSON object or array, `--json` output decodes it into the corresponding structured value; other values remain strings.

### `pool renew`

Extend an active lease from the current time. The caller must match the original holder unless `--force` is used.

### `pool release`

Release a lease with one of these results:

| Result | Resource state |
|---|---|
| `clean` | `dirty`, unless the class permits direct return to `ready` |
| `dirty` | `dirty` |
| `crashed` | `dirty` |
| `failed` | `dirty` |
| `dead` | `dead` |

Use `--note` for a completion note and `--artifact` to record a related file path. Forced releases are written to history.

### `pool reap`

Expire leases past their TTL and reclaim leases whose local holder is proven dead. Reclaimed resources become `dirty`. This command is suitable for periodic execution from cron or another scheduler.

### `pool check`

Run a class's check hook for one resource, one class, or all eligible resources. A successful check makes the resource `ready`.

### `pool recycle`

Run the recycle hook for a dirty resource, then run its check hook. A resource is returned to `ready` only after a successful check.

### `pool mark`

Force a resource to `ready`, `dirty`, `dead`, or `disabled`. The required `--force` flag makes the administrative override explicit and records it in history.

### `pool history`

Show the append-only event history. The positional resource ID and `--resource RESOURCE_ID` are equivalent. `--resource` and `--lease LEASE_ID` may be combined to require both values:

```sh
pool history --resource test-vm-01
pool history --resource test-vm-01 --lease "$LEASE_ID" --json
pool history --json > "pool-history-$(date -u +%Y%m%dT%H%M%SZ).json"
```

## HOOKS

Hooks are executed directly, not through a shell:

```text
CHECK_HOOK --phase check
RECYCLE_HOOK --phase recycle
```

At minimum, hooks receive:

```text
POOL_DB
POOL_EVENT_ID
RESOURCE_ID
RESOURCE_CLASS
RESOURCE_STATE
```

Shell-safe metadata keys are also exported in uppercase. Hook stdout, stderr, and exit status are stored in the event history.

Each class may set `hook_timeout` to a positive duration or integer number of seconds. The default is `2m`. A timeout terminates the complete hook process group, records the captured output, leaves the resource in the conservative failure state, and returns hook failure status.

Hook exit status has these meanings:

| Status | Meaning |
|---:|---|
| 0 | Success |
| 10 | Not ready yet; may succeed after retry |
| 20 | Dead or unrecoverable |
| other nonzero | Hook failure |

A minimal check hook looks like this:

```sh
#!/bin/sh
set -eu

nc -z "$HOST" "$SSH_PORT" || exit 10
exit 0
```

Make hook files executable before running `pool check` or `pool recycle`:

```sh
chmod +x pool-hooks/check.sh pool-hooks/recycle.sh
```

## HOLDER IDENTITY

Each lease records a generated holder UUID plus the local user, host, process identity, process start time, terminal, working directory, and command line when available. This supports ownership checks and conservative dead-holder detection without trusting a PID alone.

The generated UUID is returned as `HOLDER_UUID`. A separate process may present it explicitly as a bearer token:

```sh
POOL_HOLDER_UUID="$HOLDER_UUID" pool renew "$LEASE_ID"
```

## HISTORY

The SQLite database separates current resource state, lease records, and audit events:

```text
resources  current resource state
leases     active and completed lease records
events     timestamped append-only history
```

Events include acquisitions, renewals, releases, expiration, reclamation, checks, recycling, configuration-driven resource changes, forced actions, notes, artifacts, holder data, and hook output. `pool history --json` exports them in database order with UTC timestamps.

## EXIT STATUS

| Status | Meaning |
|---:|---|
| 0 | Success |
| 1 | General, configuration, or database failure |
| 2 | Invalid command arguments |
| 3 | No resource available |
| 4 | Lease or resource not found |
| 5 | Lease not owned by the caller |
| 6 | Check or recycle hook failure |
| 7 | State or concurrent-modification conflict |

## FILES

`.pool/pool.toml`
: Default resource classes, hook configuration, and inventory.

`.pool/pool.sqlite`
: Default SQLite state and history database.
