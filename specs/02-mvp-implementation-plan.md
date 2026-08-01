# pool MVP Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an installable Unix CLI that atomically leases configured resources, tracks holder liveness and TTLs, runs resource hooks, and preserves an auditable SQLite history.

**Architecture:** A Click command layer delegates workflows to a typed service layer. The service coordinates a single SQLite persistence module, conservative psutil holder identity, and direct subprocess hook execution; no database transaction remains open during a hook.

**Tech Stack:** Python 3.11+, uv, Click 8, psutil 6+, stdlib `tomllib` and `sqlite3`, pytest 8, Ruff, hatchling

## Global Constraints

- The executable name is `pool`; the import package is `pool_cli`.
- The complete command set is `init`, `status`, `lease`, `renew`, `release`, `reap`, `check`, `recycle`, `mark`, and `history`.
- The database path precedence is command `--db`, then `POOL_DB`, then `.pool/pool.sqlite`.
- Every state mutation uses an explicit SQLite write transaction; acquisition starts with `BEGIN IMMEDIATE`.
- External hooks execute directly, never through a shell, and never while a database transaction is open.
- Expired and reclaimed resources become `dirty`; only a successful check or forced mark may restore `ready`.
- Default lease output is POSIX-shell-safe; JSON retains all metadata.
- Domain failures preserve specification exit codes 3 through 7; Click argument errors use 2.
- Runtime tests use temporary directories and disposable files only.

---

### Task 1: Package, configuration, and domain types

**Files:**
- Create: `pyproject.toml`
- Create: `.gitignore`
- Create: `src/pool_cli/__init__.py`
- Create: `src/pool_cli/errors.py`
- Create: `src/pool_cli/models.py`
- Create: `src/pool_cli/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `parse_duration(value: str) -> int`, `load_config(path: Path) -> PoolConfig`, `write_starter_config(path: Path) -> Path`, immutable `ClassConfig`, `ResourceConfig`, `PoolConfig`, `Holder`, `HookResult`, and domain exception classes carrying exit codes.
- Configuration uses TOML. Hook values containing `/` become absolute paths relative to the configuration file; bare names remain unchanged.

- [ ] **Step 1: Create the uv package metadata and write failing configuration tests**

Use a PEP 621 project named `pool-resource-cli`, Python `>=3.11`, dependencies `click>=8.1,<9` and `psutil>=6,<8`, hatchling build configuration for `src/pool_cli`, console script `pool = "pool_cli.cli:main"`, and a `dev` group containing pytest and Ruff. Tests must assert duration units `s`, `m`, `h`, and `d`; reject booleans, malformed durations, duplicate resources, unknown classes, non-scalar metadata, invalid hook names, and empty inventories; and prove relative and bare hook resolution.

```python
def test_load_config_resolves_relative_hook(tmp_path: Path) -> None:
    config = tmp_path / "pool.toml"
    config.write_text("""
[classes.vm]
default_ttl = "15m"

[classes.vm.hooks]
check = "hooks/check.sh"
recycle = "pool-recycle"

[[resources]]
id = "vm-01"
class = "vm"

[resources.metadata]
host = "127.0.0.1"
"unsafe-key" = "kept"
""")
    loaded = load_config(config)
    assert loaded.classes["vm"].default_ttl_seconds == 900
    assert loaded.classes["vm"].hooks["check"] == str(tmp_path / "hooks/check.sh")
    assert loaded.classes["vm"].hooks["recycle"] == "pool-recycle"
```

- [ ] **Step 2: Run the focused tests and observe import failures**

Run: `uv run pytest tests/test_config.py -q`
Expected: failure because `pool_cli.config` does not exist.

- [ ] **Step 3: Implement strict parsing and typed models**

Use frozen dataclasses and string enums for resource/lease states. `parse_duration` accepts only positive integer-plus-unit strings. TOML top-level data must be a table with `classes` and `resources`; unknown class keys, resource keys, and hook phases raise `ConfigurationError`. Accept reserved hook phases `check`, `recycle`, `pre_lease`, `post_release`, `on_expire`, and `on_dead_holder`.

- [ ] **Step 4: Run configuration tests and lint**

Run: `uv run pytest tests/test_config.py -q && uv run ruff check src tests`
Expected: all focused tests pass and Ruff reports no errors.

### Task 2: SQLite schema, initialization, status, and history

**Files:**
- Create: `src/pool_cli/database.py`
- Test: `tests/test_database.py`

**Interfaces:**
- Consumes: `PoolConfig`, UTC timestamp strings, JSON-compatible metadata.
- Produces: `Database(path)`, `Database.initialize(config)`, `Database.status(class_name=None)`, `Database.history(resource_id=None, lease_id=None)`, `Database.write()` context manager using `BEGIN IMMEDIATE`, `Database.add_event(...)`, and row-to-dictionary projections used by the service and CLI.

- [ ] **Step 1: Write failing persistence tests**

Tests create a temporary database, initialize two resources, and assert schema import, deterministic ID ordering, complete decoded metadata, class filtering, `resource_added` events, foreign keys, WAL journal mode, and rejection of initialization when resources already exist.

```python
def test_initialize_records_resources_and_events(tmp_path: Path, pool_config: PoolConfig) -> None:
    db = Database(tmp_path / "pool.sqlite")
    db.initialize(pool_config)
    rows = db.status()
    assert [row["resource_id"] for row in rows] == ["vm-01", "vm-02"]
    assert rows[0]["state"] == "ready"
    assert [event["event_type"] for event in db.history()] == [
        "resource_added", "resource_added"
    ]
