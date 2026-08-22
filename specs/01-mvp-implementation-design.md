# pool MVP Implementation Design

## Scope

Build the complete minimal viable version from `00-pool-system.md` plus the specified operator and database-management commands. The shipped command set is `init`, `db`, `config`, `status`, `lease`, `renew`, `release`, `reap`, `check`, `recycle`, `mark`, and `history`. `pool run`, daemonization, remote coordination, and nonlocal liveness probes remain out of scope.

The project uses a `src/` Python package, a PEP 621 `pyproject.toml`, a locked `uv` development environment, and a `pool` console script so a future GitHub repository can be installed with `uv tool install git+<repository-url>`.

## Considered approaches

1. **Click plus focused service modules (selected).** Click provides stable Unix argument handling and exit behavior. Standard-library `sqlite3` and `tomllib` own persistence and inventory parsing, while psutil supplies cross-platform process creation times. This keeps runtime dependencies to Click and psutil without writing fragile platform probes or CLI plumbing.
2. **Standard library only.** `argparse` and OS-specific `/proc` or `ps` probes minimize dependencies but create substantially more platform-specific identity and command-line code.
3. **Typer, Pydantic, SQLAlchemy, and Rich.** These libraries accelerate schema and presentation work but add framework weight, startup cost, and abstractions that are unnecessary for a local transactional CLI.

## Package boundaries

- `pool_cli.cli`: Click commands, shared `--db` resolution, rendering, and exception-to-exit-code mapping.
- `pool_cli.config`: TOML parsing, strict inventory validation, starter creation, duration parsing, and hook path resolution relative to the configuration file.
- `pool_cli.configuration`: effective configuration inspection, desired/effective diff planning, and transactional apply orchestration.
- `pool_cli.database`: schema creation, connections, `BEGIN IMMEDIATE` transactions, state mutations, query projection, and audit event insertion.
- `pool_cli.identity`: holder capture, caller matching, and conservative local-process liveness checks using parent PID plus process creation time.
- `pool_cli.hooks`: direct executable invocation, environment construction, output capture, and hook exit classification.
- `pool_cli.service`: lease, release, reap, check, recycle, mark, and history workflows across persistence and hook boundaries.
- `pool_cli.output`: shell-safe assignment formatting, JSON serialization, durations, and human tables.
- `pool_cli.errors`: stable domain exceptions and the specified exit codes.

The database module is the only layer that emits SQL. The hook module never changes state. The service layer makes every workflow transition explicit and auditable.

## Configuration decisions

Configuration is TOML. Class names and resource IDs must be nonempty strings. A class accepts `default_ttl`, `stale_policy`, `direct_ready_on_clean_release`, `hook_timeout`, and `hooks`. Hook timeout values are positive duration strings or integer seconds and default to two minutes. Resource metadata values must be scalar strings, integers, floats, or booleans so they can be stored and exported predictably; TOML arrays, tables, and date/time values are rejected. Each resource must reference a declared class, resource IDs must be unique, and an inventory needs at least one class and resource before database initialization.

`check` and `recycle` hooks are configured per class but are required only when their commands execute. Hook paths containing a slash are resolved relative to the TOML file and stored as absolute paths. Bare executable names remain bare so normal `PATH` lookup works. Reserved hook names are accepted and stored, but MVP executes only `check` and `recycle`. Hooks execute in isolated process groups; timeout handling terminates the complete group before recording failure.

## Persistence and concurrency

SQLite uses foreign keys, WAL mode, a busy timeout, and explicit transactions. Lease acquisition begins with `BEGIN IMMEDIATE`, selects the first ready resource ordered by ID, changes it to `leased`, inserts the active lease, records the acquisition event, and commits. All state-changing commands use the same write-lock discipline. No transaction remains open while an external hook runs.

A hook workflow first commits an intermediate `checking` or `recycling` state and start event. It then runs the executable. A second transaction records output and applies the final state. This prevents leasing the resource during external work without holding a database write lock for an unbounded duration. A concurrent state change prevents the final state update but does not suppress the matching finished event.

