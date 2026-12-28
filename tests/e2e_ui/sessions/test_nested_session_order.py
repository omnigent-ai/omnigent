"""Nested sessions reorder under their parent, by drag and by the parent's agent.

A parent session holds three nested sessions in a saved order. The owner drags
one onto a sibling and uses the row menu's Move up, and the order survives a
reload. The parent's agent orders the same nest by urgency
with ``sys_session_update``, and the open sidebar follows without a reload.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from tests._helpers.live_server import terminate_process
from tests.e2e_ui.conftest import (
    _create_bundled_session,
    _ensure_runner_online,
    _server_state,
    configure_mock_llm,
    set_fallback_mock_llm,
)
from tests.e2e_ui.sessions._sidebar_helpers import patch_session, sidebar_row

_REPLY = "Ordered the nested sessions by urgency."
_TURN_TIMEOUT_MS = 90_000
_LIVE_UPDATE_TIMEOUT_MS = 20_000
_HOLD_MS = 2_000 if os.environ.get("OMNIGENT_E2E_RECORD_DIR") else 0
_VIEWPORT = {"width": 1280, "height": 800}

_AGENT_YAML = """\
spec_version: 1
name: nest_orderer
prompt: |
  You coordinate the sessions nested under this one. Order them with
  sys_project_list and sys_session_update, then reply with one short sentence.

executor:
  model: {model}
  config:
    harness: openai-agents
"""


@dataclass(frozen=True)
class Nest:
    base_url: str
    parent_id: str
    model: str
    # Titles by session id, in creation order: the most urgent first.
    nested: dict[str, str]


@pytest.fixture
def nest(live_server: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Nest]:
    """An agent parent session with three nested sessions."""
    respawned = _ensure_runner_online(live_server, tmp_path_factory)
    runner_id = str(_server_state["runner_id"])
    uniq = uuid.uuid4().hex[:6]
    model = f"nest-orderer-{uniq}"
    session_ids: list[str] = []
    try:
        parent_id = _create_bundled_session(
            live_server, runner_id, _AGENT_YAML.format(model=model)
        )
        session_ids.append(parent_id)
        patch_session(live_server, parent_id, title=f"Release coordinator {uniq}")
        parent = httpx.get(f"{live_server}/v1/sessions/{parent_id}", timeout=10.0)
        parent.raise_for_status()
        nested = {}
        for label in ("Fix login outage", "Patch flaky deploy test", "Polish release notes"):
            created = httpx.post(
                f"{live_server}/v1/sessions",
                json={"agent_id": parent.json()["agent_id"], "sibling_source_id": parent_id},
                timeout=30.0,
            )
            assert created.status_code == 201, created.text
            nested_id = created.json()["id"]
            session_ids.append(nested_id)
            title = f"{label} {uniq}"
            patch_session(live_server, nested_id, title=title)
            nested[nested_id] = title
        yield Nest(base_url=live_server, parent_id=parent_id, model=model, nested=nested)
    finally:
        try:
            for session_id in reversed(session_ids):
                with contextlib.suppress(httpx.HTTPError):
                    httpx.delete(f"{live_server}/v1/sessions/{session_id}", timeout=10.0)
        finally:
            terminate_process(respawned)


def _shown_order(page: Page, journey: Nest) -> list[str]:
    ids = page.locator("li[data-sidebar-session-id]").evaluate_all(
        "rows => rows.map((row) => row.getAttribute('data-sidebar-session-id'))"
    )
    return [journey.nested.get(session_id, session_id) for session_id in ids]


def _expect_order(page: Page, journey: Nest, *ids: str) -> None:
    try:
        _wait_for_order(page, ids)
    except PlaywrightTimeoutError as timeout:
        raise AssertionError(f"sidebar shows {_shown_order(page, journey)}") from timeout


def _wait_for_order(page: Page, ids: tuple[str, ...]) -> None:
    page.wait_for_function(
        """(expected) => {
            const ids = [...document.querySelectorAll('li[data-sidebar-session-id]')]
                .map((row) => row.getAttribute('data-sidebar-session-id'))
                .filter((id) => expected.includes(id));
            return JSON.stringify(ids) === JSON.stringify(expected);
        }""",
        arg=list(ids),
        timeout=_LIVE_UPDATE_TIMEOUT_MS,
    )


def _saved_positions(journey: Nest) -> dict[str, int | None]:
    positions = {}
    for session_id in journey.nested:
        response = httpx.get(f"{journey.base_url}/v1/sessions/{session_id}", timeout=10.0)
        response.raise_for_status()
        positions[session_id] = (response.json().get("family") or {}).get("position")
    return positions


def _save_order(journey: Nest, *ids: str) -> None:
    """Start from a known order; unordered nested sessions follow the list's sort."""
    response = httpx.put(
        f"{journey.base_url}/v1/sessions/{journey.parent_id}/family/order",
        json={"session_ids": list(ids)},
        timeout=10.0,
    )
    response.raise_for_status()