```

- [ ] **Step 2: Verify the database tests fail for the missing module**

Run: `uv run pytest tests/test_database.py -q`
Expected: failure because `pool_cli.database` does not exist.

- [ ] **Step 3: Implement the schema and transaction boundary**

Create `classes`, `class_hooks`, `resources`, `resource_metadata`, `leases`, and `events` tables with state checks, foreign keys, uniqueness constraints, useful indexes, JSON fields, and UTC RFC 3339 timestamps. Connections set `PRAGMA foreign_keys=ON`, `PRAGMA journal_mode=WAL`, and a 5000 ms busy timeout. `initialize` creates the parent directory, schema, inventory, and events in one write transaction.

- [ ] **Step 4: Run persistence and configuration tests**

Run: `uv run pytest tests/test_config.py tests/test_database.py -q`
Expected: all tests pass.

### Task 3: Holder identity, lease lifecycle, and output contracts

**Files:**
- Create: `src/pool_cli/identity.py`
- Create: `src/pool_cli/output.py`
- Create: `src/pool_cli/service.py`
- Test: `tests/test_leases.py`
- Test: `tests/test_output.py`

**Interfaces:**
- Produces: `capture_holder() -> Holder`, `caller_owns(holder, caller, holder_uuid_env) -> bool`, `holder_liveness(holder) -> Literal["alive", "dead", "unknown"]`, `PoolService.lease`, `renew`, `release`, `reap`, and output renderers.
- `PoolService.lease(class_name, ttl_seconds, purpose, wait, timeout_seconds)` returns a complete lease dictionary.
- `PoolService.renew(lease_id, ttl_seconds, force)` and `release(lease_id, result, artifact, note, force)` return updated lease/resource dictionaries.

- [ ] **Step 1: Write failing lifecycle and formatting tests**

Cover atomic acquisition, no-resource exit code 3, required lease fields, TTL override, owner renew, mismatched owner exit code 5, forced audit events, release result transitions, direct-ready class policy, safe shell quoting, reserved-key precedence, unsafe metadata omission from shell, and complete JSON metadata.

Use a real concurrency barrier and separate `Database`/`PoolService` instances to race two acquisitions for one ready resource; assert exactly one success and one `NoResourceAvailable`.

```python
def test_shell_output_is_eval_safe() -> None:
    rendered = render_lease_shell({
        "lease_id": "lease-1",
        "resource_id": "vm-01",
        "resource_class": "vm",
        "expires_at": "2026-08-01T00:00:00Z",
        "holder_uuid": "holder-1",
        "pool_db": "/tmp/pool db.sqlite",
        "metadata": {"label": "a'b", "bad-key": "json only"},
    })
    assert "POOL_DB='/tmp/pool db.sqlite'" in rendered
    assert "LABEL='a'\"'\"'b'" in rendered
    assert "BAD-KEY" not in rendered
