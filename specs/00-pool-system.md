# pool: Unix Resource Lease CLI Specification

## Purpose

`pool` is a Unix command-line utility for leasing named local or lab resources from a pool. It is modeled after DHCP: a client asks for a resource, receives a lease with resource metadata, periodically proves it is still alive, and releases the lease when finished. If the client disappears or stops renewing, `pool` expires the lease and makes the resource eligible for recovery.

The first target use case is a pool of fresh test VMs, but the design must be generic enough for other finite resources such as hardware devices, serial ports, lab hosts, database schemas, or network tunnels.

## Design goals

- Provide a small Unix CLI, not a heavyweight scheduler.
- Lease a **specific resource identity**, not just an anonymous concurrency slot.
- Track who holds a lease and whether that holder still appears alive.
- Make status inspectable by humans and scripts.
- Keep state on disk in project/user-controlled files.
- Avoid requiring a long-running daemon for the first version.
- Support later daemonization without changing the command model.
- Treat health checks and recovery actions as resource-specific plugins/commands.
- Preserve an audit trail of leases, releases, expirations, and health transitions.
- Keep `pool` resource-agnostic: it manages leases, states, holder identity, TTLs, and audit history; project-specific executables perform checks, recycling, setup, teardown, and any real work.

## Non-goals

- No cluster scheduler in v1.
- No Kubernetes/Nomad replacement.
- No global distributed locking in v1.
- No remote multi-user authentication in v1.
- No automatic VM construction unless configured as a resource-specific recovery command.
- No assumption that resources are VMs.
- No assumption that all resources in a pool are identical beyond matching requested constraints.
- No built-in knowledge of how to start, stop, test, reset, or inspect any resource class.

## Core concepts

### Resource

A resource is one leaseable thing.

Examples:

- `bug08-vm-01`
- `netbsd6-i386-debug-03`
- `serial-rig-02`
- `db-schema-17`

Each resource has:

- stable ID,
- class/type,
- state,
- metadata,
- health status,
- optional check/recover/recycle commands.

### Pool class

A class groups resources that can satisfy similar requests.

Examples:

- `qemu-netbsd603-i386`
- `hw-netbsd101-compat6-i386`
- `serial-console`

Clients request a class, and `pool` chooses one ready matching resource.

### Lease

A lease is a time-bounded assignment of one resource to one holder.

A lease has:

- lease ID,
- resource ID,
- holder identity,
- acquisition time,
- expiration time,
- optional purpose string,
- optional command string,
- state/result metadata.

### Holder identity

A holder identity describes who requested the lease and how `pool` may check whether it is still alive.

A holder should include:

- username,
- hostname,
- process ID,
- parent process ID when available,
- process start time or equivalent anti-PID-reuse token when available,
- terminal/session ID when available,
- working directory,
- command line when available,
- generated holder UUID.

The generated holder UUID makes every lease request unique. OS process metadata makes stale lease detection possible.

## State model

### Resource states

Resources use these states:

| State | Meaning |
|---|---|
| `ready` | Resource passed checks and may be leased. |
| `leased` | Resource is assigned to an active lease. |
| `dirty` | Resource was used and needs check/recycle before reuse. |
| `checking` | Resource is currently being health-checked. |
| `recycling` | Resource is currently being reset/recovered. |
| `dead` | Resource failed recovery or is administratively unavailable. |
| `disabled` | Resource intentionally removed from scheduling. |

Only `ready` resources may be leased.

### Lease states

Leases use these states:

| State | Meaning |
|---|---|
| `active` | Lease is currently valid. |
| `released` | Holder explicitly returned the lease. |
| `expired` | Lease passed TTL without renewal. |
| `reclaimed` | Holder was detected dead and resource was reclaimed. |
| `lost` | Lease state is inconsistent and requires operator review. |

## DHCP-like behavior

### Request

A client requests a resource from a class:

```sh
pool lease qemu-netbsd603-i386
```

`pool` atomically selects one `ready` resource, marks it `leased`, creates an active lease, and prints shell-friendly metadata.

Example output:

```sh
LEASE_ID=lease-20260730-9f13b8
RESOURCE_ID=bug08-vm-02
RESOURCE_CLASS=qemu-netbsd603-i386
HOST=127.0.0.1
IPP_PORT=16632
SSH_PORT=2223
EXPIRES_AT=2026-07-30T19:05:00Z
POOL_DB=/path/to/pool.sqlite
```

