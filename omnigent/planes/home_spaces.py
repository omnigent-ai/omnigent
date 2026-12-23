"""Read-only Home configuration shared with the session plane."""

from omnigent.entities import Project
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import (
    HOME_SPACE_SETTING,
    factory_settings,
    home_space_id_or_none,
)


def home_space_configuration(project: Project, identity_id: str | None) -> tuple[str | None, bool]:
    """Return the stored Home id and Lead identity match; callers still authorize the role."""
    home_id = home_space_id_or_none(factory_settings(project.config).get(HOME_SPACE_SETTING))
    return home_id, identity_id == LEAD_IDENTITY_UUID
