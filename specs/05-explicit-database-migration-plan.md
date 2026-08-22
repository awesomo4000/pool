# Explicit Database Migration and Configuration Application Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make database upgrades explicit by default, expose effective database configuration, safely apply TOML changes, and allow five seconds for hook shutdown.

**Architecture:** SQLite remains the only runtime source of truth. TOML is parsed into `PoolConfig`, a configuration service computes a declarative action plan, and the database layer alone executes SQL transactionally. Schema compatibility is checked on every normal connection; only stored opt-in policy or `pool db upgrade` may migrate it.

**Tech Stack:** Python 3.11+, Click 8, standard-library `sqlite3` and `tomllib`, pytest, Ruff, uv.

## Global Constraints

- Normal runtime commands MUST NOT require or implicitly apply TOML.
- Existing databases without an auto-migration policy MUST behave as `auto_migrate = false`.
- Schema changes and configuration applies MUST be atomic.
- The database module remains the only module that emits SQL.
- Missing TOML resources are disabled, never deleted; active leases make the apply fail.
- Human and JSON output MUST expose every planned action, especially disabling.
- Hook processes receive at most five seconds after SIGTERM before SIGKILL escalation.

---

### Task 1: Five-second hook termination grace

**Files:**
- Modify: `src/pool_cli/hooks.py`
- Test: `tests/test_hooks.py`

**Interfaces:**
- Consumes: `run_hook(executable, phase, environment, timeout=...)`
- Produces: `_HOOK_TERMINATION_GRACE_SECONDS = 5.0`

- [ ] Modify the descendant hook test so its SIGTERM handler sleeps for two seconds before writing its completion marker.
- [ ] Run `uv run pytest tests/test_hooks.py::test_hook_timeout_terminates_descendant_processes -q`; expect failure because the current one-second grace escalates first.
- [ ] Change `_HOOK_TERMINATION_GRACE_SECONDS` from `1.0` to `5.0`.
- [ ] Re-run the focused test; expect the marker and exit-code assertions to pass.
- [ ] Commit with `git commit -m "Allow hooks five seconds to terminate"`.

### Task 2: Parse and persist database migration policy

**Files:**
- Modify: `src/pool_cli/models.py`
- Modify: `src/pool_cli/config.py`
- Modify: `src/pool_cli/database.py`
- Test: `tests/test_config.py`
- Test: `tests/test_database.py`

**Interfaces:**
- Produces: `DatabaseConfig(auto_migrate: bool = False)` and `PoolConfig.database`
- Produces: stable metadata key `database.auto_migrate`, serialized as `true` or `false`

- [ ] Add parser tests for omitted, true, false, non-boolean, and unknown `[database]` settings.
- [ ] Run the new configuration tests; expect failures because `[database]` is currently rejected.
- [ ] Add frozen `DatabaseConfig`, allow top-level `database`, validate only `auto_migrate`, and add the commented default to the starter TOML.
- [ ] Add initialization tests asserting new databases store schema version `2` and `database.auto_migrate` from TOML.
- [ ] Update initialization to write both stable metadata keys in its transaction.
- [ ] Run `uv run pytest tests/test_config.py tests/test_database.py -q`.
- [ ] Commit with `git commit -m "Store database migration policy"`.

### Task 3: Enforce versions and add explicit upgrades

