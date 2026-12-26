"""Shared Factory automation authority and unattended-mode decisions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, is_dataclass
from typing import Any

from omnigent.entities import Conversation
from omnigent.harness_aliases import canonicalize_harness, is_native_harness
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

APPROVAL_SKIP_ERROR = "An agent can't set an automation to a mode that skips approval"
FACTORY_ROLE_AUTOMATION_KEY = "factory_role_automation"
FACTORY_ROLE_AUTOMATION_HEADER = "X-Omnigent-Factory-Role-Automation"
AUTOMATION_TARGET_FIELDS = (
    "session_id",
    "session_mode",
    "source_session_id",
    "project_id",
    "agent_id",
    "permission_mode",
)


def automation_target(value: Any) -> dict[str, Any]:
    """Project an API request or stored task onto the shared decision inputs."""
    return {name: getattr(value, name) for name in AUTOMATION_TARGET_FIELDS}


def is_plain_automation_pause(proposed: Mapping[str, Any], stored: Any) -> bool:
    """A pause may echo stored settings, but must not change any other field."""

    def unchanged(key: str, value: Any) -> bool:
        if not hasattr(stored, key):
            return False
        actual = getattr(stored, key)
        if key in {"mcp_services", "policies"} and isinstance(value, (list, tuple)):
            actual = [asdict(item) if is_dataclass(item) else item for item in actual]
            value = [asdict(item) if is_dataclass(item) else item for item in value]
            if key == "policies":
                value = [
                    {"factory_params": None, **item} if isinstance(item, Mapping) else item
                    for item in value
                ]
        return value == actual

    return (
        stored is not None
        and proposed.get("state") == "paused"
        and all(
            key in {"scheduled_task_id", "state"} or unchanged(key, value)
            for key, value in proposed.items()
        )
    )


def active_automation_project(factory: Any, source: Conversation, project: Any = None) -> Any:
    """Resolve live activation with only project and Lead primary-key reads."""
    if factory is None or not source.project_id or not factory.may_be_enabled():
        return None
    if project is None or project.id != source.project_id:
        project = factory.project(source.project_id, refresh_gate=False)
    return project if project is not None and factory.project_active(project) else None


def role_automation_default_project(
    factory: Any, source: Conversation, arguments: Mapping[str, Any]
) -> str | None:
    """A Factory role's create without a project files its runs into the role's project."""
    from omnigent.entities.scheduled_task import create_uses_default_automation_project

    if not source.labels.get(PROJECT_IDENTITY_LABEL_KEY):
        return None
    if not create_uses_default_automation_project(arguments):
        return None
    project = active_automation_project(factory, source)
    return project.id if project is not None else None


def automation_level_cap(
    source: Conversation, actor: Mapping[str, str] | None = None
) -> int | None:
    """Retain every published input limit, including the recorded policy actor's."""
    from omnigent.server.factory_turn_cap import effective_level_cap

    return effective_level_cap(source.labels, forwarded=True, actor=actor)


def may_manage_automation(
    source: Conversation | None,
    target: Mapping[str, Any],
    *,
    active_project_id: str | None,
    verified: bool,
    current_role: bool = False,
    copied_source: Conversation | None = None,
    existing_target: bool = False,
    actor: Mapping[str, str] | None = None,
) -> bool:
    """A named role manages its own work; the Lead manages its project's work."""
    if not verified or source is None or not active_project_id:
        return False
    from omnigent.server.auth import LEVEL_MANAGE

    cap = automation_level_cap(source, actor)
    if cap is not None and cap < LEVEL_MANAGE:
        return False
    role = source.labels.get(PROJECT_IDENTITY_LABEL_KEY)
    if not role or source.project_id != active_project_id:
        return False
    if target.get("project_id") != active_project_id:
        return False
    from omnigent.planes.roles import is_lead_identity

    if is_lead_identity(role):
        return True
    if target.get("session_mode") == "continue":
        return target.get("session_id") == source.id
    if target.get("agent_id") != source.agent_id:
        return False
    if target.get("source_session_id") == source.id:
        return current_role or existing_target
    return bool(
        copied_source is not None
        and (existing_target or current_role)
        and target.get("source_session_id") == copied_source.id
        and copied_source.project_id == active_project_id
        and copied_source.agent_id == source.agent_id
        and copied_source.labels.get(PROJECT_IDENTITY_LABEL_KEY) == role
    )


