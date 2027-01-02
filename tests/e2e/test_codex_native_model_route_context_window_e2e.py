"""E2E: a Databricks route spelling keeps the context window its provider lists.

Codex matches model slugs literally. When a gateway lists a model only as
``<catalog>.<schema>.<model>``, the ``system.ai.<model>`` spelling Omnigent
launches with gets Codex's generic fallback window, so compaction and the
context ring use the wrong limit.

The production native app-server wrapper starts the installed ``codex`` binary
against a loopback provider whose ``/models`` lists the model under a catalog
name only. The test reads the window Codex reports for a real turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexNativeAppServer,
    client_for_transport,
)
from tests._helpers.live_server import find_free_port
from tests.e2e._codex_loopback_resume import (
    LoopbackResponsesProvider,
    clean_codex_env,
    loopback_provider_overrides,
)
from tests.e2e._harness_probes import cli_unavailable_reason

_LISTED_SLUG = "example_catalog.default.gpt-6-1-sol"
_ROUTE_SLUG = "system.ai.gpt-6-1-sol"
_LISTED_WINDOW = 500_000


def _bundled_model(codex: str, home: Path) -> dict[str, Any]:
    """Return a complete catalog row from the installed Codex to list remotely."""
    completed = subprocess.run(
        [codex, "debug", "models", "--bundled"],
        env={**clean_codex_env(home), "CODEX_HOME": str(home)},
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(completed.stdout)["models"][0]


@pytest.mark.posix_only
@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("pinned_model", "launch_overrides"),
    [
        (_ROUTE_SLUG, []),
        # A Databricks profile pins Codex's spelling but launches the route spelling.
        ("gpt-6.1-sol", [f"model={json.dumps(_ROUTE_SLUG)}"]),
    ],
    ids=["pinned-route", "profile-launch"],
)
async def test_route_spelling_uses_the_context_window_its_provider_lists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pinned_model: str,
    launch_overrides: list[str],
) -> None:
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")

    source_home = tmp_path / "source-codex-home"
    codex_home = tmp_path / "codex-home"
    bridge_dir = tmp_path / "bridge"
    workspace = tmp_path / "workspace"
    child_home = tmp_path / "home"
    for path in (source_home, codex_home, bridge_dir, workspace, child_home):
        path.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    codex = shutil.which("codex")
    assert codex is not None

    listed = {
        **_bundled_model(codex, child_home),
        "slug": _LISTED_SLUG,
        "display_name": "GPT-6.1-Sol",
        "context_window": _LISTED_WINDOW,
    }
    provider = LoopbackResponsesProvider(models=[listed])
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    app_server = CodexNativeAppServer(
        codex_path=codex,
        socket_path=bridge_dir / "app-server.sock",
        codex_home=codex_home,
        env=clean_codex_env(child_home),
        config_overrides=[
            *launch_overrides,
            *loopback_provider_overrides(
                provider.base_url,
                # Command auth is what makes Codex read the provider's /models.
                provider_auth='auth={command="sh",args=["-c","echo token"],timeout_ms=5000}',
            ),
        ],
        cwd=workspace,
        bridge_dir=bridge_dir,
        pinned_model=pinned_model,
        reconcile_process_registry=False,
        session_id="conv_route_spelling_window",
    )
    app_server.listen_url = f"ws://127.0.0.1:{find_free_port()}"
    client: CodexAppServerClient | None = None
    windows: list[object] = []
    turn_outcome: object = None
    try:
        await app_server.start()
        client = client_for_transport(app_server.listen_url, client_name="omnigent-e2e")
        await client.connect()
        started = await client.request("thread/start", {"cwd": str(workspace)})
        assert started["result"]["model"] == _ROUTE_SLUG, started
        await client.request(
            "turn/start",
            {
                "threadId": started["result"]["thread"]["id"],
                "input": [{"type": "text", "text": "hello"}],
            },
        )
        async with asyncio.timeout(60):
            async for event in client.iter_events():
                if event.get("method") == "thread/tokenUsage/updated":
                    windows.append(event["params"]["tokenUsage"].get("modelContextWindow"))
                if event.get("method") in {"turn/completed", "turn/failed"}:
                    turn_outcome = event.get("method")
                    break
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await app_server.close()
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    assert turn_outcome == "turn/completed", app_server.recent_stderr
    assert provider.requests, "the turn never reached the loopback provider"
    percent = listed.get("effective_context_window_percent", 100)
    assert windows and windows[-1] == _LISTED_WINDOW * percent // 100, (
        f"Codex reported context windows {windows!r} for {_ROUTE_SLUG}; "
        f"stderr={app_server.recent_stderr!r}"
    )