The output must be safe for:

```sh
eval "$(pool lease qemu-netbsd603-i386)"
```

A JSON output mode is also required:

```sh
pool lease qemu-netbsd603-i386 --json
```

### Renew

A holder renews before expiration:

```sh
pool renew "$LEASE_ID"
```

Renewal succeeds only when:

- lease exists,
- lease is active,
- caller identity matches the holder or `--force` is used,
- resource is still leased to that lease.

Renewal extends `expires_at` by the lease TTL.

### Release

A holder releases when finished:

```sh
pool release "$LEASE_ID" --result clean
pool release "$LEASE_ID" --result dirty
pool release "$LEASE_ID" --result crashed --artifact /tmp/httpd.123.core
```

Release marks the lease `released` and transitions the resource based on result policy.

Default result policy:

| Release result | Resource transition |
|---|---|
| `clean` | `dirty` unless the resource class explicitly allows direct `ready`. |
| `dirty` | `dirty`. |
| `crashed` | `dirty`. |
| `failed` | `dirty`. |
| `dead` | `dead`. |

The conservative default is that real use makes a resource dirty until checked.

### Expire / reap

`pool reap` expires old leases and detects dead holders:

```sh
pool reap
```

A lease may be reclaimed when:

- current time is later than `expires_at`, or
- holder process is proven gone, or
- holder host/session is no longer reachable when such checks are configured.

Reaped resources transition to `dirty` by default, not `ready`.

## Holder liveness

`pool` must store enough identity to answer: “does the original requester still appear to exist?”

### Local process liveness

For local clients, `pool` should record:

- PID,
- process start time if available,
- executable or command line if available,
- hostname,
- user.

A PID alone is insufficient because PIDs can be reused.

Liveness check passes when:

- host matches local host,
- PID exists,
- process start token still matches when the platform provides one.

If the platform cannot provide a process start token, `pool` should treat PID-based liveness as advisory and rely on TTL expiration.

### Heartbeat mode

A long-running client may keep a lease alive by periodically renewing:

```sh
while pool renew "$LEASE_ID"; do sleep 60; done &
```

A future `pool run` helper may manage renewal automatically around a command.

### Owner override

Operators may override stuck leases:

```sh
pool release "$LEASE_ID" --force --result dirty
pool mark RESOURCE_ID dirty --force
```

Forced operations must be recorded in the audit log.

## CLI commands

### `pool init`

Create the default inventory when it is absent, or initialize a pool database from an existing config file.

```sh
pool init
pool init --config path/to/pool.toml --db path/to/pool.sqlite
```

With no options, the config is `.pool/pool.toml` and the database is `.pool/pool.sqlite`. Creating a starter config and initializing the database are separate invocations so an empty inventory is never imported.

### `pool status`

Show resources and active leases.

```sh
pool status
pool status --json
pool status --class qemu-netbsd603-i386
```

Human output example:

RESOURCE       CLASS                    STATE      LEASE                 EXPIRES                TTL     HEALTH
bug08-vm-01    qemu-netbsd603-i386      ready      -                     -                      -       green
bug08-vm-02    qemu-netbsd603-i386      leased     lease-20260730-9f13   2026-07-30T12:30:00Z   8m12s   green
bug08-vm-03    qemu-netbsd603-i386      recycling  -                     -                      -       booting
```

### `pool lease`

Acquire one resource.

```sh
pool lease CLASS [--ttl 10m] [--purpose TEXT] [--wait] [--timeout 5m] [--json]
```

Behavior:

- without `--wait`, fail if no matching ready resource exists;
- with `--wait`, block until one is available or timeout expires;
- lease acquisition must be atomic across concurrent callers.


Purpose values are stored as text. JSON output decodes text containing an object or array into the corresponding structured value and leaves other values as strings.

### `pool renew`

Renew a lease.

```sh
pool renew LEASE_ID [--ttl 10m] [--json]
```

### `pool release`

Release a lease.

```sh
pool release LEASE_ID --result clean|dirty|crashed|failed|dead [--artifact PATH] [--note TEXT] [--force]
```

### `pool check`

Run a resource health check.

```sh
pool check RESOURCE_ID
pool check --class qemu-netbsd603-i386
pool check --all
```

A successful check may transition `dirty` to `ready` if the class policy allows it.

### `pool recycle`

Run configured recovery/recycle command.

```sh
pool recycle RESOURCE_ID
pool recycle --class qemu-netbsd603-i386 --dirty
```

Recycle should transition:

```text
dirty -> recycling -> checking -> ready
```

or:

```text
dirty -> recycling -> dead
```

on failure.

### `pool reap`

Expire stale leases and reclaim dead holders.

```sh
pool reap
```

### `pool mark`

Administrative state override.

```sh
pool mark RESOURCE_ID ready|dirty|dead|disabled --force --note TEXT
```

### `pool history`

Show lease and state transition history.

```sh
pool history
pool history RESOURCE_ID
pool history --resource RESOURCE_ID
pool history --lease LEASE_ID
pool history --resource RESOURCE_ID --lease LEASE_ID

