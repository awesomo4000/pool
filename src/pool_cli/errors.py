"""Domain errors with stable Unix exit codes."""


class PoolError(Exception):
    """Base error exposed by the command-line interface."""

    exit_code = 1


class ConfigurationError(PoolError):
    """Configuration input is invalid."""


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
