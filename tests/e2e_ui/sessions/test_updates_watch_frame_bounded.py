"""A long sidebar keeps the updates socket's watch frame within the server's limits.

The server watches at most 500 sessions per socket and drops the rest, and a
deployment can cap a socket message's size (``sessions_updates.max_message_bytes``,
64 KiB as first rolled out). A tab that has loaded more than 500 sidebar sessions
must still ask for at most 500, so its watch frame stays small: listing every
loaded session grows the frame past 64 KiB at about 1,870 of them, and a capped
server then closes the socket, which reconnects and is closed again.

A dedicated server with 560 sessions; one tab loads the whole sidebar, page by page,
while the test reads every watch frame the page sends on the updates socket.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from playwright.sync_api import Page, WebSocket

from tests._helpers.compat import compat_server_cwd, server_executable, server_pythonpath
from tests._helpers.live_server import isolated_local_server
from tests.e2e_ui.conftest import _BUILD_OUTPUT, _REPO_ROOT, _TEST_AGENT_YAML

# The server's watch-set cap (`_SESSION_UPDATES_MAX_WATCHED`).
_SERVER_MAX_WATCHED = 500
_SESSIONS = 560
# The size cap the managed rollout starts with.
_FRAME_CAP_BYTES = 65_536


@pytest.fixture(scope="module")
def long_sidebar_server(
    built_spa: None, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[str]:
    """A dedicated server holding more sessions than one socket may watch."""
    server_tmp = tmp_path_factory.mktemp("long_sidebar_server")
    agent_yaml = server_tmp / "hello_world.yaml"
    agent_yaml.write_text(_TEST_AGENT_YAML)
    with isolated_local_server(
        server_tmp,
        env={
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

        def create(i: int) -> None:
            httpx.post(
                f"{base_url}/v1/sessions",
                json={"agent_id": agent_id, "initial_items": [], "title": f"long-{i:04d}"},
                timeout=30.0,
            ).raise_for_status()

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(create, range(_SESSIONS)))
        yield base_url


@pytest.mark.browser_context_args(viewport={"width": 1280, "height": 860})
@pytest.mark.timeout(600)
def test_long_sidebar_watches_at_most_the_server_cap(page: Page, long_sidebar_server: str) -> None:
    base_url = long_sidebar_server
    frames: list[tuple[int, int]] = []  # (session ids, bytes) of each watch frame sent
    list_pages: set[str] = set()  # cursor URLs of the list pages that finished loading

    def on_socket(ws: WebSocket) -> None:
        if "/v1/sessions/updates" not in ws.url:
            return

        def sent(payload: str | bytes) -> None:
            text = payload if isinstance(payload, str) else payload.decode()
            try:
                frame = json.loads(text)
            except ValueError:
                return
            if isinstance(frame, dict) and frame.get("type") == "watch":
                frames.append((len(frame.get("session_ids") or []), len(text.encode())))

        ws.on("framesent", sent)

    page.on("websocket", on_socket)
    page.on(
        "requestfinished",
        lambda r: (
            list_pages.add(r.url)
            if "/v1/sessions?" in r.url and ("cursor=" in r.url or "after=" in r.url)
            else None
        ),
    )
    page.goto(f"{base_url}/")
    page.get_by_text("long-0559").first.wait_for(timeout=60_000)

    # Load the whole sidebar as someone digging for an old session would: scroll,
    # then keep clicking "Load more" until it's gone.
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        page.mouse.move(150, 600)
        page.mouse.wheel(0, 6000)
        page.wait_for_timeout(400)
        more = page.get_by_role("button", name="Load more")
        if more.count() == 0:
            # The list is windowed, so its oldest row can stay unmounted; count pages instead.
            if 30 * (len(list_pages) + 1) >= _SESSIONS:
                break
            continue
        more.first.click()
        page.wait_for_timeout(400)
    # Let the last watch frame go out. A capped set stops changing once it's full, so no
    # later frame arrives to wait for.
    page.wait_for_timeout(3_000)  # custom-lint: disable=sleep-then-assert -- no frame to await

    loaded = 30 * (len(list_pages) + 1)
    widest = max(frames, default=(0, 0))
    print(
        f"\nsidebar pages loaded: {len(list_pages) + 1} (~{loaded} sessions); "
        f"watch frames sent: {len(frames)}; widest: {widest[0]} ids, {widest[1]} B"
    )
    assert loaded > _SERVER_MAX_WATCHED, f"the sidebar loaded only ~{loaded} sessions"
    assert frames, "no watch frame was sent on the updates socket"
    assert widest[0] <= _SERVER_MAX_WATCHED, (
        f"a watch frame listed {widest[0]} sessions, past the server's {_SERVER_MAX_WATCHED}"
    )
    assert max(size for _, size in frames) < _FRAME_CAP_BYTES