The schema stores classes, class hooks, resources, metadata, leases, append-only events, the effective migration policy, and configuration-disabled resource IDs. Timestamps are UTC RFC 3339 strings. Metadata and structured event details are JSON objects. Every important state transition has an event ID and timestamp. Schema version 2 adds class hook timeouts and establishes explicit migration-policy handling; configuration-disable provenance uses versioned metadata rather than a structural schema change. Older databases migrate transactionally only after `pool db upgrade` or when their stored `database.auto_migrate` policy is true.

## Holder identity and ownership

The lease holder is the process that invoked `pool`, represented by the CLI process parent PID rather than the short-lived CLI PID. Identity stores user, host, PID, parent PID, process creation time, terminal, working directory, command line, and a generated holder UUID.

A later command owns the lease when `POOL_HOLDER_UUID` exactly matches or when user, host, holder PID, and process start time match. Parent-process capture means repeated `pool` invocations from the same shell or controlling script match naturally. `--force` bypasses ownership and always records a forced action.

Reaping treats a holder as dead only on the local host when psutil proves that its PID is absent or its creation time changed. Permission errors, remote hosts, and unavailable start tokens are unknown, not dead. TTL expiration remains authoritative. Expired leases become `expired`; proven-dead holders become `reclaimed`; both resources become `dirty`.

## Command behavior

- `init` creates a new database and imports the inventory. It rejects a database already containing pool data rather than silently merging configurations.
- `lease` supports immediate and bounded waiting modes. A lease expires at current time plus the selected TTL. Default output is safely quoted shell assignments and includes holder UUID, database path, required lease fields, and shell-safe metadata. JSON includes complete metadata and decodes purpose text containing an object or array while preserving the original text in SQLite.
- `renew` verifies the active lease, ownership, and resource link, then sets expiration to current time plus the requested or stored TTL.
- `release` records result, note, and artifact. `dead` moves the resource to `dead`; every other result moves it to `dirty`, except `clean` on a class explicitly allowing direct ready release.
- `reap` expires leases before checking holder liveness and reports every transition.
- `check` targets one resource, one class, or all resources and reports progress in human mode. Exit 0 makes a resource ready; 10 leaves it dirty; 20 makes it dead; other nonzero results leave it dirty and return exit code 6.
- `recycle` targets one resource or dirty resources in a class and reports progress in human mode. Exit 0 immediately runs `check`; exit 10 leaves dirty; exit 20 makes dead; other nonzero results leave dirty and return exit code 6.
- `mark` requires `--force`, applies only the four administrative states from the specification, and records both state and forced-action events.
- `status` joins current resources to active leases and derives remaining TTL. `history` supports simultaneous resource and lease filters.
- `db version` reports schema compatibility without writing; `db upgrade` applies pending schema changes transactionally.
- `config show` renders effective SQLite configuration. `config diff` and `config apply --dry-run` plan without writes; `config apply` synchronizes TOML atomically while preserving history, and `config set auto-migrate` changes database-local migration policy.

## Output and errors

Machine-readable JSON goes to stdout and diagnostics go to stderr. Human status/history output is deterministic, line-oriented, and contains a header even for an empty result. Shell lease values use POSIX `shlex.quote`; only metadata keys matching `[A-Za-z_][A-Za-z0-9_]*` are promoted after uppercasing. Reserved lease variables win over colliding metadata keys.

Domain failures map to the specified exit codes: 3 no resource, 4 missing lease/resource, 5 ownership mismatch, 6 hook failure, and 7 state conflict. Click retains exit code 2 for invalid arguments. Unexpected failures return 1 without a traceback unless the development environment requests one.

## Verification strategy

Tests exercise observable service and CLI contracts against temporary SQLite databases and disposable hook scripts. Coverage includes configuration rejection, atomic concurrent acquisition, shell quoting, unsafe metadata retention in JSON, ownership enforcement, renew/release transitions, TTL and dead-holder reaping, hook exit-state mappings, audit filtering, database precedence, and exit codes. Final verification installs the repository as a `uv tool`, runs an end-to-end workflow with safe temporary files, and invokes concurrent leases to prove that a resource cannot be assigned twice.
