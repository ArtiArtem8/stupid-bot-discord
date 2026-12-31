"""Generic runtime health records shared by application and feature loops."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

__all__ = ("ComponentHealth", "HealthProvider", "TaskHealth")


@dataclass(frozen=True, slots=True)
class TaskHealth:
    """One expected loop's current state, without restarting failed work."""

    name: str
    running: bool
    failed: bool = False

    def summary(self) -> str:
        state = "failed" if self.failed else "stopped"
        if self.running:
            state = "running"
        return f"{self.name}:{state}"


@dataclass(frozen=True, slots=True)
class ComponentHealth:
    """Expose feature readiness and expected loops without exposing mutable owners."""

    ready: bool
    tasks: tuple[TaskHealth, ...] = ()


@runtime_checkable
class HealthProvider(Protocol):
    """Let diagnostics sample loaded components without importing their modules."""

    @property
    def runtime_health(self) -> ComponentHealth:
        """Read local state only; do not initiate I/O or recovery."""
        ...