```

- [ ] **Step 2: Verify focused failures**

Run: `uv run pytest tests/test_leases.py tests/test_output.py -q`
Expected: import failures for the new modules.

- [ ] **Step 3: Implement identity, lease workflows, and output**

Capture the parent process with psutil, including create time and command line; degrade unavailable optional fields to null. Generate IDs with a UTC date prefix plus cryptographic random hex. Acquisition and every mutation use `Database.write()`. Wait mode retries state-conflict/no-resource outcomes with a short bounded sleep until a monotonic deadline. Renewal uses current UTC time plus TTL. Shell assignments use `shlex.quote` and uppercase only keys matching the required identifier pattern.

- [ ] **Step 4: Run lifecycle tests**

Run: `uv run pytest tests/test_leases.py tests/test_output.py -q`
Expected: all tests pass, including the concurrency test.

### Task 4: Reaping and administrative state control

**Files:**
- Modify: `src/pool_cli/service.py`
- Test: `tests/test_reap_and_mark.py`

**Interfaces:**
- Produces: `PoolService.reap() -> list[dict[str, object]]` and `PoolService.mark(resource_id, state, note, force) -> dict[str, object]`.
- Reaping accepts an injectable holder-liveness callable in `PoolService` so deterministic tests can return `alive`, `dead`, or `unknown` without probing real processes.

- [ ] **Step 1: Write failing reap and mark tests**

Assert expiration wins over holder liveness, dead local holders become `reclaimed`, unknown holders remain active until TTL, every reclaimed resource becomes dirty, forced marks record both `resource_marked` and `forced_action`, non-forced marks fail, and leased resources cannot be marked ready.

- [ ] **Step 2: Verify the new tests fail on missing methods**

Run: `uv run pytest tests/test_reap_and_mark.py -q`
Expected: failures showing unimplemented reaping/mark behavior.

- [ ] **Step 3: Implement transactional scans and transitions**

Read candidate active leases, evaluate liveness outside a write transaction, then use one write transaction to revalidate state before changing it. An intervening renewal keeps a lease active. `mark` requires force at the service boundary and rejects a resource with an active lease.

- [ ] **Step 4: Run lifecycle tests together**

Run: `uv run pytest tests/test_leases.py tests/test_reap_and_mark.py -q`
Expected: all tests pass.

### Task 5: Hook execution, health checks, and recycling

**Files:**
- Create: `src/pool_cli/hooks.py`
- Modify: `src/pool_cli/service.py`
- Test: `tests/test_hooks.py`

**Interfaces:**
- Produces: `build_hook_environment(...) -> dict[str, str]`, `run_hook(executable, phase, environment) -> HookResult`, `PoolService.check(...)`, and `PoolService.recycle(...)`.
- Hook results contain exit code, stdout, and stderr; event details persist all three.

- [ ] **Step 1: Write failing executable-hook tests**

Create disposable executable scripts under the test temporary directory. Assert direct argv is `[hook, "--phase", phase]`, shell-safe metadata environment export, `POOL_EVENT_ID`, resource fields, state changes for exits 0/10/20/other, output capture, missing-hook failure, class/all selection, dirty-only recycle selection, and `recycle -> check -> ready` ordering.

- [ ] **Step 2: Verify hook tests fail before implementation**

Run: `uv run pytest tests/test_hooks.py -q`
Expected: import or missing-method failures.

- [ ] **Step 3: Implement two-transaction hook workflows**

Commit intermediate state and start event, run the hook without an open connection, then revalidate and commit the result event/final state. Successful recycle invokes check. A check 10 or generic failure ends dirty rather than checking; recycle 10 or generic failure also ends dirty. Exit 20 ends dead. Raise `HookFailed` with exit code 6 after final state and audit data are durable.

- [ ] **Step 4: Run hook and lifecycle tests**

Run: `uv run pytest tests/test_hooks.py tests/test_leases.py tests/test_reap_and_mark.py -q`
Expected: all tests pass.

### Task 6: Complete Unix CLI and end-to-end behavior

**Files:**
- Create: `src/pool_cli/cli.py`
- Create: `src/pool_cli/__main__.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: console entry point `pool_cli.cli:main` and `python -m pool_cli` behavior.
- Each reporting command supports `--json`; lease defaults to shell assignments; other defaults are deterministic human text.

- [ ] **Step 1: Write failing Click integration tests**

Using `CliRunner`, exercise all ten commands, database option/environment/default precedence, human and JSON status/history, lease wait timeout, all specified exit codes, stderr diagnostics, selector exclusivity for check/recycle/history, and a complete init/lease/renew/release/status/history workflow.

```python
def test_db_option_overrides_environment(runner: CliRunner, tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.sqlite"
    env_db = tmp_path / "environment.sqlite"
    result = runner.invoke(main, ["init", "--config", str(CONFIG), "--db", str(explicit)], env={"POOL_DB": str(env_db)})
    assert result.exit_code == 0
    assert explicit.exists()
    assert not env_db.exists()
```

- [ ] **Step 2: Run CLI tests and observe the missing entry point**

Run: `uv run pytest tests/test_cli.py -q`
Expected: failure because `pool_cli.cli` does not exist.

- [ ] **Step 3: Implement command wiring and renderers**

Use one reusable Click `--db` decorator per command with `envvar="POOL_DB"` and default `.pool/pool.sqlite`. Convert `PoolError` subclasses to `click.ClickException`-style stderr messages while preserving their codes. Validate mutually exclusive selectors before opening the database. Human status columns are `RESOURCE CLASS STATE LEASE EXPIRES HEALTH`; history prints timestamp, event type, resource, lease, result, and note.

- [ ] **Step 4: Run the complete suite and static checks**

Run: `uv run pytest -q && uv run ruff check src tests && uv run ruff format --check src tests`
Expected: all tests pass and Ruff checks are clean.

- [ ] **Step 5: Build and install as a uv tool in an isolated tool directory**

Run: `uv build` and install the local repository with a temporary `UV_TOOL_DIR`/`UV_TOOL_BIN_DIR`, then invoke `pool --help` from that bin directory.
Expected: wheel and source distribution build successfully; help lists all ten commands.

- [ ] **Step 6: Smoke test a real temporary workflow and concurrent leasing**

Create a temporary TOML inventory and executable check/recycle hooks under `/tmp`, initialize a temporary DB, lease and safely evaluate shell output, renew, release dirty, recycle to ready, inspect JSON status/history, and race two lease subprocesses against a one-resource database. Expected: the lifecycle completes, hook events are visible, and the race produces one exit 0 plus one exit 3 without duplicate lease assignment.