```

### `pool run`

Optional convenience command for later versions.

```sh
pool run CLASS -- COMMAND ...
```

Behavior:

1. Lease a resource.
2. Export resource metadata to the command environment.
3. Renew lease while command runs.
4. Release based on command exit status or signal.

`pool run` is not required for the first minimal version, but the data model should support it.

## Configuration

Resource inventory should be defined in a human-editable config file. The config names resources and points `pool` at project-specific executables. `pool` must not know what those executables do beyond their exit status and declared phase.

Example:

```toml
[classes.qemu-netbsd603-i386]
default_ttl = "15m"
stale_policy = "dirty"
direct_ready_on_clean_release = false
hook_timeout = "2m"

[classes.qemu-netbsd603-i386.hooks]
check = "../pool-hooks/netbsd6/check.sh"
recycle = "../pool-hooks/netbsd6/recycle.sh"
pre_lease = "../pool-hooks/netbsd6/pre-lease.sh"
post_release = "../pool-hooks/netbsd6/post-release.sh"

[[resources]]
id = "bug08-vm-01"
class = "qemu-netbsd603-i386"

[resources.metadata]
host = "127.0.0.1"
ipp_port = 16631
ssh_port = 2222
qemu_name = "ricoh-netbsd6-01"

[[resources]]
id = "bug08-vm-02"
class = "qemu-netbsd603-i386"

