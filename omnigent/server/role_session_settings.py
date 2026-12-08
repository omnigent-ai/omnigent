"""A project role's session settings: what its sessions and the workers it starts run with.

Every per-role setting resolves here, so a role's fresh sessions, its live session
after an edit and the workers it starts agree on one value.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.entities.project import ProjectIdentity

# The project's default for its roles' compaction size, in its config; each role may override it.
ROLE_COMPACT_TOKENS_CONFIG_KEY = "role_compact_tokens"


@dataclass(frozen=True)
class RoleSessionSettings:
    """A role's session settings; ``None`` leaves the harness's own default.

    :param model: Model id, e.g. ``"provider/model-id"``.
    :param effort: Reasoning effort, e.g. ``"high"``.
    :param compact_tokens: Context size in tokens at which the role's own session
        compacts, e.g. ``200000``. Workers don't inherit it.
    """

    model: str | None = None
    effort: str | None = None
    compact_tokens: int | None = None

    def create_fields(self) -> dict[str, str]:
        """The values that are set, as session-create fields."""
        fields = {"model_override": self.model, "reasoning_effort": self.effort}
        return {field: value for field, value in fields.items() if value}


def _config_text(config: dict[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = config.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def project_role_compact_tokens(config: dict[str, Any]) -> int | None:
    """The project's default compaction size for its roles, when one is set and in range."""
    from omnigent.entities.project import (
        PROJECT_IDENTITY_COMPACT_TOKENS_MAX,
        PROJECT_IDENTITY_COMPACT_TOKENS_MIN,
    )

    value = config.get(ROLE_COMPACT_TOKENS_CONFIG_KEY)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if not PROJECT_IDENTITY_COMPACT_TOKENS_MIN <= value <= PROJECT_IDENTITY_COMPACT_TOKENS_MAX:
        return None
    return value


def role_own_settings(identity: ProjectIdentity) -> RoleSessionSettings:
    """What the role sets itself, without the project's defaults."""
    return RoleSessionSettings(
        model=identity.model or None,
        effort=identity.effort or None,
        compact_tokens=identity.compact_tokens or None,
    )


def role_session_settings(project: Project, identity: ProjectIdentity) -> RoleSessionSettings:
    """What the role's sessions start with: its own settings, else the project's defaults.

    A persona the owner made the project's router stands in for the Lead, so it keeps
    its harness's own compaction size.
    """
    own = role_own_settings(identity)
    config = project.config
    is_router = identity.id == project.router_identity_id
    return RoleSessionSettings(
        model=own.model or _config_text(config, "model", "model_override"),
        effort=own.effort or _config_text(config, "effort", "reasoning_effort"),
        compact_tokens=None
        if is_router
        else own.compact_tokens or project_role_compact_tokens(config),
    )


def role_worker_defaults(
    own: RoleSessionSettings,
    requested_fields: Collection[str],
    *,
    role_harness: str | None,
    worker_harness: str | None,
) -> dict[str, str]:
    """The role's model and effort for a worker it starts, where the request sets neither.

    They apply only to a worker on the role's own harness, since model ids and effort
    levels belong to one harness.

    :param own: The role's own settings, from :func:`role_own_settings`.
    :param requested_fields: Fields the create request set; one it set, even to null,
        keeps its value.
    :param role_harness: The role session's canonical harness, or ``None`` when unknown.
    :param worker_harness: The worker's canonical harness, or ``None`` when unknown.
    :returns: ``model_override`` / ``reasoning_effort`` updates for the create.
    """
    if role_harness is None or role_harness != worker_harness:
        return {}
    return {
        field: value
        for field, value in own.create_fields().items()
        if field not in requested_fields
    }
