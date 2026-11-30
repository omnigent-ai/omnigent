"""Project memory: memory a project owns, with a shared area and one area per role.

A project's memory is one :class:`MemoryActor` of type ``project``. Inside it:

* ``/project/...`` is shared by everyone on the project;
* ``/identities/<identity id>/...`` belongs to one role, ``orchestrator`` for the Lead.

People who can edit the project write anywhere in that layout. An agent writes only
from a session holding one of the project's roles, and only to the shared area and its
own role's area. Everyone on the project, and every agent session filed in it, reads
all of it. The project and role always come from the URL and the calling session.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.memory_store import ACTOR_TYPE_PROJECT, MemoryActor, path_in_prefix

SHARED_AREA = "/project"
IDENTITIES_AREA = "/identities"


# The Project settings switch: on by default, ``config["memory"] = {"enabled": false}``
# turns a project's agent memory off.
MEMORY_CONFIG_KEY = "memory"
MEMORY_OFF_MESSAGE = "Agent memory is off for this project; turn it on in Project settings"


def memory_switch_on(config: dict[str, Any] | None) -> bool:
    """Whether a project's settings leave its agent memory on: only an explicit
    ``{"enabled": false}`` turns it off."""
    raw = (config or {}).get(MEMORY_CONFIG_KEY)
    return not (isinstance(raw, dict) and raw.get("enabled") is False)


def project_memory_available(app: Any) -> bool:
    """Whether this deployment can serve project memory: a store, and no ``-memory``."""
    from omnigent.server.feature_flags import Feature, FeatureFlags

    flags = getattr(app.state, "feature_flags", FeatureFlags())
    store = getattr(app.state, "memory_store", None)
    return store is not None and not flags.explicitly_disabled(Feature.MEMORY)


def project_memory_enabled(app: Any, project: Any) -> bool:
    """Whether *project*'s agent memory is on: its settings switch, unless the deployment
    turned memory off. Personal memory keeps the deployment's ``memory`` flag instead."""
    return project_memory_available(app) and memory_switch_on(getattr(project, "config", None))


# Sub-agents carry no project; their nearest filed ancestor's applies, as in /v1/memory.
_MAX_LINEAGE_DEPTH = 32


def session_project_id(conversations: Any, conversation: Any) -> str | None:
    """The project *conversation* or its nearest ancestor is filed in, or ``None``."""
    current, depth = conversation, 0
    while current is not None and depth <= _MAX_LINEAGE_DEPTH:
        if getattr(current, "project_id", None):
            return current.project_id
        parent = getattr(current, "parent_conversation_id", None)
        if not parent:
            return None
        current, depth = conversations.get_conversation(parent), depth + 1
    return None


def session_memory_state(
    app: Any, conversations: Any, projects: Any, conversation: Any, *, user_id: str | None
) -> tuple[bool, bool | None]:
    """Whether *conversation* gets the memory tools, and its project's memory switch.

    A project session follows its project's switch; any other session the deployment's
    ``memory`` flag. The second value is ``None`` outside a project.
    """
    project_id = session_project_id(conversations, conversation)
    if project_id is None:
        available = getattr(app.state, "memory_available", None)
        return bool(available is not None and available()), None
    project = projects.get(project_id, user_id=user_id) if projects is not None else None
    enabled = project is not None and project_memory_enabled(app, project)
    return enabled, enabled


def require_project_memory(app: Any, project: Any) -> None:
    """Refuse a project memory call while the project's memory is off.

    :raises OmnigentError: ``FORBIDDEN`` saying how to turn it on.
    """
    if not project_memory_enabled(app, project):
        raise OmnigentError(MEMORY_OFF_MESSAGE, code=ErrorCode.FORBIDDEN)


def project_memory_actor(project_id: str) -> MemoryActor:
    """The owner of *project_id*'s memory."""
    return MemoryActor(ACTOR_TYPE_PROJECT, project_id)


# One document per role: its current focus, open threads and decisions in flight.
WORKING_STATE = "working-state"


def working_state_path(identity_id: str) -> str:
    """Where a role keeps its working-state document."""
    return f"{identity_area(identity_id)}/{WORKING_STATE}"


# A role's branches each keep a private copy of its working state here.
BRANCHES = "branches"


def branch_area(identity_id: str, session_id: str) -> str:
    """The area of one branch of a role, keyed by the branch session."""
    return f"{identity_area(identity_id)}/{BRANCHES}/{session_id}"


def branch_working_state_path(identity_id: str, session_id: str) -> str:
    """Where a branch of a role keeps its copy of the working state."""
    return f"{branch_area(identity_id, session_id)}/{WORKING_STATE}"


def merge_proposal_path(identity_id: str, session_id: str) -> str:
    """Where a branch keeps the change it last proposed to the role's working state."""
    return f"{branch_area(identity_id, session_id)}/merge-proposal"


# The main session records what it did with each branch's proposal here.
MERGES = "merges"


def merge_outcome_path(identity_id: str, session_id: str) -> str:
    """Where the role's main session records the outcome of one branch's proposal."""
    return f"{identity_area(identity_id)}/{MERGES}/{session_id}"


