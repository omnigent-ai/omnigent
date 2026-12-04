"""Web paths of a project's pages, by project ID so same-named projects never collide."""

from __future__ import annotations


def project_web_path(project_id: str) -> str:
    """The project's board, e.g. ``/projects/0f3c…``."""
    return f"/projects/{project_id}"


def ticket_web_path(project_id: str, ticket_id: str) -> str:
    """The project's board with *ticket_id* open in its side panel."""
    return f"{project_web_path(project_id)}?ticket={ticket_id}"