def _row(page: Page, session_id: str) -> Locator:
    return sidebar_row(page, session_id).first


def _drag_onto(page: Page, source_id: str, target_id: str) -> None:
    """Press, move past dnd-kit's threshold onto the target, and release."""
    source = _row(page, source_id).bounding_box()
    target = _row(page, target_id).bounding_box()
    assert source and target
    page.mouse.move(source["x"] + 40, source["y"] + source["height"] / 2)
    page.mouse.down()
    page.mouse.move(target["x"] + 40, target["y"] + target["height"] / 2, steps=12)
    # The line passes the rows in between; release once it marks the target.
    expect(_row(page, target_id).get_by_test_id("session-order-insertion")).to_be_visible()
    page.wait_for_timeout(_HOLD_MS // 2)
    with page.expect_response(
        lambda response: (
            response.request.method == "PUT" and response.url.endswith("/family/order")
        )
    ) as saved:
        page.mouse.up()
    assert saved.value.ok, saved.value.status


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_owner_reorders_nested_sessions_by_drag_and_menu(
    request: pytest.FixtureRequest, nest: Nest
) -> None:
    urgent, flaky, notes = nest.nested
    _save_order(nest, notes, flaky, urgent)
    page: Page = request.getfixturevalue("page")
    page.goto(f"{nest.base_url}/c/{nest.parent_id}")
    _expect_order(page, nest, notes, flaky, urgent)
    page.wait_for_timeout(_HOLD_MS)

    _drag_onto(page, urgent, notes)
    _expect_order(page, nest, urgent, notes, flaky)
    page.wait_for_timeout(_HOLD_MS)

    page.reload()
    _expect_order(page, nest, urgent, notes, flaky)
    page.wait_for_timeout(_HOLD_MS)

    _row(page, flaky).get_by_role("link").first.click(button="right")
    move_up = page.get_by_test_id("move-session-up")
    expect(move_up).to_be_visible()
    page.wait_for_timeout(_HOLD_MS)
    move_up.click()
    _expect_order(page, nest, urgent, flaky, notes)
    page.wait_for_timeout(_HOLD_MS)
    assert _saved_positions(nest) == {urgent: 0, flaky: 1, notes: 2}


def _tool_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    call = {"call_id": f"call_{uuid.uuid4().hex[:8]}", "name": name}
    return {"tool_calls": [{**call, "arguments": json.dumps(arguments)}]}


@pytest.mark.timeout(300)
@pytest.mark.browser_context_args(viewport=_VIEWPORT, record_video_size=_VIEWPORT)
def test_parent_agent_orders_its_nested_sessions_by_urgency(
    request: pytest.FixtureRequest, mock_llm_server_url: str, nest: Nest
) -> None:
    urgent, flaky, notes = nest.nested
    configure_mock_llm(
        mock_llm_server_url,
        [
            _tool_call("sys_project_list", {}),
            _tool_call(
                "sys_session_update",
                {"session_id": nest.parent_id, "nested_order": [urgent, flaky, notes]},
            ),
        ],
        key=nest.model,
    )
    set_fallback_mock_llm(mock_llm_server_url, nest.model, _REPLY)
    _save_order(nest, notes, flaky, urgent)

    page: Page = request.getfixturevalue("page")
    page.goto(f"{nest.base_url}/c/{nest.parent_id}")
    _expect_order(page, nest, notes, flaky, urgent)
    page.wait_for_timeout(_HOLD_MS)

    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_visible(timeout=30_000)
    composer.fill("Order the nested sessions by urgency, most urgent first.")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.get_by_text(_REPLY, exact=True).first).to_be_visible(timeout=_TURN_TIMEOUT_MS)
    _expect_order(page, nest, urgent, flaky, notes)
    page.wait_for_timeout(_HOLD_MS)
    transcript = page.get_by_role("log")
    transcript.get_by_role("button", name=re.compile("^Worked for")).first.click()
    transcript.get_by_role("button", name="Called 2 tools").click()
    expect(transcript.get_by_role("button", name=re.compile("^Update session"))).to_be_visible()
    page.wait_for_timeout(_HOLD_MS * 2)
    assert _saved_positions(nest) == {urgent: 0, flaky: 1, notes: 2}
