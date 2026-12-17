"""E2E: a launcher wrapper starts once per launch step, and its banner keeps the catalog.

Deployments can start the native app-server behind a wrapper that signs in to a
gateway and injects its provider before exec-ing Codex. Each wrapper start costs
the launch its sign-in time before the terminal can open, so gateway attribution
must reuse the real app-server's ``config/read`` instead of a probe app-server.
Wrappers also print a banner on stdout, ahead of ``codex debug models`` output.

The production native app-server starts the installed ``codex`` behind a wrapper
that records each start, waits a fixed sign-in delay, prints a banner and injects
a provider served by a loopback recorder. Only the in-process gateway URL check
is widened to the loopback URL; Codex itself sends the turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexNativeAppServer,
    client_for_transport,
)
from omnigent.inner import codex_executor
from tests._helpers.live_server import find_free_port
from tests.e2e._codex_loopback_resume import (
    LoopbackResponsesProvider,
    clean_codex_env,
    wait_for_turn_end,
)
from tests.e2e._harness_probes import cli_unavailable_reason

_LISTED_SLUG = "example_catalog.default.gpt-6-1-sol"
_ROUTE_SLUG = "system.ai.gpt-6-1-sol"
_SIGN_IN_SECONDS = 1.5
_AGENT_HEADER = "databricks-custom-coding-agent"
_SURFACES_HEADER = "databricks-custom-client-surfaces"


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


def _write_wrapper(path: Path, *, codex: str, base_url: str, starts: Path) -> None:
    """Write a wrapper that signs in, prints a banner and injects its own provider."""
    provider = (
        f'{{name="Wrapper Gateway",base_url={json.dumps(base_url)},wire_api="responses",'
        'auth={command="sh",args=["-c","echo token"],timeout_ms=5000},'
        "request_max_retries=0,stream_max_retries=0}"
    )
    path.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        f"with open({str(starts)!r}, 'a') as log:\n"
        "    log.write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"time.sleep({_SIGN_IN_SECONDS})\n"
        "print('Connecting to the gateway', flush=True)\n"
        "print('\\u2714 Starting Codex', flush=True)\n"
        f"os.execv({codex!r}, [{codex!r}, '-c', 'model_provider=\"wrapper\"', "
        f"'-c', {('model_providers.wrapper=' + provider)!r}, *sys.argv[1:]])\n"
    )
    path.chmod(0o700)


@pytest.mark.posix_only
@pytest.mark.timeout(300)
async def test_wrapper_launch_attributes_its_provider_without_a_second_wrapper_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reason = cli_unavailable_reason("codex")
    if reason is not None:
        pytest.skip(f"requires a runnable 'codex' CLI; {reason}")
    codex = shutil.which("codex")
    assert codex is not None

    source_home = tmp_path / "source-codex-home"
    codex_home = tmp_path / "codex-home"
    bridge_dir = tmp_path / "bridge"
    workspace = tmp_path / "workspace"
    child_home = tmp_path / "home"
    for path in (source_home, codex_home, bridge_dir, workspace, child_home):
        path.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(source_home))
    # CI workflows opt into request tags, which add a third generated header.
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)

    listed = {
        **_bundled_model(codex, child_home),
        "slug": _LISTED_SLUG,
        "display_name": "GPT-6.1-Sol",
    }
    provider = LoopbackResponsesProvider(models=[listed])
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    gateway_url = codex_executor.is_databricks_ai_gateway_url
    monkeypatch.setattr(
        codex_executor,
        "is_databricks_ai_gateway_url",
        lambda url: url == provider.base_url or gateway_url(url),
    )
    starts = tmp_path / "wrapper-starts.log"
    wrapper = tmp_path / "gateway-codex"
    _write_wrapper(wrapper, codex=codex, base_url=provider.base_url, starts=starts)

    app_server = CodexNativeAppServer(
        codex_path=codex,
        socket_path=bridge_dir / "app-server.sock",
        codex_home=codex_home,
        env={**clean_codex_env(child_home), "OMNIGENT_CLIENT_SURFACE": "web"},
        config_overrides=[
            "analytics.enabled=false",
            "feedback.enabled=false",
            "features.plugins=false",
            'otel.metrics_exporter="none"',
            "check_for_update_on_startup=false",
        ],
        cwd=workspace,
        bridge_dir=bridge_dir,
        pinned_model=_ROUTE_SLUG,
        reconcile_process_registry=False,
        session_id="conv_wrapper_single_start",
        app_server_command=(str(wrapper),),
    )
    app_server.listen_url = f"ws://127.0.0.1:{find_free_port()}"
    client: CodexAppServerClient | None = None
    turn: dict[str, Any] | None = None
    started_at = time.monotonic()
    try:
        await app_server.start()
        start_seconds = time.monotonic() - started_at
        client = client_for_transport(app_server.listen_url, client_name="omnigent-e2e")
        await client.connect()
        thread = await client.request("thread/start", {"cwd": str(workspace)})
        await client.request(
            "turn/start",
            {
                "threadId": thread["result"]["thread"]["id"],
                "input": [{"type": "text", "text": "hello"}],
            },
        )
        async with asyncio.timeout(60):
            turn = await wait_for_turn_end(client)
    finally:
        if client is not None:
            with contextlib.suppress(Exception):
                await client.close()
        await app_server.close()
        provider.shutdown()
        provider.server_close()
        provider_thread.join(timeout=5)

    wrapper_starts = starts.read_text().splitlines()
    print(f"start() took {start_seconds:.2f}s with {len(wrapper_starts)} wrapper starts")
    # One start reads the launch catalog, one serves the session.
    assert len(wrapper_starts) == 2, wrapper_starts
    assert any(
        override.startswith("model_catalog_json=") for override in app_server.config_overrides
    ), "the wrapper's banner discarded the launch's model catalog"
    assert turn is not None and turn.get("method") == "turn/completed", app_server.recent_stderr
    assert provider.request_headers, "the turn never reached the wrapper's provider"
    for headers in provider.request_headers:
        lowered = {name.lower(): value for name, value in headers.items()}
        assert lowered.get(_AGENT_HEADER) == "codex", headers
        assert "omnigent-web" in lowered.get(_SURFACES_HEADER, ""), headers
