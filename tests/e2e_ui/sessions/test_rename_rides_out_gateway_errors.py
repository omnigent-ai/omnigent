"""E2E: a rename rides out a short gateway outage and lands once, instead of rolling back.

During a pod rollout the platform's ingress can answer 502, 503 or 504, or drop the
connection, for a few seconds. A rename only sets the session's title, so sending it
again can't apply anything twice, and the web's ``replaces`` key keeps a late resend from
undoing a newer rename. With ``transient_write_retries`` on (it follows
``serving_capacity``, which this server names), the page sends the rename again on the
429 backoff until it lands, within the 60 s write budget.

Here the rename's ``PATCH`` gets the ingress's 502 page, or a reset connection, for 10 s
from its first try. Everything else is the real server; only those answers come from an
in-test fault. The rename should land once the fault lifts, exactly once, with no
"Couldn't rename" rollback.
"""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page, Route, expect

from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_cwd,
    compat_server_python,
    meets_min_server_version,
    server_executable,
    server_pythonpath,
)
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT, _TEST_AGENT_YAML
from tests.e2e_ui.sessions._sidebar_helpers import patch_session, sidebar_row

_TIMEOUT_MS = 30_000
_FAULT_S = 10.0
# The rename's budget is 60 s from the first failure; give the landing a little past it.
_LAND_WITHIN_S = 70.0
# First release whose server advertises transient_write_retries to the web.
_FLAG_MIN_SERVER_VERSION = "0.26.0"
_GATEWAY_PAGE = "<html><head><title>502 Bad Gateway</title></head><body>502</body></html>"


@pytest.fixture(scope="module")
def serving_capacity_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[str, str]]:
    """A server with ``OMNIGENT_FEATURES=serving_capacity``; yields its URL and an agent id."""
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _FLAG_MIN_SERVER_VERSION
    ):
        pytest.skip(f"transient write retries need a {_FLAG_MIN_SERVER_VERSION}+ server")
    server_tmp = tmp_path_factory.mktemp("serving_capacity_server")
    agent_yaml = server_tmp / "hello_world.yaml"
    agent_yaml.write_text(_TEST_AGENT_YAML)
    with isolated_local_server(
        server_tmp,
        env={
            "OMNIGENT_FEATURES": "serving_capacity",
            "OMNIGENT_WEB_UI_DIST": str(_BUILD_OUTPUT),
            "PYTHONPATH": server_pythonpath(_REPO_ROOT),
        },
        extra_args=["--agent", str(agent_yaml)],
        executable=server_executable(),
        cwd=compat_server_cwd(),
        health_timeout=180.0,
    ) as base_url:
        resp = httpx.get(f"{base_url}/v1/agents", params={"limit": 100}, timeout=30.0)
        resp.raise_for_status()
        agent_id = next(a["id"] for a in resp.json()["data"] if a["name"] == "hello_world")
        yield base_url, agent_id


def _fault_for(page: Page, url_glob: str, fault: str, seconds: float) -> dict[str, list[float]]:
    """Fail ``PATCH`` requests to ``url_glob`` with *fault* for ``seconds`` from the first.

    *fault* is ``"502"`` (the ingress's HTML error page) or ``"reset"`` (a dropped
    connection).

    :returns: When each faulted and each passed-through ``PATCH`` came, in seconds after
        the first.
    """
    seen: dict[str, list[float]] = {"faulted": [], "passed": []}
    started: list[float] = []

    def handle(route: Route) -> None:
        if route.request.method != "PATCH":
            route.continue_()
            return
        now = time.monotonic()
        if not started:
            started.append(now)
        at = round(now - started[0], 2)
        if now - started[0] >= seconds:
            seen["passed"].append(at)
            route.continue_()
            return
        seen["faulted"].append(at)
        if fault == "reset":
            route.abort("connectionreset")
        else:
            route.fulfill(status=502, headers={"Content-Type": "text/html"}, body=_GATEWAY_PAGE)

    page.route(url_glob, handle)
    return seen


def _row_text(page: Page, session_id: str) -> str:
    """The sidebar row's text for the session, or "" while it isn't rendered."""
    try:
        return sidebar_row(page, session_id).first.inner_text(timeout=2_000)
    except PlaywrightError:
        return ""


@pytest.mark.parametrize("fault", ["502", "reset"])
@pytest.mark.timeout(240)
def test_rename_lands_once_after_a_short_gateway_outage(
    page: Page, serving_capacity_server: tuple[str, str], fault: str
) -> None:
    """A rename under 10 s of 502s (or resets) lands once after they lift, with no rollback."""
    base_url, agent_id = serving_capacity_server
    tag = uuid4().hex[:6]
    old, new = f"before-outage-{tag}", f"renamed-in-outage-{tag}"
    created = httpx.post(
        f"{base_url}/v1/sessions",
        json={"agent_id": agent_id, "initial_items": [], "title": old},
        timeout=30.0,
    )
    created.raise_for_status()
    session_id = created.json()["id"]
    patch_session(base_url, session_id, title=old)

    seen = _fault_for(page, f"**/v1/sessions/{session_id}", fault, _FAULT_S)
    page.goto(f"{base_url}/c/{session_id}")
    row = sidebar_row(page, session_id).first
    expect(row).to_contain_text(old, timeout=_TIMEOUT_MS)

    page.get_by_role("button", name="Conversation actions").last.click()
    page.get_by_role("menuitem", name="Rename").first.click()
    title_box = page.locator("input:focus, textarea:focus").first
    title_box.fill(new)
    title_box.press("Enter")
    renamed_at = time.monotonic()

    def server_title() -> str | None:
        return httpx.get(f"{base_url}/v1/sessions/{session_id}", timeout=10.0).json().get("title")

    rollback = page.get_by_text("Couldn't rename", exact=False)
    rolled_back_at: float | None = None
    landed_at: float | None = None
    while time.monotonic() < renamed_at + _LAND_WITHIN_S:
        if rolled_back_at is None and rollback.count() > 0:
            rolled_back_at = round(time.monotonic() - renamed_at, 1)
        if landed_at is None and server_title() == new:
            landed_at = time.monotonic()
        # Past the landing, keep watching briefly for a duplicate resend or a late rollback.
        if landed_at is not None and time.monotonic() - landed_at > 5:
            break
        if rolled_back_at is not None and time.monotonic() - renamed_at > _FAULT_S + 15:
            break
        page.wait_for_timeout(250)

    # Positive evidence: the fault really refused the rename's first try.
    assert seen["faulted"], f"the {fault} fault never caught the rename"
    assert seen["faulted"][0] == 0.0

    failures: list[str] = []
    if landed_at is None:
        failures.append(
            f"the rename never landed after the {_FAULT_S:.0f} s {fault} outage lifted: the server's "
            f"title is {server_title()!r}; the page sent {len(seen['faulted'])} try(s) during "
            f"the outage at {seen['faulted']} s and {len(seen['passed'])} after it"
        )
    if len(seen["passed"]) > 1:
        failures.append(
            f"the rename went through {len(seen['passed'])} times after the outage, not once "
            f"(at {seen['passed']} s)"
        )
    if rolled_back_at is not None:
        failures.append(
            f"the rename rolled back: \"Couldn't rename\" showed {rolled_back_at} s after it"
        )
    final = _row_text(page, session_id)
    if new not in final:
        failures.append(f"the sidebar row doesn't show the new name: {final!r}")
    assert not failures, f"rename under a {fault} outage:\n" + "\n".join(failures)
