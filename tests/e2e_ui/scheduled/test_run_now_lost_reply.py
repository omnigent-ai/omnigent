"""UI journey: Run now whose reply is lost records one run, not one per browser resend.

When a connection drops after the server took a POST but before its reply reaches the
browser, Chromium re-sends the request on its own (the app never sees the failure). A
Run now without a key of its own then recorded a run per copy. Here a TCP proxy in front
of the server forwards the first Run now and drops the connection when the reply starts,
so the server records the run and the browser re-sends the request.
"""

from __future__ import annotations

import asyncio
import re
import threading
from collections.abc import Iterator

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from tests.e2e_ui.scheduled.test_scheduled_tasks_page import (
    _create_task,
    _open_automations_page,
    _row_by_name,
)

_RUN_NOW_REQUEST = re.compile(rb"POST /v1/scheduled-tasks/[^/ ]+/run HTTP/")


class _LosesFirstRunNowReply:
    """A TCP proxy to the server that loses the reply to the first Run now request.

    Bytes pass through untouched otherwise, so the browser keeps its connections alive
    as it would with the server. The first ``POST /v1/scheduled-tasks/{id}/run`` still
    reaches the server; its connection is closed when the reply starts, before any of it
    reaches the browser.
    """

    def __init__(self, upstream: str) -> None:
        port = httpx.URL(upstream).port
        assert port is not None
        self._upstream_port = port
        self.run_now_requests = 0
        self.lost_replies = 0
        self._lose_next = True
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._thread.start()
        self._server = asyncio.run_coroutine_threadsafe(
            asyncio.start_server(self._relay, "127.0.0.1", 0), self._loop
        ).result(timeout=10)
        self.url = f"http://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    def close(self) -> None:
        asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop).result(timeout=10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=10)
        self._loop.close()

    async def _shutdown(self) -> None:
        """Stop listening and end the connections the browser still holds open."""
        self._server.close()
        relays = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in relays:
            task.cancel()
        await asyncio.gather(*relays, return_exceptions=True)

    async def _relay(
        self, client_in: asyncio.StreamReader, client_out: asyncio.StreamWriter
    ) -> None:
        server_in, server_out = await asyncio.open_connection("127.0.0.1", self._upstream_port)
        losing = False

        async def to_server() -> None:
            nonlocal losing
            try:
                while data := await client_in.read(65536):
                    if _RUN_NOW_REQUEST.match(data):
                        self.run_now_requests += 1
                        if self._lose_next:
                            self._lose_next, losing = False, True
                    server_out.write(data)
                    await server_out.drain()
            except OSError:
                pass
            finally:
                server_out.close()

        async def to_client() -> None:
            try:
                while data := await server_in.read(65536):
                    if losing:
                        self.lost_replies += 1
                        client_out.transport.abort()
                        return
                    client_out.write(data)
                    await client_out.drain()
            except OSError:
                pass
            finally:
                client_out.close()

        await asyncio.gather(to_server(), to_client())


@pytest.fixture
def lossy_proxy(automations_v2_server: str) -> Iterator[_LosesFirstRunNowReply]:
    proxy = _LosesFirstRunNowReply(automations_v2_server)
    try:
        yield proxy
    finally:
        proxy.close()


def _run_ids(base_url: str, task_id: str) -> list[str]:
    response = httpx.get(f"{base_url}/v1/scheduled-tasks/{task_id}/runs", timeout=10.0)
    response.raise_for_status()
    return [run["id"] for run in response.json()["runs"]]


def test_run_now_with_a_lost_reply_records_one_run(
    page: Page, automations_v2_server: str, lossy_proxy: _LosesFirstRunNowReply
) -> None:
    """The browser's resend of a Run now whose reply was lost doesn't record a second run."""
    page.set_viewport_size({"width": 1280, "height": 900})
    task_name = "Run now lost reply"
    task_id = _create_task(
        automations_v2_server,
        builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        task_name,
        "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    )

    # The page loads through the proxy, so Run now goes out on a kept-alive connection.
    _open_automations_page(page, lossy_proxy.url)
    row = _row_by_name(page, task_name)
    expect(row).to_be_visible(timeout=30_000)
    row.get_by_test_id("task-row-open").click()
    page.wait_for_url(f"**/tasks/{task_id}", timeout=15_000)
    expect(page.get_by_test_id("task-detail-runs-empty")).to_be_visible(timeout=30_000)

    with page.expect_response(
        lambda r: r.request.method == "POST" and r.url.endswith(f"/{task_id}/run"),
        timeout=30_000,
    ) as answered:
        page.get_by_test_id("task-detail-run-now").click()

    # The server took the request, its reply was lost, and the browser sent it again;
    # the app only sees the reply to the copy.
    assert answered.value.status == 202
    answered_run_id = answered.value.json()["run_id"]
    assert lossy_proxy.lost_replies == 1
    assert lossy_proxy.run_now_requests == 2
    run_ids = _run_ids(automations_v2_server, task_id)
    # The run history lists what the server recorded.
    page.reload()
    runs = page.get_by_test_id("task-detail-runs").get_by_test_id("task-detail-run")
    expect(runs).to_have_count(len(run_ids), timeout=30_000)
    assert run_ids == [answered_run_id]
