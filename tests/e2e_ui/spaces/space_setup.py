"""Shared setup for the spaces browser tests: a published space shown beside a session."""

from __future__ import annotations

import httpx
from playwright.sync_api import Locator, Page

from tests._helpers.session import post_session_bundle
from tests.e2e_ui.conftest import _build_hello_world_bundle

STORY = "Quarterly signups climbed sharply after the spring launch."
PAGE_HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Probe</title></head>'
    f'<body><h1>Probe</h1><p id="story">{STORY}</p></body></html>'
)


def session(base: str) -> str:
    resp = post_session_bundle(
        httpx.post, f"{base}/v1/sessions", _build_hello_world_bundle(), timeout=30.0
    )
    resp.raise_for_status()
    return resp.json()["session_id"]


def published_space(base: str, name: str) -> str:
    """A published space with no session linked to it yet."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={"html": PAGE_HTML, "sdk_version": 1, "capabilities": [], "collections": {}},
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    return space_id


def space_with_session(base: str, name: str) -> tuple[str, str]:
    """A published space, shown beside a new session, which is its space session."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={"html": PAGE_HTML, "sdk_version": 1, "capabilities": [], "collections": {}},
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    session_id = session(base)
    linked = httpx.put(
        f"{base}/v1/spaces/{space_id}/sessions/{session_id}",
        json={"linked": True},
        timeout=10.0,
    )
    linked.raise_for_status()
    return space_id, session_id


def shown_in(base: str, session_id: str) -> list[str]:
    """The ids of the spaces shown in a session's side panel."""
    resp = httpx.get(f"{base}/v1/spaces/sessions/{session_id}", timeout=10.0)
    resp.raise_for_status()
    return [item["id"] for item in resp.json()["items"]]


def story(page: Page) -> Locator:
    """The space's own text, in the nested frames a space's page is drawn in."""
    return page.frame_locator("iframe[sandbox]").frame_locator("iframe[sandbox]").locator("#story")
