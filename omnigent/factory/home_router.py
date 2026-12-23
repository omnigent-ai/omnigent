"""Which session a project's Home space sends its actions to.

The Home tab shows one Space for a Factory project. When the project's owner links that
Space as the Home space, the Space's actions go to the project's router session (the Lead
unless the owner picked another role), instead of the owner's own space session.
"""

from __future__ import annotations

from dataclasses import dataclass

from omnigent.entities import Conversation, Project
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_enabled,
    factory_settings,
    home_space_id_or_none,
)
from omnigent.factory.runtime import LIVE_IDENTITY_LABEL_KEYS, FactoryRuntime
from omnigent.factory.ticket_store import parse_id
from omnigent.planes.home_spaces import HomeSpaceReads
from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

HOME_ROUTER_LABEL_KEYS = (
    *LIVE_IDENTITY_LABEL_KEYS,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    TURN_LEVEL_CAP_LABEL,
    FORWARDED_INPUT_CAP_LABEL,
)


@dataclass(frozen=True)
class HomeRouter:
    """A project's live router session, and the project's input check this lookup made.

    ``project_input_checked`` is True when no project shares allow other editors. Only
    then can an unrelated space-session registration reuse that project privacy check.
    """

    conversation: Conversation
    project_input_checked: bool = True


def home_space_router_session(
    factory: FactoryRuntime,
    project_id: str,
    space_id: str,
    viewer_id: str,
    *,
    conversation: Conversation | None = None,
    reads: HomeSpaceReads | None = None,
) -> HomeRouter | None:
    """Return the eligible Home project's live router, or ``None`` when refused.

    Reads run in the order they're needed, each once: the flag (no query), the project row
    (without the implicit gate refresh), its settings, its grants, then the router, whose
    lookup also reads the Lead. The caller still checks the session may take the Space's
    actions before it registers it.
    """
    if not factory.enabled_for(viewer_id) or parse_id(project_id) is None:
        return None

    def load_project(identifier: str) -> Project | None:
        return factory.project(identifier, refresh_gate=False)

    project = (
        load_project(project_id) if reads is None else reads.project(project_id, load_project)
    )
    if project is None or project.user_id != viewer_id or not factory_enabled(project.config):
        return None
    settings = factory_settings(project.config)
    if home_space_id_or_none(settings.get(HOME_SPACE_SETTING)) != space_id:
        return None
    if reads is not None and project.id in reads.project_editors:
        shared = reads.project_editors[project.id]
    else:
        shared = factory.project_has_other_editors(project)
        if reads is not None:
            reads.project_editors[project.id] = shared
    # A missing Lead makes the router lookup return None, so no separate Lead check is needed.
    router = factory.live_router_session(
        project,
        conversation=conversation,
        label_keys=HOME_ROUTER_LABEL_KEYS if reads is None else reads.label_keys,
    )
    if router is not None and reads is not None:
        reads.conversations[router.id] = router
    return HomeRouter(router, project_input_checked=not shared) if router is not None else None
