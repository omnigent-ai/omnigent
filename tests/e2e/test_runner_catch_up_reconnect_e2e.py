"""Count accepted inputs replayed by reconnect recovery without changing recovery."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
from pathlib import Path

import httpx
import pytest

from omnigent.runner._entry import _RUNNER_VERSION, _on_tunnel_reconnect, create_app
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.runner.transports.ws_tunnel.serve import serve_tunnel
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.live_server import isolated_process_env
from tests._helpers.polling import poll_until, poll_until_async
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    get_mock_requests,
    poll_session_until_terminal,
    send_user_message_to_session,
)
from tests.e2e.resilience.lab.events import EventLog
from tests.e2e.resilience.lab.proxy import FaultProxy, LoopThread, host_link


class _HeldRelay:
    """Hold outbound SSE bytes at the tunnel boundary while the real runner finishes."""

    def __init__(self, app):
        self.app = app
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].endswith("/stream"):
            return await self.app(scope, receive, send)

        async def held_send(message):
            if message["type"] == "http.response.body" and not self.release.is_set():
                self.blocked.set()
                await self.release.wait()
            await send(message)

        return await self.app(scope, receive, held_send)


@pytest.mark.asyncio
@pytest.mark.timeout(180)
async def test_reconnect_logs_but_still_replays_an_accepted_input(
    tmp_path: Path,
    isolated_mock_llm_server_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A real blip is the only way to measure duplicate recovery while proving it still runs.
    mock = isolated_mock_llm_server_url
    model = "reconnect-guard-model"
    configure_mock_llm(mock, [{"text": "RECONNECT_ACK"} for _ in range(4)], key=model)
    bundle = bundle_files(
        {
            "agent.yaml": json.dumps(
                {
                    "name": "reconnect-guard",
                    "prompt": "Return the configured answer.",
                    "executor": {
                        "harness": "openai-agents",
                        "model": model,
                        "auth": {
                            "type": "api_key",
                            "api_key": "mock-key",
                            "base_url": f"{mock}/v1",
                        },
                    },
                }
            ).encode()
        }
    )
    cleanup = {"OMNIGENT_RUNNER_HOST_OWNS_GLOBAL_CLEANUP": "1"}
    token = secrets.token_urlsafe(24)
    with server_runner(tmp_path / "stack", server_env=cleanup, binding_token=token) as stack:
        loop = LoopThread("catchup-fault")
        loop.start()
        proxy = FaultProxy(
            "runner", ("127.0.0.1", stack.port), loop=loop, events=EventLog(), classify=host_link
        )
        proxy.start()
        try:
            env = isolated_process_env(
                stack.runner_home,
                {
                    **cleanup,
                    "RUNNER_SERVER_URL": proxy.url,
                    "OMNIGENT_RUNNER_ID": stack.runner_id,
                    "OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN": token,
                    "OMNIGENT_RUNNER_WORKSPACE": str(stack.workspace),
                },
                None,
            )
            for key in list(os.environ):
                if key.startswith("OMNIGENT") or key == "RUNNER_SERVER_URL":
                    monkeypatch.delenv(key, raising=False)
            for key, value in env.items():
                monkeypatch.setenv(key, value)
            app = create_app(auth_resolved=True)
            runner_logger = logging.getLogger("omnigent.runner.app")
            propagate = runner_logger.propagate
            runner_logger.propagate = False
            runner_logger.addHandler(caplog.handler)
            caplog.set_level(logging.INFO, logger="omnigent.runner.app")
            relay = _HeldRelay(app)
            reconnected = asyncio.Event()
            reconnect = _on_tunnel_reconnect(app.state.catch_up_scan)

            async def catch_up():
                await reconnect()
                reconnected.set()

            async def blip():
                reconnected.clear()
                with proxy.refuse({"runner.tunnel"}):
                    assert proxy.reset({"runner.tunnel"}) == 1
                    await asyncio.sleep(1)
                await asyncio.wait_for(reconnected.wait(), timeout=30)

            async with app.router.lifespan_context(app):
                tunnel = asyncio.create_task(
                    serve_tunnel(
                        relay,
                        server_url=proxy.url,
                        runner_id=stack.runner_id,
                        runner_version=_RUNNER_VERSION,
                        tunnel_token=token,
                        on_reconnect=catch_up,
                    )
                )
                try:
                    await asyncio.to_thread(stack._wait_ready, runner=True)
                    with httpx.Client(
                        base_url=stack.base_url,
                        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
                        timeout=60,
                    ) as client:
                        created = await asyncio.to_thread(
                            post_session_bundle, client.post, "/v1/sessions", bundle
                        )
                        created.raise_for_status()
                        session_id = created.json()["session_id"]
                        await asyncio.to_thread(
                            bind_session_runner,
                            client.patch,
                            stack.base_url,
                            session_id,
                            stack.runner_id,
                        )
                        warmup = await asyncio.to_thread(
                            send_user_message_to_session,
                            client,
                            session_id=session_id,
                            content="Warm up the runner history",
                        )
                        result = await asyncio.to_thread(
                            poll_session_until_terminal,
                            client,
                            session_id=session_id,
                            response_id=warmup,
                            timeout=30,
                        )
                        assert result["status"] == "completed"
                        relay.release.clear()
                        await asyncio.to_thread(
                            send_user_message_to_session,
                            client,
                            session_id=session_id,
                            content="First turn",
                        )
                        await asyncio.wait_for(relay.blocked.wait(), timeout=60)
                        await poll_until_async(lambda: session_id not in app.state.active_turns)
                        store = SqlAlchemyConversationStore(stack.database_uri)

                        def replies():
                            return [
                                item
                                for item in store.list_items(session_id).data
                                if item.type == "message"
                                and getattr(item.data, "role", None) == "assistant"
                            ]

                        assert len(replies()) == 1
                        await blip()
                        await poll_until_async(lambda: session_id not in app.state.active_turns)
                        calls = (
                            len(await asyncio.to_thread(get_mock_requests, mock, key=model)) - 1
                        )
                        relay.release.set()
                        await asyncio.to_thread(
                            poll_until,
                            lambda: len(replies()) >= calls + 1,
                            timeout_s=30,
                            interval_s=0.05,
                        )
                        print(
                            f"RECONNECT COMPLETED: calls={calls}, "
                            f"stored replies={len(replies()) - 1}"
                        )
                        assert (calls, len(replies()) - 1) == (2, 2)
                        rows = [
                            row.getMessage()
                            for row in caplog.records
                            if "catch-up re-run of an input this runner already accepted"
                            in row.getMessage()
                        ]
                        assert len(rows) == 1, rows
                        assert f"session_id={session_id}" in rows[0]
                        assert "count=" in rows[0]
                        print(rows[0])
                        deleted = await asyncio.to_thread(
                            client.delete, f"/v1/sessions/{session_id}"
                        )
                        deleted.raise_for_status()
                finally:
                    relay.release.set()
                    tunnel.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await tunnel
                    runner_logger.removeHandler(caplog.handler)
                    runner_logger.propagate = propagate
        finally:
            proxy.stop()
            loop.stop()