[resources.metadata]
host = "127.0.0.1"
ipp_port = 16632
ssh_port = 2223
qemu_name = "ricoh-netbsd6-02"
```

Metadata keys are arbitrary strings. `pool lease` prints them as uppercase shell variables when possible:

- `host` -> `HOST`
- `ipp_port` -> `IPP_PORT`
- `ssh_port` -> `SSH_PORT`

Keys that cannot be represented safely as shell variable names must be omitted from shell output but included in JSON output.

## Persistence

The default implementation should use a local SQLite database.

Requirements:

- atomic lease acquisition,
- transactional state updates,
- durable audit log,
- no daemon required,
- safe concurrent CLI invocations.

Suggested tables:

- `resources`
- `resource_metadata`
- `leases`
- `events`
- `class_config`

The database path should be configurable by:

1. `--db PATH`,
2. `POOL_DB` environment variable,
3. default `.pool/pool.sqlite` in the current project or configured root.

Runtime DBs and logs should normally be gitignored. Config examples and scripts may be tracked.

## Atomicity and concurrency

Lease acquisition must be safe when multiple callers run at the same time.

Minimum requirement with SQLite:

- use `BEGIN IMMEDIATE`,
- select a matching `ready` resource,
- update it to `leased`,
- insert lease row,
- commit.

No two callers may receive the same active resource.

Commands that alter state must be transactional.

## Output contracts

### Shell output

Default `pool lease` output must be line-oriented `KEY=VALUE` pairs.

- Values must be shell-escaped safely.
- Keys must be uppercase `[A-Z_][A-Z0-9_]*`.
- Include `LEASE_ID`, `RESOURCE_ID`, `RESOURCE_CLASS`, and `EXPIRES_AT`.
- Include safe metadata keys as uppercase variables.

### JSON output

Every command that reports state should support `--json`.

JSON must include complete metadata and must not omit keys merely because they are not shell-safe.

### Exit codes

Suggested exit codes:

| Code | Meaning |
|---:|---|
| 0 | Success. |
| 1 | General failure. |
| 2 | Invalid arguments. |
| 3 | No resource available. |
| 4 | Lease not found. |
| 5 | Lease not owned by caller. |
| 6 | Health check failed. |
| 7 | State conflict / concurrent modification. |

## Audit log

Every important transition must create an event:

- resource added,
- resource marked ready/dirty/dead/disabled,
- lease acquired,
- lease renewed,
- lease released,
- lease expired,
- lease reclaimed because holder disappeared,
- health check started/finished,
- recycle started/finished,
- forced operator action.

Events should include:

- timestamp,
- event type,
- resource ID,
- lease ID when applicable,
- holder identity when applicable,
- result,
- note,
- artifact path when applicable.

## Executable hook model

`pool` is a workflow manager. Project-specific executables do the resource-specific work. A user should be able to adopt `pool` by writing small scripts that answer questions such as:

- Is this resource ready?
- How do I make it fresh again?
- What must happen immediately before a lease is handed out?
- What must happen immediately after a lease is returned?

`pool` must not hardcode VM, SSH, QEMU, hardware, serial-port, database, or Ricoh-specific behavior.

### Hook phases

Each class may define executable hooks:

| Hook | When it runs | Required for MVP | Purpose |
|---|---|---:|---|
| `check` | `pool check`, after recycle, optionally before lease | yes | Decide whether a resource is fresh/usable. |
| `recycle` | `pool recycle`, expired/dirty recovery workflows | yes | Reset dirty resource toward freshness. |
| `pre_lease` | after resource is selected but before lease metadata is printed | no | Perform last setup, clear old artifacts, verify ports, enable feature flags. |
| `post_release` | after a lease is released | no | Archive logs/cores, mark external systems, trigger async cleanup. |
| `on_expire` | when `pool reap` expires a lease | no | Project-specific stale-holder cleanup. |
| `on_dead_holder` | when holder liveness check proves requester is gone | no | Project-specific abandoned-resource handling. |

The MVP should implement `check` and `recycle` hooks. Other hooks may be optional but the config/schema should reserve them.

### Hook execution contract

Hooks are executable files. They may be shell scripts, Python scripts, compiled binaries, or any program the OS can execute.

Each class may configure a positive `hook_timeout` duration or integer number of seconds. The default is two minutes. Hooks run in a separate process group; on timeout, `pool` terminates the complete group before recording the failed result.

`pool` invokes hooks directly, not through shell string interpolation. Arguments should be fixed and boring:

```sh
HOOK --phase check
HOOK --phase recycle
```

Resource details are supplied through environment variables. At minimum:

```sh
POOL_DB=/path/to/.pool/pool.sqlite
POOL_EVENT_ID=event-20260730-abc123
RESOURCE_ID=bug08-vm-02
RESOURCE_CLASS=qemu-netbsd603-i386
RESOURCE_STATE=dirty
```

Resource metadata is exported as shell-safe uppercase variables:

```sh
HOST=127.0.0.1
IPP_PORT=16632
SSH_PORT=2223
QEMU_NAME=ricoh-netbsd6-02
```

Lease-specific hooks also receive:

```sh
LEASE_ID=lease-20260730-9f13b8
LEASE_PURPOSE=bug08-overlap
LEASE_RESULT=crashed
LEASE_ARTIFACT=/tmp/httpd.123.core
HOLDER_USER=aarhodes
HOLDER_HOST=workstation
HOLDER_PID=12345
HOLDER_UUID=holder-20260730-7712
```

Metadata keys that cannot be represented safely as environment variables remain available in JSON on stdin if `pool` supports that mode. MVP may require metadata keys to be shell-safe.

### Hook exit semantics

Hook exit status controls state transitions:

| Exit code | Meaning |
|---:|---|
| 0 | Success. |
| 1 | Generic failure. |
| 2 | Misconfiguration or invalid metadata. |
| 10 | Resource is not ready yet, but may become ready after retry. |
| 20 | Resource is dead/unrecoverable until operator action. |

For `check`:

- exit 0: resource may become `ready`;
- exit 10: resource stays `dirty` or `checking`;
- exit 20: resource becomes `dead`.

For `recycle`:

- exit 0: run `check` next;
- exit 10: resource remains `recycling` or `dirty`;
- exit 20: resource becomes `dead`.

Stdout/stderr are captured or referenced in the audit log. Hooks should print concise diagnostic text for humans.

### Fill-in-the-blanks hook template

A new project should be able to start with scripts like this:

```sh
#!/bin/sh
set -eu

