"""A Factory Team badge clears on the answer itself, while the updates stream is held back."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests._helpers.session import post_session_bundle
from tests.e2e_ui.approvals.test_answered_prompt_tag_hold import (
    _APPROVAL_CARD,
    _PROMPT_TIMEOUT_MS,
    _RESOLVE_URL,
    _assert_parked_prompt_finished,
    _HeldUpdates,
    _park_prompt,
    _pending_card,
)
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT, _build_hello_world_bundle

# Screenshots and click-to-clear timings go here, outside the repository.
_EVIDENCE_DIR_ENV = "FACTORY_ANSWER_ACK_EVIDENCE_DIR"
# The answer's own refresh must clear the rail dot inside this window; the rescan is 4 s.
_CLEAR_WITHIN_MS = 2_000
_NEEDS_RESPONSE = re.compile(r"Needs response")
_AWAITING_BADGE = '[data-testid="session-state-badge"][data-state="awaiting"]'


@pytest.fixture(scope="module")
def factory_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, str]]:
    """Run a separate Factory-enabled server with an isolated database."""
    root = tmp_path_factory.mktemp("factory_answer_ack_server")
    with isolated_local_server(
        root,
        env={
            "OMNIGENT_FEATURES": "factory,project_kanban",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180,
    ) as base_url:
        yield base_url, f"sqlite:///{root / 'chat.db'}"


def _evidence_dir() -> Path | None:
    raw = os.environ.get(_EVIDENCE_DIR_ENV)
    if not raw:
        return None
    path = Path(raw)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _save(page: Page, name: str) -> None:
    directory = _evidence_dir()
    if directory is not None:
        page.screenshot(path=directory / name)


def _record_timing(label: str, started: float) -> None:
    """Append the click-to-clear time; an upper bound, since it ends at Playwright's poll."""
    directory = _evidence_dir()
    if directory is None:
        return
    elapsed_ms = round((time.monotonic() - started) * 1000)
    with (directory / "timing.jsonl").open("a") as handle:
        handle.write(json.dumps({"label": label, "click_to_clear_ms": elapsed_ms}) + "\n")


def _bound_designer(base_url: str, db_uri: str) -> tuple[str, str, str]:
    """A Factory project whose Designer role is bound to a new session: name, project, session."""
    name = f"factory-{uuid.uuid4().hex[:6]}"
    project = httpx.post(
        f"{base_url}/v1/projects",
        json={"name": name, "config": {"host_type": "managed"}},
        timeout=30,
    )
    project.raise_for_status()
    project_id = project.json()["id"]
    httpx.put(
        f"{base_url}/v1/projects/{project_id}/factory", json={"enabled": True}, timeout=30
    ).raise_for_status()
    identity = httpx.post(
        f"{base_url}/v1/projects/{project_id}/identities",
        json={"name": "Designer", "instructions": "Design changes."},
        timeout=60,
    )
    identity.raise_for_status()
    identity_id = identity.json()["id"]
    created = post_session_bundle(
        httpx.post, f"{base_url}/v1/sessions", _build_hello_world_bundle(), timeout=30
    )
    created.raise_for_status()
    session_id = created.json()["session_id"]
    httpx.patch(
        f"{base_url}/v1/sessions/{session_id}",
        json={"project_id": project_id},
        timeout=30,
    ).raise_for_status()
    # The role label and binding are server-owned, not writable through session PATCH.
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    )
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, identity_id, session_id
    )
    return name, project_id, session_id


def _open_team_with_awaiting_designer(
    page: Page, base_url: str, name: str, project_id: str, session_id: str, prompts: int
) -> tuple[Locator, Locator, Locator, list]:
    """Open the Team tab, park *prompts* gated calls; returns the panel, member, badge, prompts."""
    page.goto(f"{base_url}/projects/{name}?projectId={project_id}&tool=team")
    team = page.get_by_role("tabpanel", name="Team")
    member = team.get_by_role("link", name="Designer")
    expect(member).to_be_visible(timeout=60_000)
    parked = [_park_prompt(base_url, session_id) for _ in range(prompts)]
    badge = member.locator(_AWAITING_BADGE)
    expect(badge).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
    # The Team tab's name carries the rail dot, and stays visible when the panel closes.
    expect(page.get_by_role("tab", name=re.compile(r"^Team"))).to_have_accessible_name(
        _NEEDS_RESPONSE, timeout=_PROMPT_TIMEOUT_MS
    )
    return team, member, badge, parked