**Files:**
- Modify: `src/pool_cli/errors.py`
- Modify: `src/pool_cli/database.py`
- Modify: `src/pool_cli/cli.py`
- Test: `tests/test_database.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `DatabaseVersionError(PoolError)` with current, required, database path, and actionable text
- Produces: `Database.schema_status() -> dict[str, int | bool | None]`
- Produces: `Database.upgrade(auto_migrate: bool | None = None) -> dict[str, int | bool]`
- Produces CLI: `pool db version` and `pool db upgrade`

- [ ] Replace the automatic-upgrade test with tests proving a v1 database fails normal connection by default, opts in through `database.auto_migrate`, upgrades manually, rejects a newer schema, and remains unchanged after failed migration.
- [ ] Run the focused database tests; expect default-v1 and newer-schema failures.
- [ ] Split raw SQLite setup from checked connections. Treat a populated legacy database without `schema_version` as version 1; allow empty databases only for initialization.
- [ ] Implement ordered v1-to-v2 migration, checked normal connections, manual `upgrade`, and newer-version rejection.
- [ ] Add CLI tests for human/JSON version output, manual upgrade, optional `--config` policy import, and mismatch text containing the exact `pool db upgrade --db ...` command.
- [ ] Add the `db` Click group with `version` and `upgrade`; these commands use raw version APIs and never accidentally auto-upgrade during inspection.
- [ ] Run `uv run pytest tests/test_database.py tests/test_cli.py -q`.
- [ ] Commit with `git commit -m "Require explicit database upgrades"`.

### Task 4: Show, diff, and apply effective configuration

**Files:**
- Create: `src/pool_cli/configuration.py`
- Modify: `src/pool_cli/database.py`
- Modify: `src/pool_cli/cli.py`
- Test: `tests/test_configuration.py`
- Test: `tests/test_cli.py`

**Interfaces:**
- Produces: `ConfigurationService(database).show() -> dict[str, object]`
- Produces: `ConfigurationService(database).plan(config: PoolConfig) -> list[dict[str, object]]`
- Produces: `ConfigurationService(database).apply(config: PoolConfig, dry_run: bool = False) -> list[dict[str, object]]`
- Produces CLI: `pool config show|diff|apply|set auto-migrate`

- [ ] Add behavior tests covering a clean plan; policy/class/hook/metadata updates; resource addition; conspicuous disabling; configuration-disabled reintroduction as dirty; manual-disable preservation; active-lease conflicts; leased class-change conflicts; non-leased class changes; dry-run no-op; transactional rollback; and idempotent second diff.
- [ ] Run `uv run pytest tests/test_configuration.py -q`; expect import or symbol failure.
- [ ] Implement read-only database snapshot methods and write methods that accept an already-open transaction. Track configuration-disabled IDs as JSON in `pool_metadata`.
- [ ] Implement a pure planner in `configuration.py`; action dictionaries contain `action`, `target_type`, `target_id`, `details`, and optional `conflict`.
- [ ] Implement atomic apply by rejecting all conflicts before opening the write transaction, then executing the unchanged plan in one transaction.
- [ ] Add CLI tests for human tables, JSON, `diff`, `apply --dry-run`, apply output, and `config set auto-migrate true|false`.
- [ ] Add the `config` Click group. Human disable output MUST contain `DISABLE`, the resource ID, `absent from TOML`, and `history preserved`.
- [ ] Run `uv run pytest tests/test_configuration.py tests/test_cli.py -q`.
- [ ] Commit with `git commit -m "Add explicit configuration application"`.

### Task 5: Documentation, verification, and merge review

**Files:**
- Modify: `README.md`
- Modify: `specs/00-pool-system.md`
- Modify: `specs/01-mvp-implementation-design.md`
- Modify: `specs/03-toml-configuration-design.md`

**Interfaces:**
- Documents: five-second shutdown grace, database policy, mismatch recovery, manual upgrades, and configuration synchronization

- [ ] Update the starter and all maintained documentation with `[database] auto_migrate = false`, command examples, disable semantics, dry-run behavior, and mismatch messages.
- [ ] Run focused tests: `uv run pytest tests/test_config.py tests/test_database.py tests/test_configuration.py tests/test_hooks.py tests/test_cli.py -q`.
- [ ] Run `uv run ruff format src tests` followed by `uv run ruff check src tests` and `uv run ruff format --check src tests`.
- [ ] Run `uv run pytest -q && uv build`.
- [ ] Install the tool into a disposable `/tmp` tool directory. Initialize a current database, inspect/diff/apply configuration, create a legacy v1 database, confirm normal failure, manually upgrade it, and confirm `pool status` succeeds.
- [ ] Request independent review against the approved design and address all Critical/P0 and Important/P1 findings.
- [ ] Push the branch, update PR #1 verification evidence, confirm clean merge state, and report merge readiness without merging.