def refuses_automation_mode(*, verified: bool, active: bool, mode: str | None) -> bool:
    """Refuse known approval-skipping modes for an active project's agent."""
    return verified and active and mode in APPROVAL_SKIPPING_PERMISSION_MODES


def _automation_harness(spec: Any, session: Conversation | None) -> str | None:
    """Prefer the bound session's native wrapper or override to its agent default."""
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    wrapper = (
        native_coding_agent_for_wrapper_label(session.labels.get(WRAPPER_LABEL_KEY))
        if session
        else None
    )
    harness = wrapper.harness if wrapper else session.harness_override if session else None
    return harness or (spec.executor.harness_kind if spec is not None else None)


def default_automation_mode(spec: Any, *, session: Conversation | None = None) -> str | None:
    """Native defaults come from the CLI; SDK defaults may come from the spec."""
    harness = _automation_harness(spec, session)
    if is_native_harness(harness):
        return None
    configured = spec.executor.config.get("permission_mode")
    if configured is not None:
        return str(configured)
    return "auto" if harness == "claude-sdk" else None


def effective_automation_mode(
    target: Mapping[str, Any],
    *,
    session: Conversation | None,
    default_mode: str | None,
    harness: str | None = None,
) -> str | None:
    """Resolve the task override, continued session, and destination agent default."""
    from omnigent.server.routes._sessions.common import _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY
    from omnigent.server.scheduled.harness_settings import (
        codex_confirmed_permission_mode,
        source_permission_mode,
    )

    mode = target.get("permission_mode")
    if target.get("session_mode") == "continue":
        inherited = source_permission_mode(session) if session is not None else None
        continued_harness = canonicalize_harness(harness or _automation_harness(None, session))
        if session is not None and (
            continued_harness == "codex-native"
            or (
                continued_harness is None
                and _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY in session.labels
            )
        ):
            confirmed = codex_confirmed_permission_mode(session)
            if confirmed is None:
                return "custom"
            if inherited == "unknown" and mode is None:
                return inherited
            return confirmed
        if inherited is not None and any(
            inherited in modes for modes in PERMISSION_LAUNCH_ARGS.values()
        ):
            return inherited
        return mode or inherited or default_mode
    return mode or default_mode


@dataclass(frozen=True)
class AutomationDecisionInput:
    """Stored authority, merged destination, and the mode its runtime actually uses."""

    destination: Mapping[str, Any]
    mode: str | None
    unresolved_mode: bool = False
    stored: Mapping[str, Any] | None = None
    copied_source: Conversation | None = None
    stored_copied_source: Conversation | None = None
    continued_session: Conversation | None = None

    @property
    def refuses_mode(self) -> bool:
        """Unresolved native authority and approval-skipping modes are refused."""
        return (
            self.unresolved_mode
            or self.destination.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES
            or refuses_automation_mode(verified=True, active=True, mode=self.mode)
        )

    def may_manage(
        self,
        source: Conversation,
        project_id: str,
        *,
        current_role: bool = False,
        actor: Mapping[str, str] | None = None,
    ) -> bool:
        """Consent-free updates must own both the stored work and its destination."""
        if self.continued_session is not None and self.continued_session.project_id != project_id:
            return False
        return (
            self.stored is None
            or may_manage_automation(
                source,
                self.stored,
                active_project_id=project_id,
                verified=True,
                copied_source=self.stored_copied_source,
                existing_target=True,
                actor=actor,
            )
        ) and may_manage_automation(
            source,
            self.destination,
            active_project_id=project_id,
            verified=True,
            current_role=current_role,
            copied_source=self.copied_source,
            existing_target=self.stored is not None,
            actor=actor,
        )