# pool-hooks/example/check.sh
# Required environment: RESOURCE_ID plus project-specific metadata.

echo "checking $RESOURCE_ID"

# Fill in: prove the resource is fresh enough to lease.
# Examples:
# - connect to a port
# - run a health endpoint
# - verify a device exists
# - confirm old artifacts were cleared
# - read a feature flag

exit 0
```

```sh
#!/bin/sh
set -eu

# pool-hooks/example/recycle.sh

echo "recycling $RESOURCE_ID"

# Fill in: reset or rebuild the resource.
# Examples:
# - reboot a VM
# - restore a snapshot
# - restart a service
# - clear temporary files
# - power-cycle lab hardware

exit 0
```

### VM example hooks

Example `check` hook for a Ricoh-style VM pool:

```sh
#!/bin/sh
set -eu

: "${RESOURCE_ID:?}"
: "${HOST:?}"
: "${IPP_PORT:?}"
: "${SSH_PORT:?}"

echo "[$RESOURCE_ID] checking IPP port $HOST:$IPP_PORT and SSH port $SSH_PORT"

# Fill in project-specific checks. For example:
# - verify TCP port is open
# - verify service check script succeeds
# - verify readiness log contains expected sentinel
# - verify feature flags are enabled

nc -z "$HOST" "$IPP_PORT" || exit 10

exit 0
```

Example `recycle` hook:

```sh
#!/bin/sh
set -eu

: "${RESOURCE_ID:?}"
: "${QEMU_NAME:?}"

echo "[$RESOURCE_ID] recycling $QEMU_NAME"

# Fill in project-specific reset steps. For example:
# ./scripts/vm-reset.sh "$QEMU_NAME"
# ./scripts/vm-wait-ready.sh "$QEMU_NAME"

exit 0
```

These examples are intentionally incomplete. The user fills in the project-specific actions; `pool` supplies the lease workflow, state transitions, identity, TTL, and audit trail.

## Safety rules

- Never lease a resource not in `ready` state.
- Never mark a crashed or expired resource directly `ready` unless a configured health check passes or an operator forces it.
- Never release another holder's lease unless `--force` is used.
- Never rely on PID alone as strong liveness proof when PID start time is unavailable.
- Prefer TTL expiration plus explicit renewals over aggressive process guessing.
- Forced actions require audit events.

## Minimal viable version

The smallest useful implementation includes:

- `pool init`
- `pool status`
- `pool lease`
- `pool renew`
- `pool release`
- `pool reap`
- `pool check`
- `pool recycle`
- SQLite persistence
- holder identity capture
- TTL expiration
- shell and JSON output for `lease` and `status`
- class-level executable hook configuration
- `check` and `recycle` hook execution

The MVP does not need a daemon or `pool run`, but it must prove the core extension model: `pool` owns workflow/state, while project scripts own resource-specific actions.

## Example workflow

```sh
pool init
$EDITOR .pool/pool.toml
pool init

# Acquire a fresh resource.
eval "$(pool lease qemu-netbsd603-i386 --purpose bug08-overlap --ttl 15m)"

# Use it.
python3 controlled_free_probe.py --host "$HOST" --port "$IPP_PORT"

# Return it conservatively.
pool release "$LEASE_ID" --result crashed --artifact /tmp/httpd.123.core

# Recycle dirty resources later.
pool recycle --class qemu-netbsd603-i386 --dirty

# See current pool state.
pool status
```

## Open design questions

These can be resolved during implementation:

1. Config format is TOML, parsed with the Python standard library.
2. Holder start-time support varies by OS. macOS, Linux, and BSD need separate implementations.
3. Whether `pool run` belongs in v1 or v2.
4. Whether `check` should run automatically before every lease or only when a resource enters `ready` through explicit `pool check` / `pool recycle`.
5. Whether expired leases should be marked `dirty` always, or whether some classes can safely return directly to `ready` after a successful hook.
6. Whether hooks should receive complete resource/lease JSON on stdin in MVP or only environment variables.
