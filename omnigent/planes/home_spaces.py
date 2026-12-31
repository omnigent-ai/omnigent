"""Read-only Home configuration shared with the session plane."""

from collections.abc import Callable
from dataclasses import dataclass, field

from omnigent.entities import Conversation, Project
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_enabled,
    factory_settings,
    home_space_id_or_none,
)
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.space_store import NotFound, SpaceStore

# Written only by the server when a shared project's Lead creates its Home candidate.
HOME_SPACE_BUILD_PATH = "factory/home-build.json"


@dataclass
class HomeSpaceReads:
    """Rows shared by Home discovery and authorization within one viewer request."""

    label_keys: tuple[str, ...] = ()
    conversations: dict[str, Conversation | None] = field(default_factory=dict)
    projects: dict[str, Project | None] = field(default_factory=dict)
    project_editors: dict[str, bool] = field(default_factory=dict)

    def conversation(self, store: ConversationStore, session_id: str) -> Conversation | None:
        if session_id not in self.conversations:
            self.conversations[session_id] = store.get_conversation(
                session_id, label_keys=self.label_keys
            )
        return self.conversations[session_id]

    def project(self, project_id: str, load: Callable[[str], Project | None]) -> Project | None:
        if project_id not in self.projects:
            self.projects[project_id] = load(project_id)
        return self.projects[project_id]


def is_factory_lead_session(source: Conversation | None) -> bool:
    """Whether *source* is a project's top-level Factory Lead session."""
    return (
        source is not None
        and source.project_id is not None
        and source.parent_conversation_id is None
        and not source.side_chat_parent_id
        and source.labels.get(SIDE_CHAT_LABEL_KEY) != "1"
        and not source.labels.get(SIDE_CHAT_SOURCE_LABEL_KEY)
        and source.labels.get(PROJECT_IDENTITY_LABEL_KEY) == LEAD_IDENTITY_UUID
    )


def home_space_configuration(project: Project, identity_id: str | None) -> tuple[str | None, bool]:
    """Return the stored Home id and Lead identity match; callers still authorize the role."""
    home_id = home_space_id_or_none(factory_settings(project.config).get(HOME_SPACE_SETTING))
    return home_id, identity_id == LEAD_IDENTITY_UUID


def current_home_space_id(project: Project) -> str | None:
    """Return the project's current Home Space id, or None while Factory is off for it."""
    if not factory_enabled(project.config):
        return None
    return home_space_id_or_none(factory_settings(project.config).get(HOME_SPACE_SETTING))


def home_space_build_matches(
    store: SpaceStore, space_id: str, project_id: str, source_session_id: str
) -> bool:
    """Match the server-written candidate to its project and creating Lead session."""
    try:
        marker = store.space_files(space_id).read_json(HOME_SPACE_BUILD_PATH)
    except NotFound:
        return False
    return marker == {"project_id": project_id, "source_session_id": source_session_id}
