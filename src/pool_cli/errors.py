"""Domain errors with stable Unix exit codes."""

import shlex


class PoolError(Exception):
    """Base error exposed by the command-line interface."""

    exit_code = 1


class ConfigurationError(PoolError):
    """Configuration input is invalid."""


class DatabaseVersionError(PoolError):
    """The database schema is incompatible with the running CLI."""

    def __init__(self, path: object, current_version: int, required_version: int) -> None:
        self.current_version = current_version
        self.required_version = required_version
        if current_version > required_version:
            message = (
                f"database schema version {current_version} is newer than supported version "
                f"{required_version}; upgrade the pool CLI"
            )
        else:
            command = f"pool db upgrade --db {shlex.quote(str(path))}"
            message = (
                f"database schema version {current_version} is older than required version "
                f"{required_version}; automatic migration is disabled. Run: {command}"
            )
        super().__init__(message)


class NoResourceAvailable(PoolError):
    """No ready resource can satisfy a lease request."""

    exit_code = 3


class NotFound(PoolError):
    """A requested lease or resource does not exist."""

    exit_code = 4


class NotOwned(PoolError):
    """The caller does not own the active lease."""

    exit_code = 5


class HookFailed(PoolError):
    """A resource hook failed."""

    exit_code = 6


class StateConflict(PoolError):
    """The requested operation conflicts with current state."""

    exit_code = 7
