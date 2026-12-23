"""Read-only Home configuration shared with the session plane."""

from omnigent.entities import Project
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_enabled,
    factory_settings,
    home_space_id_or_none,
)
from omnigent.stores.space_store import NotFound, SpaceStore

# Written only by the server when a shared project's Lead creates its Home candidate.
HOME_SPACE_BUILD_PATH = "factory/home-build.json"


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
