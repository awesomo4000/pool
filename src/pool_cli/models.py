"""Typed values shared by configuration, persistence, and workflows."""

from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Literal, TypeAlias

Scalar: TypeAlias = str | int | float | bool | None
Liveness: TypeAlias = Literal["alive", "dead", "unknown"]


class ResourceState(StrEnum):
    READY = "ready"
    LEASED = "leased"
    DIRTY = "dirty"
    CHECKING = "checking"
    RECYCLING = "recycling"
    DEAD = "dead"
    DISABLED = "disabled"


class LeaseState(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"
    RECLAIMED = "reclaimed"
    LOST = "lost"


@dataclass(frozen=True, slots=True)
class ClassConfig:
    name: str
    default_ttl_seconds: int
    stale_policy: str = "dirty"
    direct_ready_on_clean_release: bool = False
    hook_timeout: int = 120
    hooks: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ResourceConfig:
    id: str
    class_name: str
    metadata: dict[str, Scalar] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    auto_migrate: bool = False


@dataclass(frozen=True, slots=True)
class PoolConfig:
    source: Path
    classes: dict[str, ClassConfig]
    resources: tuple[ResourceConfig, ...]
    database: DatabaseConfig = field(default_factory=DatabaseConfig)


@dataclass(frozen=True, slots=True)
class Holder:
    user: str
    host: str
    pid: int
    parent_pid: int | None
    process_start: float | None
    terminal: str | None
    cwd: str
    command_line: str | None
    uuid: str

    def as_dict(self) -> dict[str, str | int | float | None]:
        return {
            "user": self.user,
            "host": self.host,
            "pid": self.pid,
            "parent_pid": self.parent_pid,
            "process_start": self.process_start,
            "terminal": self.terminal,
            "cwd": self.cwd,
            "command_line": self.command_line,
            "uuid": self.uuid,
        }

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> "Holder":
        return cls(
            user=str(value["user"]),
            host=str(value["host"]),
            pid=int(value["pid"]),
            parent_pid=int(value["parent_pid"]) if value.get("parent_pid") is not None else None,
            process_start=(
                float(value["process_start"]) if value.get("process_start") is not None else None
            ),
            terminal=str(value["terminal"]) if value.get("terminal") is not None else None,
            cwd=str(value["cwd"]),
            command_line=(
                str(value["command_line"]) if value.get("command_line") is not None else None
            ),
            uuid=str(value["uuid"]),
        )


@dataclass(frozen=True, slots=True)
class HookResult:
    exit_code: int
    stdout: str
    stderr: str
