"""Parse the saved Slack trigger without loading Factory's beta stores."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.ticket_store import parse_id

_HEADER = re.compile(r"^<!-- omnigent-trigger v1 ([^\n]*) -->\n")


def trigger_config(prompt: str) -> dict | None:
    """Read a Slack trigger header without trusting any of its fields."""
    match = _HEADER.match(prompt)
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except (ValueError, TypeError):
        return None
    return config if isinstance(config, dict) and config.get("source") == "slack" else None


def factory_target(prompt: str) -> tuple[str, str] | None:
    """Read the project and binding ids from the persisted trigger configuration."""
    config = trigger_config(prompt)
    if config is None:
        return None
    target = config.get("factoryTarget")
    if not isinstance(target, dict):
        return None
    project, binding = target.get("projectId"), target.get("bindingId")
    if not isinstance(project, str) or not isinstance(binding, str):
        return None
    if parse_id(project) != project or parse_id(binding) != binding:
        return None
    return project, binding


@dataclass(frozen=True)
class ManagerPlacement:
    """A validated launch target for a manager's private continuation."""

    host_id: str | None = None
    execution_target: str = "connected_host"
    guard: Callable[[ScheduledTask | None], None] | None = None


def manager_workspace_fields(
    task: ScheduledTask, *, discard_routing: bool
) -> dict[str, str | None]:
    """Discard the previous host's workspace and worktree branch when routing changes."""
    return {
        "workspace": None if discard_routing else task.workspace,
        "base_branch": None if discard_routing else task.base_branch,
    }


@dataclass(frozen=True)
class PreparedManagerSession:
    """A private continuation that its caller must attach or discard."""

    session_id: str
    discard: Callable[[], None]
    guard: Callable[[ScheduledTask], None]
    host_id: str | None = None


class ManagerHostUnavailableError(OmnigentError):
    """Leave a manager paused until its owner can prepare it on an online host."""

    def __init__(self) -> None:
        super().__init__(
            "Connect a host, then Repair, then Resume from Automations.", code=ErrorCode.CONFLICT
        )


def manager_marker_policy(prompt: str, operation: Literal["share", "clone", "private"]) -> bool:
    """Keep saved manager markers private during rollback, without any store access."""
    if factory_target(prompt) is None:
        return False
    if operation == "share":
        raise OmnigentError("Slack managers must remain private", code=ErrorCode.FORBIDDEN)
    if operation == "clone":
        raise OmnigentError("Slack managers cannot be cloned", code=ErrorCode.INVALID_INPUT)
    return True
