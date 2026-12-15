"""E2E: a user's change refused while an operator sheds people's writes lands once the shed lifts.

During an incident an operator can shed whole traffic classes (``traffic_shed``) without a
restart. A shed request is answered with ``429``, a ``load_shed`` body and the server's default
``Retry-After``, before any route work. The page waits a refused change out for about a minute
from its first refusal, never sooner than each hint, then sends it again on its own.

So the default hint must leave room for a try after a shed of people's writes that lasts about
45 s: an operator who lifts it then should see users' changes go through with no second click and
no failure message. The server here is real and configured only with
``traffic_shed.override_file``, so the hint under test is the server's default.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import yaml
from playwright.sync_api import Page, Response, expect

from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_cwd,
    compat_server_python,
    meets_min_server_version,
    server_executable,
    server_pythonpath,
)
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT

# First release with traffic shedding and its per-class default hint.
_MIN_SERVER_VERSION = "0.26.0"
_TIMEOUT_MS = 30_000
# How long people's writes stay shed, counted from the rename's first refusal.
_SHED_S = 45.0
# The rename may wait about a minute from its first refusal; this leaves a little slack.
_LAND_BY_S = 75.0
_BROWSER = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)


@pytest.fixture(scope="module")
def shed_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, Path]]:
    """A server whose only shed setting is an override file; yields its URL and the file."""
    # Checked here, not only by the marker: an older pinned server would fail to start.
    pinned = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        pinned, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"server {pinned} predates traffic shedding ({_MIN_SERVER_VERSION})")
    root = tmp_path_factory.mktemp("shed_server")
    override = root / "shed"
    override.write_text("")
    config = root / "server.yaml"
    config.write_text(yaml.safe_dump({"traffic_shed": {"override_file": str(override)}}))
    with isolated_local_server(
        root / "server",
        env={
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        executable=server_executable(),
        cwd=compat_server_cwd(),
        extra_args=["--config", str(config)],
        health_timeout=180.0,
    ) as base_url:
        yield base_url, override
        override.write_text("")


def _run_until(page: Page, check: Callable[[], bool], timeout_s: float) -> bool:
    """Poll ``check`` while the page runs, so its response events keep arriving."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            return True
        page.wait_for_timeout(250)
    return check()


@pytest.mark.min_server_version(_MIN_SERVER_VERSION)
def test_shed_rename_lands_after_the_shed_lifts_with_the_default_hint(
    page: Page, shed_server: tuple[str, Path]
) -> None:
    """People's writes shed ~45 s, then unshed: a rename sent meanwhile lands on its own."""
    base_url, override = shed_server
    with httpx.Client(
        base_url=base_url, timeout=30.0, trust_env=False, headers={"User-Agent": _BROWSER}
    ) as client:
        agent_id = client.get("/v1/agents").raise_for_status().json()["data"][0]["id"]
        session_id = (
            client.post("/v1/sessions", json={"agent_id": agent_id})
            .raise_for_status()
            .json()["id"]
        )
        probe_id = (
            client.post("/v1/sessions", json={"agent_id": agent_id})
            .raise_for_status()
            .json()["id"]
        )

        page.goto(f"{base_url}/c/{session_id}")
        actions = page.get_by_role("button", name="Conversation actions").last
        expect(actions).to_be_visible(timeout=_TIMEOUT_MS)

        # Shed people's writes; the server checks the file at most once a second.
        override.write_text("interactive_write\n")
        deadline = time.monotonic() + 15
        while client.patch(f"/v1/sessions/{probe_id}", json={"title": "probe"}).status_code != 429:
            assert time.monotonic() < deadline, "the server never started shedding people's writes"
            time.sleep(0.25)

        new_title = f"renamed-during-shed-{uuid4().hex[:6]}"
        attempts: list[tuple[float, int, str | None]] = []

        def note_rename(response: Response) -> None:
            request = response.request
            if request.method == "PATCH" and new_title in (request.post_data or ""):
                attempts.append(
                    (time.monotonic(), response.status, response.headers.get("retry-after"))
                )

        page.on("response", note_rename)
        actions.click()
        page.get_by_role("menuitem", name="Rename").first.click()
        title_box = page.locator("input:focus, textarea:focus").first
        title_box.fill(new_title)
        title_box.press("Enter")

        assert _run_until(page, lambda: bool(attempts), timeout_s=15), "the rename was never sent"
        first = attempts[0][0]
        _run_until(page, lambda: False, timeout_s=max(0.0, first + _SHED_S - time.monotonic()))
        override.write_text("")
        lifted_at = time.monotonic() - first

        def server_title() -> str | None:
            return client.get(f"/v1/sessions/{session_id}").json().get("title")

        landed = _run_until(
            page,
            lambda: server_title() == new_title,
            timeout_s=max(0.0, first + _LAND_BY_S - time.monotonic()),
        )
        timeline = [(round(t - first, 1), status, hint) for t, status, hint in attempts]
        print(f"shed lifted at {lifted_at:.1f} s; rename attempts (s, status, hint): {timeline}")

        failures: list[str] = []
        if attempts[0][1] != 429:
            failures.append(f"the shed let the rename's first try through: {attempts[0][1]}")
        if not landed:
            failures.append(
                f"the new name never landed after the shed lifted at {lifted_at:.1f} s: "
                f"title is {server_title()!r}; rename attempts (s, status, Retry-After): "
                f"{timeline}"
            )
        if page.get_by_text(re.compile(r"Couldn.t rename", re.IGNORECASE)).count():
            failures.append("a rename failure message showed")
        assert not failures, "rename during a shed of people's writes:\n" + "\n".join(failures)
