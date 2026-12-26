"""Versioned server-to-runner session initialization payloads."""

from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Literal, TypeAlias
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from omnigent.automation_permissions import FACTORY_ROLE_AUTOMATION_KEY
from omnigent.entities import Conversation
from omnigent.runner.identity import EXECUTION_SOURCES
from omnigent.stores.conversation_store import (
    AUTO_COMPACT_WINDOW_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
)

SessionInitProtocolVersion: TypeAlias = Literal[2]
SESSION_INIT_PROTOCOL_VERSION: SessionInitProtocolVersion = 2
SESSION_INIT_PAYLOAD_KEY = "session_init"


class RunnerSessionInitSnapshot(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """Server-owned session state needed while starting a runner session."""

    model_config = ConfigDict(extra="ignore")

    created_at: int
    updated_at: int
    workspace: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    reasoning_effort: str | None = None
    model_override: str | None = None
    # The model the harness last reported running; a Default resume relaunches on it.
    reported_model: str | None = None
    harness_override: str | None = None
    cost_control_mode_override: str | None = None
    terminal_launch_args: list[str] | None = None
    external_session_id: str | None = None
    parent_session_id: str | None = None
    root_session_id: str | None = None
    inference_config: dict[str, object] | None = None
    # Recorded cost of this session alone, excluding sessions it spawned; a
    # native harness resumes its running cost total from it.
    own_cost_usd: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    # The ACP permission mode chosen at create, e.g. "acceptEdits". Only the server fills
    # it; older servers leave it out, and the runner then uses the agent spec's mode.
    acp_permission_mode: str | None = None


def _own_cost_usd(conversation: Conversation) -> float | None:
    """
    Return the session's own recorded cost for the init snapshot.

    :param conversation: Session whose ``session_usage`` holds its own spend,
        e.g. ``{"total_cost_usd": 1.25}``.
    :returns: The positive cost in USD, or ``None`` when none is recorded.
    """
    cost = (conversation.session_usage or {}).get("total_cost_usd")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        return None
    try:
        value = float(cost)
    except OverflowError:  # an integer too large for a float
        return None
    return value if math.isfinite(value) and value > 0 else None


class RunnerSessionInitEnvelope(BaseModel):  # type: ignore[explicit-any]  # Pydantic uses Any
    """Metadata a current server can send instead of runner callback reads."""

    model_config = ConfigDict(extra="ignore")

    protocol_version: SessionInitProtocolVersion
    server_version: str
    session_id: str
    agent_id: str
    sub_agent_name: str | None = None
    snapshot: RunnerSessionInitSnapshot
    # When True the runner must skip crash-recovery turn detection on this
    # create_session call.  Set by the server whenever it calls session-init
    # immediately before forwarding a message — the forward carries the
    # message, so a recovery turn started from history would process it twice
    # (once from the recovery path, once from the buffered forward).
    suppress_recovery_turn: bool = False
    # Resume an interrupted task in its existing session.
    resume_interrupted_turn: bool = False
    recovery_id: str | None = None
    recovery_prompt: str | None = None
    # Admit host recovery against durable input after local setup finishes.
    require_recovery_admission: bool = False
    # The relay lets a pane-inferred status only annotate a running turn; an older
    # server would let it reopen one a hook just closed.
    accepts_inferred_status: bool = False
    # The relay records an ``input_only`` failure under its own response id and
    # keeps the tracked turn; an older server would end that turn instead.
    accepts_input_only_failures: bool = False
    # Whether the server can route. The runner holds no routing backends of
    # its own, so this is how it learns to advertise ``sys_advise_models``.
    smart_routing_available: bool = False
    # The server's live answer for agents' browser tools in host Chrome; older servers
    # leave it out, and the runner then keeps what it knew.
    chrome_browser_agent_tools: bool | None = None
    # The server's live ``chrome_browser`` answer, which gates the owner's Mac Chrome;
    # older servers leave it out, and the runner then keeps what it knew.
    chrome_browser: bool | None = None
    # The server's informational child-question gate; absence means off.
    child_questions_to_parent: bool | None = None
    # Extra instructions from registered features, for native launches. The server sends
    # the text, or "" to clear it. It leaves the field out when a provider read fails, and
    # older servers never send it; either way, the runner keeps the text it already has.
    session_instructions: str | None = None
    # Omitted when mid-session updates use the full launch text.
    session_update_instructions: str | None = None
    # The part of ``session_instructions`` from providers that also serve claude-sdk, which
    # adds it when its client starts. Sent only when there is some; the runner updates it
    # whenever ``session_instructions`` arrives, so an init without it clears the part.
    sdk_session_instructions: str | None = None
    # The framework skills a registered feature offers this session, e.g. ["setup-project"]
    # for a Factory project's Lead; kept and cleared like ``session_instructions``.
    session_skills: list[str] | None = None
    # The session's provenance from the server's ancestry walk. Left out by older
    # servers and by the builder; the runner reads its absence as "unknown".
    execution_source: str | None = None
    # The revision the server stamps on this session's turns, for the spec this init
    # loads. Left out by older servers; the runner then records none, as before.
    agent_revision: str | None = None

    @field_validator("execution_source", mode="before")
    @classmethod
    def _known_execution_source(cls, value: object) -> str | None:
        """Read a malformed value as unknown rather than reject the whole init."""
        if value is None:
            return None
        return value if isinstance(value, str) and value in EXECUTION_SOURCES else "unknown"


def _launch_labels(conversation: Conversation, auto_compact_window: int | None) -> dict[str, str]:
    """The labels the runner launches with, with only an identity session's window set.

    A stored window label on any other session, copied by a fork or set by an older
    server, is dropped, so it never applies. An identity session without a resolved
    window keeps its stored label.
    """
    labels = dict(conversation.labels)
    if auto_compact_window is not None:
        labels[AUTO_COMPACT_WINDOW_LABEL_KEY] = str(auto_compact_window)
    elif PROJECT_IDENTITY_LABEL_KEY not in labels:
        labels.pop(AUTO_COMPACT_WINDOW_LABEL_KEY, None)
    return labels


class LaunchWindowState(Enum):
    """How a session's launch window was read: not read, resolved, or explicitly off."""

    UNREAD = "unread"
    RESOLVED = "resolved"
    DISABLED = "disabled"


@dataclass
class SessionInitLaunch:
    """Launch settings a provider resolves in the same read as its instructions."""

    state: LaunchWindowState = LaunchWindowState.UNREAD
    auto_compact_window: int | None = None
    permission_labels: dict[str, str] | None = None
    permission_launch_args: list[str] | None = None
    permission_error: Exception | None = None


def with_launch_window(payload: dict[str, object], launch: SessionInitLaunch) -> dict[str, object]:
    """*payload* with its snapshot labels set to the launch's window, or stripped when off.

    A launch that wasn't read keeps the stored window. Only a successful active
    Factory read lets a role session delegate automation consent to server policy.
    """
    if launch.permission_error is not None:
        raise launch.permission_error
    payload = {**payload}
    payload.pop(FACTORY_ROLE_AUTOMATION_KEY, None)
    envelope = payload.get(SESSION_INIT_PAYLOAD_KEY)
    if launch.state is LaunchWindowState.UNREAD or not isinstance(envelope, dict):
        return payload
    snapshot = envelope.get("snapshot")
    if not isinstance(snapshot, dict):
        return payload
    from omnigent.native.permission_modes import (
        ACP_PERMISSION_MODE_LABEL_KEY,
        acp_permission_init_mode,
    )

    labels = dict(snapshot.get("labels", {}))
    labels.update(launch.permission_labels or {})
    acp_mode: dict[str, str | None] = {}
    if ACP_PERMISSION_MODE_LABEL_KEY in (launch.permission_labels or {}):
        # The runner reads the ACP mode from this field, not the labels.
        acp_mode["acp_permission_mode"] = acp_permission_init_mode(
            labels, snapshot.get("harness_override")
        )
    if launch.state is LaunchWindowState.DISABLED or launch.auto_compact_window is None:
        labels.pop(AUTO_COMPACT_WINDOW_LABEL_KEY, None)
    else:
        labels[AUTO_COMPACT_WINDOW_LABEL_KEY] = str(launch.auto_compact_window)
    if launch.state is LaunchWindowState.RESOLVED and labels.get(PROJECT_IDENTITY_LABEL_KEY):
        payload[FACTORY_ROLE_AUTOMATION_KEY] = True
    return {
        **payload,
        SESSION_INIT_PAYLOAD_KEY: {
            **envelope,
            "snapshot": {
                **snapshot,
                "labels": labels,
                **acp_mode,
                **(
                    {"terminal_launch_args": launch.permission_launch_args}
                    if launch.permission_launch_args is not None
                    else {}
                ),
            },
        },
    }


def build_runner_session_init_payload(
    conversation: Conversation,
    *,
    server_version: str,
    suppress_recovery_turn: bool = False,
    resume_interrupted_turn: bool = False,
    recovery_id: str | None = None,
    recovery_prompt: str | None = None,
    require_recovery_admission: bool = False,
    smart_routing_available: bool | None = None,
    agent_revision: str | None = None,
    chrome_browser_agent_tools: bool | None = None,
    chrome_browser: bool | None = None,
    child_questions_to_parent: bool | None = None,
) -> dict[str, object]:
    """Build the versioned initialization fields appended to the legacy body.

    :param agent_revision: The revision the session's turns carry, e.g. the
        value of ``mcp_selection_revision``. ``None`` leaves the field out.

    :param smart_routing_available: The routing answer to stamp. ``None`` stamps
        this process's own answer: the builder runs on the server, the only
        process that can route, so no call site has to remember to pass it.
    :param chrome_browser_agent_tools: The host-Chrome answer to stamp; ``None``
        stamps this server's live one.
    :param chrome_browser: The ``chrome_browser`` answer to stamp; ``None`` stamps
        this server's live one.
    """
    from omnigent.inference_config import snapshot_runtime_config
    from omnigent.native.permission_modes import acp_permission_init_mode

    if conversation.agent_id is None:
        raise ValueError("runner session initialization requires an agent_id")
    if smart_routing_available is None:
        from omnigent.runtime import routing_stamp

        smart_routing_available = routing_stamp()
    if chrome_browser_agent_tools is None:
        from omnigent.server.feature_flags import host_chrome_agent_tools_stamp

        chrome_browser_agent_tools = host_chrome_agent_tools_stamp()
    if chrome_browser is None:
        from omnigent.server.feature_flags import chrome_browser_stamp

        chrome_browser = chrome_browser_stamp()
    if child_questions_to_parent is None:
        from omnigent.server.feature_flags import child_questions_to_parent_stamp

        child_questions_to_parent = child_questions_to_parent_stamp()
    envelope = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version=server_version,
        session_id=conversation.id,
        agent_id=conversation.agent_id,
        sub_agent_name=conversation.sub_agent_name,
        suppress_recovery_turn=suppress_recovery_turn,
        resume_interrupted_turn=resume_interrupted_turn,
        recovery_id=(recovery_id or uuid4().hex) if resume_interrupted_turn else None,
        recovery_prompt=recovery_prompt,
        require_recovery_admission=require_recovery_admission,
        accepts_inferred_status=True,
        accepts_input_only_failures=True,
        smart_routing_available=smart_routing_available,
        agent_revision=agent_revision,
        chrome_browser_agent_tools=chrome_browser_agent_tools,
        chrome_browser=chrome_browser,
        child_questions_to_parent=child_questions_to_parent,
        snapshot=RunnerSessionInitSnapshot(
            created_at=conversation.created_at,
            updated_at=conversation.updated_at,
            workspace=conversation.workspace,
            labels=_launch_labels(conversation, None),
            reasoning_effort=conversation.reasoning_effort,
            model_override=conversation.model_override,
            reported_model=conversation.reported_model,
            harness_override=conversation.harness_override,
            cost_control_mode_override=conversation.cost_control_mode_override,
            terminal_launch_args=conversation.terminal_launch_args,
            external_session_id=conversation.external_session_id,
            parent_session_id=conversation.parent_conversation_id,
            root_session_id=conversation.root_conversation_id,
            inference_config=snapshot_runtime_config(conversation.inference_snapshot),
            own_cost_usd=_own_cost_usd(conversation),
            acp_permission_mode=acp_permission_init_mode(
                conversation.labels, conversation.harness_override
            ),
        ),
    )
    return {
        "session_id": conversation.id,
        "agent_id": conversation.agent_id,
        "sub_agent_name": conversation.sub_agent_name,
        # Leave the field out, so that with no provider registered the init message is
        # exactly what it was before the field existed. with_session_instructions adds
        # the field when a provider is registered.
        SESSION_INIT_PAYLOAD_KEY: envelope.model_dump(
            mode="json",
            exclude={
                "session_instructions",
                "session_update_instructions",
                "sdk_session_instructions",
                "session_skills",
                "execution_source",
            }
            | ({"agent_revision"} if agent_revision is None else set()),
        ),
    }


class RunnerInferenceConfigMismatch(ValueError):
    """A session cannot share a runner carrying another saved provider configuration."""


def validate_runner_inference_config(expected: dict[str, object] | None) -> None:
    """Require the session to use the provider map the runner loaded at launch."""
    from omnigent.inference_config import load_runtime_inference_config

    actual = load_runtime_inference_config({})
    expected = expected or {}
    if any(actual.get(key, {}) != expected.get(key, {}) for key in ("providers", "inference")):
        raise RunnerInferenceConfigMismatch(
            "This runner has a different saved provider configuration; launch a new runner."
        )


def parse_runner_session_init_envelope(
    body: dict[str, object],
) -> RunnerSessionInitEnvelope | None:
    """Return a supported envelope, or ``None`` for the removable legacy path."""
    raw = body.get(SESSION_INIT_PAYLOAD_KEY)
    if not isinstance(raw, dict):
        return None
    if raw.get("protocol_version") != SESSION_INIT_PROTOCOL_VERSION:
        return None
    try:
        return RunnerSessionInitEnvelope.model_validate(raw)
    except ValidationError as exc:
        raise ValueError("invalid runner session initialization envelope") from exc