def resolve_automation_input(
    source: Conversation,
    proposed: Mapping[str, Any],
    *,
    load_session: Callable[[str], Conversation | None],
    load_spec: Callable[[str], Any],
    stored: Any = None,
    source_spec: Any = None,
    loaded_session: Conversation | None = None,
    reuse_source: bool = True,
) -> AutomationDecisionInput:
    """Resolve each destination once, sharing rows when a mutation retains its runtime."""
    from omnigent.server.scheduled.harness_settings import source_permission_mode

    original = automation_target(stored) if stored is not None else None
    destination = {
        "session_mode": "new",
        **(original or {}),
        **{key: proposed[key] for key in AUTOMATION_TARGET_FIELDS if key in proposed},
    }
    if original is not None and destination.get("agent_id") != original["agent_id"]:
        if "permission_mode" not in proposed:
            destination["permission_mode"] = None
        if "session_id" not in proposed:
            destination["session_id"] = None
    if destination["session_mode"] != "continue":
        destination["session_id"] = None

    def runtime(
        target: Mapping[str, Any], reuse: Conversation | None = None
    ) -> Conversation | None:
        session_id = (
            target.get("session_id")
            if target.get("session_mode") == "continue"
            else target.get("source_session_id")
        )
        if session_id is None:
            return None
        if loaded_session is not None and loaded_session.id == session_id:
            return loaded_session
        if reuse_source and session_id == source.id:
            return source
        if reuse is not None and reuse.id == session_id:
            return reuse
        resolved = load_session(session_id)
        if resolved is None:
            raise LookupError("Automation session is unavailable")
        return resolved

    session = runtime(destination)
    original_session = runtime(original, session) if original is not None else None
    for target, bound_session in ((destination, session), (original, original_session)):
        if target is not None and target.get("session_mode") == "continue" and bound_session:
            if target.get("project_id") is None:
                target["project_id"] = bound_session.project_id
            target.setdefault("agent_id", bound_session.agent_id)
    execution_session = session if destination.get("session_mode") == "continue" else None
    agent_id = (
        execution_session.agent_id
        if execution_session is not None
        else destination.get("agent_id")
    )
    default_mode = None
    runtime_spec = source_spec if agent_id == source.agent_id else None
    needs_spec = execution_session is None and runtime_spec is None
    needs_default = destination.get("permission_mode") is None or (
        destination.get("permission_mode") == "default"
        and _automation_harness(runtime_spec, execution_session) is None
    )
    if (
        (needs_spec or needs_default)
        and destination.get("permission_mode") not in APPROVAL_SKIPPING_PERMISSION_MODES
        and (execution_session is None or source_permission_mode(execution_session) is None)
    ):
        if agent_id is None:
            raise LookupError("Automation agent is unavailable")
        runtime_spec = runtime_spec if runtime_spec is not None else load_spec(agent_id)
        default_mode = default_automation_mode(runtime_spec, session=execution_session)
    harness = canonicalize_harness(_automation_harness(runtime_spec, execution_session))
    mode = effective_automation_mode(
        destination, session=execution_session, default_mode=default_mode, harness=harness
    )
    return AutomationDecisionInput(
        destination=destination,
        stored=original,
        mode=mode,
        unresolved_mode=(
            (mode is not None or is_native_harness(harness))
            and not any(mode in modes for modes in PERMISSION_LAUNCH_ARGS.values())
        )
        or (
            harness == "codex-native"
            and mode in PERMISSION_LAUNCH_ARGS[harness]
            and not PERMISSION_LAUNCH_ARGS[harness][mode]
        ),
        copied_source=session if destination.get("session_mode") == "new" else None,
        continued_session=session if destination.get("session_mode") == "continue" else None,
        stored_copied_source=original_session
        if original is not None and original.get("session_mode") == "new"
        else None,
    )
