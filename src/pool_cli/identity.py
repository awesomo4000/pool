"""Holder capture, ownership matching, and conservative liveness checks."""

import getpass
import os
import socket
from pathlib import Path

import psutil

from pool_cli.database import make_id
from pool_cli.models import Holder, Liveness

_SHELL_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh", "fish", "csh", "tcsh"})


def capture_holder() -> Holder:
    """Describe the invoking shell or process rather than the short-lived CLI."""
    pid = os.getppid()
    parent_pid: int | None = None
    process_start: float | None = None
    command_line: str | None = None
    try:
        process = _stable_requester(psutil.Process(pid))
        pid = process.pid
        parent_pid = process.ppid()
        process_start = process.create_time()
        command_line = " ".join(process.cmdline()) or None
    except (psutil.Error, OSError):
        pass

    try:
        terminal = os.ttyname(0)
    except OSError:
        terminal = None

    return Holder(
        user=getpass.getuser(),
        host=socket.gethostname(),
        pid=pid,
        parent_pid=parent_pid,
        process_start=process_start,
        terminal=terminal,
        cwd=str(Path.cwd()),
        command_line=command_line,
        uuid=make_id("holder"),
    )


def caller_owns(stored: Holder, caller: Holder, holder_uuid_env: str | None) -> bool:
    """Match an exact holder token or a strong local process identity."""
    if holder_uuid_env == stored.uuid:
        return True
    if stored.process_start is None or caller.process_start is None:
        return False
    return (
        caller.user == stored.user
        and caller.host == stored.host
        and caller.pid == stored.pid
        and abs(caller.process_start - stored.process_start) < 0.001
    )


def _stable_requester(process: psutil.Process) -> psutil.Process:
    """Collapse command-substitution shell children into their owning shell."""
    while process.name() in _SHELL_NAMES:
        try:
            parent = process.parent()
            same_invocation = (
                parent is not None
                and parent.name() == process.name()
                and parent.cmdline() == process.cmdline()
            )
        except (psutil.Error, OSError):
            break
        if not same_invocation:
            break
        process = parent
    return process


def holder_liveness(holder: Holder) -> Liveness:
    """Prove local holder liveness without guessing about remote processes."""
    if holder.host != socket.gethostname() or holder.process_start is None:
        return "unknown"
    try:
        process = psutil.Process(holder.pid)
        current_start = process.create_time()
    except psutil.NoSuchProcess:
        return "dead"
    except (psutil.AccessDenied, psutil.Error, OSError):
        return "unknown"
    if abs(current_start - holder.process_start) >= 0.001:
        return "dead"
    return "alive"