def identity_area(identity_id: str) -> str:
    """The area one role writes, e.g. ``/identities/orchestrator`` for the Lead."""
    return f"{IDENTITIES_AREA}/{identity_id}"


@dataclass(frozen=True)
class ProjectMemoryCaller:
    """Who is reading or writing a project's memory.

    :param project_id: The project whose memory it is.
    :param is_agent: Whether an agent session made the call.
    :param identity_id: The role the calling session holds, or ``None`` for a person
        or an agent session that holds no role.
    :param may_edit: Whether a person caller may change the project.
    :param main_session: Whether an agent call came from the role's own session rather
        than a sub-agent acting for it; only that session updates the working state.
    :param branch_session_id: The branch an agent call came from: a side chat of the
        role's main session, which keeps its own copy of the working state.
    """

    project_id: str
    is_agent: bool
    identity_id: str | None
    may_edit: bool
    main_session: bool = True
    branch_session_id: str | None = None
    # The call came from the session itself, not a sub-agent acting for it.
    own_session: bool = True

    def working_state(self) -> str | None:
        """The working-state document this caller keeps: its branch's copy, or the role's."""
        if self.identity_id is None:
            return None
        if self.branch_session_id is not None:
            return branch_working_state_path(self.identity_id, self.branch_session_id)
        return working_state_path(self.identity_id)

    @property
    def actor(self) -> MemoryActor:
        return project_memory_actor(self.project_id)

    def writable_areas(self) -> list[str]:
        """The areas this caller may write, shared area first."""
        if self.is_agent:
            if self.identity_id is None:
                return []
            return [SHARED_AREA, identity_area(self.identity_id)]
        return [SHARED_AREA, IDENTITIES_AREA] if self.may_edit else []


def session_path(caller: ProjectMemoryCaller, path: str) -> str:
    """Where a role session's *path* lives: outside the layout, in the role's own area.

    A session holding a role writes its own notes by default, so ``/notes/x`` is
    ``/identities/<role>/notes/x``. Paths already in the shared area or under
    ``/identities/`` are left as they are, and so is every path for a caller without
    a role, which may only read. A relative path such as ``notes/x`` is read as
    ``/notes/x``.
    """
    if caller.identity_id is None or not caller.is_agent:
        return path
    if not path.startswith("/"):
        path = "/" + path
    if path_in_prefix(path, SHARED_AREA) or path_in_prefix(path, IDENTITIES_AREA):
        return path
    # A branch's own working state is its copy, so it never overwrites the role's.
    if path == f"/{WORKING_STATE}":
        return caller.working_state() or path
    return identity_area(caller.identity_id) + path


def _in_layout(path: str) -> bool:
    """Whether *path* is in the shared area or inside one role's area."""
    if path_in_prefix(path, SHARED_AREA):
        return True
    return path.startswith(IDENTITIES_AREA + "/") and path.count("/") >= 2


def require_project_memory_write(caller: ProjectMemoryCaller, path: str) -> None:
    """Refuse a write or delete *caller* may not make at *path*.

    :raises OmnigentError: ``INVALID_INPUT`` outside the layout, ``FORBIDDEN`` when
        the caller may not write there.
    """
    if not _in_layout(path):
        raise OmnigentError(
            f"Project memory paths start with {SHARED_AREA}/ or {IDENTITIES_AREA}/<role>/",
            code=ErrorCode.INVALID_INPUT,
        )
    if caller.is_agent and caller.identity_id is not None:
        if not caller.main_session and path == working_state_path(caller.identity_id):
            raise OmnigentError(
                "Only the role's own session updates its working state", code=ErrorCode.FORBIDDEN
            )
        # Likewise a branch's copy: its sub-agents read it but leave it to the branch.
        if (
            caller.branch_session_id is not None
            and not caller.own_session
            and path == branch_working_state_path(caller.identity_id, caller.branch_session_id)
        ):
            raise OmnigentError(
                "Only the branch itself updates its working state", code=ErrorCode.FORBIDDEN
            )
        branches = f"{identity_area(caller.identity_id)}/{BRANCHES}"
        own = (
            branch_area(caller.identity_id, caller.branch_session_id)
            if caller.branch_session_id
            else None
        )
        merges = f"{identity_area(caller.identity_id)}/{MERGES}"
        if caller.branch_session_id is not None and path_in_prefix(path, merges):
            raise OmnigentError(
                "Only the role's main session records merge decisions", code=ErrorCode.FORBIDDEN
            )
        if path_in_prefix(path, branches) and not (own and path_in_prefix(path, own)):
            raise OmnigentError(
                "A branch writes only its own copy under "
                f"{branches}/; the main session leaves branches alone",
                code=ErrorCode.FORBIDDEN,
            )
    areas = caller.writable_areas()
    if any(path_in_prefix(path, area) for area in areas):
        return
    if caller.is_agent and caller.identity_id is None:
        message = "Only a session holding one of the project's roles writes project memory"
    elif caller.is_agent:
        message = (
            f"A role writes only {SHARED_AREA}/ and its own area, "
            f"{identity_area(caller.identity_id or '')}/"
        )
    else:
        message = "You can read this project's memory but not change it"
    raise OmnigentError(message, code=ErrorCode.FORBIDDEN)
