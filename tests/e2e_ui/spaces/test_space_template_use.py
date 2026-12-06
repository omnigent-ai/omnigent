"""E2E: a published template's link makes the viewer's own space, named and without sample data.

The template is set up through the API: a space switched to template mode, with one page and one
sample record, then published. The viewer opens its link, names the new space, turns off sample
data and leaves the session unstarted. The new space keeps the name and has no records, and the
page opens. No LLM or host runs.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT
from tests.e2e_ui.spaces.space_setup import PAGE_HTML

_UI_MS = 20_000
_SAMPLE_LESSON = {"id": "lesson-1", "value": {"title": "Sample lesson"}}
# The template routes refuse a server whose permission store keeps no space grants, which every
# store OSS ships, owners included. This server's store is told it keeps them. No grant is made,
# so only the owner's own template is used, which needs none.
_GRANT_STORE_BOOTSTRAP = (
    "from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore\n"
    "SqlAlchemyPermissionStore.supports_space_grants = property(lambda self: True)\n"
    "from omnigent.cli import main\n\nmain()\n"
)


@pytest.fixture(scope="module")
def template_server(built_spa: None, tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """A server with spaces on and template routes open to the owner; yields its URL."""
    with isolated_local_server(
        tmp_path_factory.mktemp("template_server"),
        bootstrap=_GRANT_STORE_BOOTSTRAP,
        env={
            "OMNIGENT_FEATURES": "spaces",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        yield base_url


def _template(base: str, name: str) -> tuple[str, str]:
    """A published template with one sample lesson; returns its space ID and template ID."""
    space = httpx.post(f"{base}/v1/spaces", json={"name": name}, timeout=10.0)
    space.raise_for_status()
    space_id = str(space.json()["id"])
    mode = httpx.put(
        f"{base}/v1/spaces/{space_id}/share-mode", json={"mode": "template"}, timeout=10.0
    )
    mode.raise_for_status()
    revision = httpx.post(
        f"{base}/v1/spaces/{space_id}/revisions",
        json={
            "html": PAGE_HTML,
            "sdk_version": 1,
            "capabilities": ["data.read"],
            "collections": {"lessons": {"type": "object"}},
            "collection_defaults": {"lessons": [_SAMPLE_LESSON]},
        },
        timeout=15.0,
    )
    revision.raise_for_status()
    published = httpx.post(
        f"{base}/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        timeout=15.0,
    )
    published.raise_for_status()
    template_id = str(published.json()["template_id"])
    return space_id, template_id


def _spaces(base: str) -> list[dict]:
    resp = httpx.get(f"{base}/v1/spaces", timeout=10.0)
    resp.raise_for_status()
    return resp.json()["items"]


def _space(base: str, space_id: str) -> dict:
    resp = httpx.get(f"{base}/v1/spaces/{space_id}", timeout=10.0)
    resp.raise_for_status()
    return resp.json()


def _lesson_count(base: str, space_id: str) -> int:
    """How many lessons the space's published page holds, read through its data bridge."""
    space = _space(base, space_id)
    resp = httpx.post(
        f"{base}/v1/spaces/{space_id}/rpc",
        json={
            "protocol": 1,
            "request_id": "template-use-probe",
            "revision_id": space["published_revision"],
            "method": "data.v1.list",
            "params": {"collection": "lessons"},
        },
        timeout=10.0,
    )
    resp.raise_for_status()
    return len(resp.json()["result"]["items"])


def test_a_template_link_makes_a_named_space_without_sample_data(
    page: Page, template_server: str
) -> None:
    base = template_server
    template_name = f"Course {time.time_ns() % 1_000_000}"
    made_name = f"My {template_name}"
    _, template_id = _template(base, template_name)

    page.goto(f"{base}/space/template/{template_id}", wait_until="load")
    name = page.get_by_role("textbox", name="Name")
    expect(name).to_have_value(template_name, timeout=_UI_MS)
    name.fill(made_name)
    page.get_by_role("checkbox", name="Start with sample data").click()
    page.get_by_role("checkbox", name="Start the space’s session now").click()
    page.get_by_role("button", name="Use this template").click()

    # Without the session, the viewer lands on the Spaces list, where the new space waits.
    expect(page).to_have_url(re.compile(r"/space$"), timeout=_UI_MS)
    [made] = [item for item in _spaces(base) if item["name"] == made_name]
    assert made["permissions"]["publish"] is True
    assert _lesson_count(base, made["id"]) == 0, "the new space started with sample data"
