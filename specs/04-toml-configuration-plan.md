# TOML configuration implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use test-driven development and execute each task in order.

**Goal:** Move all inventory handling to TOML and make `.pool/pool.toml` plus `.pool/pool.sqlite` the zero-option initialization layout.

**Architecture:** `pool_cli.config` parses bytes with standard-library `tomllib` and owns starter-file creation. The Click command selects paths and distinguishes scaffold creation from database initialization. Persistence and lease workflows remain unchanged.

**Tech Stack:** Python 3.11+, `tomllib`, Click, SQLite, psutil, pytest, Ruff, uv

## Global constraints

- No references to the removed format or parser remain anywhere in the repository.
- Missing configuration files are created but never overwritten.
- Scaffolding does not create a database.
- Empty inventories cannot initialize a database.
- Explicit `--config` and `--db` paths remain supported.
- Existing database path precedence remains `--db`, `POOL_DB`, then `.pool/pool.sqlite`.

### Task 1: TOML loader

**Files:** `tests/test_config.py`, `src/pool_cli/config.py`, `pyproject.toml`, `uv.lock`

- [ ] Replace configuration fixtures with TOML and add malformed TOML, date/time metadata, array metadata, empty classes, and empty resources cases.
- [ ] Run `uv run pytest tests/test_config.py -q` and confirm failures against the old loader.
- [ ] Replace the parser with `tomllib.load`, map `TOMLDecodeError` to `ConfigurationError`, and retain strict key and scalar validation.
- [ ] Remove the external parser dependency and refresh `uv.lock`.
- [ ] Run the focused tests and Ruff checks.

### Task 2: Starter configuration

**Files:** `tests/test_config.py`, `src/pool_cli/config.py`

- [ ] Add tests for `write_starter_config(path)`: parent creation, valid commented template, mode-independent content, and refusal to overwrite.
- [ ] Run the focused tests and confirm the helper is absent.
- [ ] Implement `DEFAULT_CONFIG_PATH = Path(".pool/pool.toml")`, a static starter template, and exclusive file creation.
- [ ] Run the focused tests.

### Task 3: Init command defaults

**Files:** `tests/test_cli.py`, `src/pool_cli/cli.py`

- [ ] Add CLI tests proving zero-option `pool init` creates only `.pool/pool.toml`, a second run with edited inventory creates `.pool/pool.sqlite`, JSON reports both paths, explicit missing config paths scaffold, and existing configs are not overwritten.
- [ ] Run the new CLI tests and confirm failures against the required old option.
- [ ] Make `--config` default to `.pool/pool.toml`; when absent, write the starter and return without opening SQLite; when present, load and initialize normally.
- [ ] Convert all CLI fixtures to TOML and run `tests/test_cli.py`.

### Task 4: Repository cutover

**Files:** `README.md`, `specs/*.md`, remaining `tests/*.py`

- [ ] Convert examples, filenames, language fences, model fixture source paths, and prose to TOML.
- [ ] Update the manual with the two-step zero-option initialization flow and clean-cutover note.
- [ ] Search the full repository case-insensitively for the removed format name, file extensions, and parser package; require zero matches.
- [ ] Run `uv run pytest -q`, Ruff lint/format checks, and `uv build`.
- [ ] Install with isolated `UV_TOOL_DIR` and `UV_TOOL_BIN_DIR`; run scaffold, edit, initialize, lease, release, recycle, history export, and concurrent acquisition smoke scenarios.
