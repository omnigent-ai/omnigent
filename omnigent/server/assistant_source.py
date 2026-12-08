"""Where Otto's request verifiably comes from, and the projects Otto may use.

Otto is its owner's assistant session: unfiled, labelled ``omnigent.assistant`` by the
server, and bound through ``assistant_profiles``. Such a request reaches any project its
owner can reach, at the owner's own level there, which each route's gate applies. Only the
owner's own projects let Otto start the Lead or turn Factory on; every other in-person gate
refuses Otto as it refuses any agent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.requests import HTTPConnection

from omnigent.entities import Project
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.assistant_sessions import assistant_owner_id, assistant_sessions
from omnigent.server.auth import RESERVED_USER_LOCAL, AuthProvider
from omnigent.server.routes._agent_origin import resolve_agent_origin
from omnigent.stores.conversation_store import ASSISTANT_LABEL_KEY
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

if TYPE_CHECKING:
    from omnigent.stores.project_store import ProjectStore


def assistant_source(connection: HTTPConnection) -> str | None:
    """The owner whose Otto this request verifiably comes from, or ``None``.

    Only the source-session header counts; a token-only call never does. The named
    session must be the caller's, bound to the request's runner, and the owner's
    current Otto (``owner_of`` without ``include_former``). A label alone, a former
    session or someone else's Otto gives ``None``, and so does any missing store.
    """
    if ORCHESTRATION_SOURCE_HEADER not in connection.headers:
        return None
    state = connection.app.state
    conversations = getattr(state, "conversation_store", None)
    auth_provider = getattr(state, "auth_provider", None)
    caller = _caller(connection, auth_provider)
    source_id = normalize_uuid((connection.headers.get(ORCHESTRATION_SOURCE_HEADER) or "").strip())
    if conversations is None or caller is None or not source_id:
        return None
    try:
        uuid_to_bytes(source_id)
    except InvalidUuidError:
        return None  # A malformed session id names no session the store can look up.
    # Only a labelled session can be Otto, so ordinary agents skip the origin check. The
    # label only gates that check; the owner still comes from the profile below.
    labelled = conversations.get_conversation(source_id, label_keys=(ASSISTANT_LABEL_KEY,))
    if labelled is None or not (labelled.labels or {}).get(ASSISTANT_LABEL_KEY):
        return None
    origin = resolve_agent_origin(
        connection,
        owner=caller,
        auth_provider=auth_provider,
        conversation_store=conversations,
        permission_store=getattr(state, "permission_store", None),
    )
    if origin.missing is not None or origin.overflow or len(origin.session_ids) != 1:
        return None
    (session_id,) = origin.session_ids
    owner = assistant_sessions(connection.app).owner_of(session_id)
    # Otto's owner is canonical; compare it with the caller's canonical form.
    if owner is None or owner != assistant_owner_id(auth_provider, caller):
        return None
    return owner


def assistant_may_use_project(connection: HTTPConnection, project_id: str) -> bool:
    """Whether the verified Otto request may use *project_id*: only a project its owner owns."""
    owner = assistant_source(connection)
    state = connection.app.state
    projects = getattr(state, "project_store", None)
    auth_provider = getattr(state, "auth_provider", None)
    return owner is not None and project_owner(projects, project_id, auth_provider) == owner


def assistant_reaches_project(connection: HTTPConnection, project_id: str) -> bool:
    """Whether the verified Otto request may work in *project_id*: one its owner can see.

    The route's own gate then applies the owner's level, so a read-only share stays read-only.
    """
    if assistant_source(connection) is None:
        return False
    state = connection.app.state
    projects = getattr(state, "project_store", None)
    caller = _caller(connection, getattr(state, "auth_provider", None))
    if projects is None or not project_id:
        return False
    return projects.get(normalize_uuid(project_id), user_id=caller) is not None


def project_owner(
    projects: ProjectStore | None, project_id: str | None, auth_provider: AuthProvider | None
) -> str | None:
    """The canonical owner of *project_id*, whoever asks, or ``None`` when there is none."""
    if projects is None or not project_id:
        return None
    key = normalize_uuid(project_id)
    project = projects.get_for_access([key]).get(key)
    return None if project is None else owner_of_project(project, auth_provider)


def owner_of_project(project: Project, auth_provider: AuthProvider | None) -> str:
    """Who owns *project*, in the canonical form Otto's owner uses. With sign-in off a
    project has no owner: the local person does."""
    return assistant_owner_id(auth_provider, project.user_id)


def _caller(connection: HTTPConnection, auth_provider: AuthProvider | None) -> str | None:
    """The person the request is for, or the local owner when sign-in is off."""
    if auth_provider is None:
        return RESERVED_USER_LOCAL
    if "agent_scope_owner" in connection.scope:
        return connection.scope["agent_scope_owner"]
    return auth_provider.get_user_id(connection)