def _approve_first_pending(page: Page) -> float:
    """Approve the first pending card; returns the time the click started."""
    with page.expect_response(_RESOLVE_URL) as resolved:
        started = time.monotonic()
        _pending_card(page).get_by_role("button", name="Approve", exact=True).click()
    assert resolved.value.ok, f"the answer returned HTTP {resolved.value.status}"
    return started


@pytest.mark.browser_context_args(viewport={"width": 1600, "height": 1000})
@pytest.mark.timeout(180)
def test_team_rail_and_member_clear_on_the_answer_while_updates_are_held(
    page: Page, factory_server: tuple[str, str]
) -> None:
    base_url, db_uri = factory_server
    name, project_id, session_id = _bound_designer(base_url, db_uri)
    updates = _HeldUpdates(page)
    team, member, badge, [(answered, outcome)] = _open_team_with_awaiting_designer(
        page, base_url, name, project_id, session_id, prompts=1
    )
    _save(page, "before.png")
    team_tab = page.get_by_role("tab", name=re.compile(r"^Team"))

    # Nothing from the updates stream reaches the page from here on.
    updates.hold()
    try:
        member.click()
        expect(_pending_card(page)).to_be_visible(timeout=_PROMPT_TIMEOUT_MS)
        started = _approve_first_pending(page)
        expect(team_tab).not_to_have_accessible_name(_NEEDS_RESPONSE, timeout=_CLEAR_WITHIN_MS)
        _record_timing("rail dot, one prompt answered", started)
        _save(page, "after.png")

        # The member row itself, once its panel is shown again.
        team_tab.click()
        expect(team).to_be_visible()
        expect(badge).to_have_count(0, timeout=_CLEAR_WITHIN_MS)
    except AssertionError:
        _save(page, "after-failed.png")
        raise
    finally:
        updates.release()
    _assert_parked_prompt_finished(answered, outcome)


@pytest.mark.browser_context_args(viewport={"width": 1600, "height": 1000})
@pytest.mark.timeout(180)
def test_team_rail_stays_while_a_second_prompt_on_the_session_is_pending(
    page: Page, factory_server: tuple[str, str]
) -> None:
    base_url, db_uri = factory_server
    name, project_id, session_id = _bound_designer(base_url, db_uri)
    updates = _HeldUpdates(page)
    _team, member, _badge, parked = _open_team_with_awaiting_designer(
        page, base_url, name, project_id, session_id, prompts=2
    )
    team_tab = page.get_by_role("tab", name=re.compile(r"^Team"))
    updates.hold()
    try:
        member.click()
        expect(page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')).to_have_count(
            2, timeout=_PROMPT_TIMEOUT_MS
        )
        _approve_first_pending(page)
        expect(page.locator(f'{_APPROVAL_CARD}[data-state="pending"]')).to_have_count(
            1, timeout=_PROMPT_TIMEOUT_MS
        )
        # The second prompt is still parked, so the session must keep its rail dot.
        page.wait_for_timeout(3_000)
        expect(team_tab).to_have_accessible_name(_NEEDS_RESPONSE)
        _save(page, "two-prompts-after-first.png")

        started = _approve_first_pending(page)
        expect(team_tab).not_to_have_accessible_name(_NEEDS_RESPONSE, timeout=_CLEAR_WITHIN_MS)
        _record_timing("rail dot, second of two prompts answered", started)
        _save(page, "two-prompts-after-second.png")
    finally:
        updates.release()
    for answered, outcome in parked:
        _assert_parked_prompt_finished(answered, outcome)
