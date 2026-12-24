"""Archived sessions on the shared live server, seeded over the REST API for browser journeys."""

from __future__ import annotations

import contextlib

import httpx

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle


def project_id_for_name(base_url: str, name: str) -> str:
    """Reuse or create a real project row for browser fixture sessions."""
    projects = (
        httpx.get(f"{base_url}/v1/sessions/projects", timeout=10.0).raise_for_status().json()
    )
    existing = next((project["id"] for project in projects if project["name"] == name), None)
    if existing is not None:
        return existing
    return (
        httpx.post(f"{base_url}/v1/projects", json={"name": name}, timeout=10.0)
        .raise_for_status()
        .json()["id"]
    )


def seed_archived_session(base_url: str, *, title: str, project: str | None) -> str:
    """Create and archive a titled session in an optional project.

    :param base_url: The live server base URL.
    :param title: Unique title so the row is easy to spot among other tests'
        sessions on the shared server.
    :param project: Project name to file the session under, or ``None`` to
        leave it unfiled.
    :returns: The new session id.
    """
    create_resp = post_session_bundle(
        httpx.post, f"{base_url}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    create_resp.raise_for_status()
    session_id = create_resp.json()["session_id"]

    body: dict[str, object] = {"title": title, "archived": True}
    try:
        if project is not None:
            body["project_id"] = project_id_for_name(base_url, project)
        httpx.patch(
            f"{base_url}/v1/sessions/{session_id}",
            json=body,
            timeout=10.0,
        ).raise_for_status()
    except httpx.HTTPError:
        # The caller never gets the id, so it can't clean the session up itself.
        delete_sessions(base_url, [session_id])
        raise
    return session_id


def delete_sessions(base_url: str, session_ids: list[str]) -> None:
    """Best-effort cleanup so seeded sessions don't leak into other tests."""
    project_ids: set[str] = set()
    for session_id in session_ids:
        with contextlib.suppress(httpx.HTTPError):
            session = (
                httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0)
                .raise_for_status()
                .json()
            )
            if session.get("project_id"):
                project_ids.add(session["project_id"])
        with contextlib.suppress(httpx.HTTPError):
            httpx.delete(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).raise_for_status()
    for project_id in project_ids:
        with contextlib.suppress(httpx.HTTPError):
            project = (
                httpx.get(f"{base_url}/v1/projects/{project_id}", timeout=10.0)
                .raise_for_status()
                .json()
            )
            remaining = (
                httpx.get(
                    f"{base_url}/v1/sessions",
                    params={
                        "visibility": "mine",
                        "project": project["name"],
                        "include_archived": "true",
                        "limit": 1,
                    },
                    timeout=10.0,
                )
                .raise_for_status()
                .json()
            )
            if not remaining["data"]:
                httpx.delete(
                    f"{base_url}/v1/projects/{project_id}", timeout=10.0
                ).raise_for_status()
