"""E2E: a host whose Claude model check hangs tells the New Chat model menu why.

A real server and host run from this checkout and serve the built SPA. The
host's configured ``claude`` answers ``--version`` but never answers the model
check, as a stuck CLI does. The model menu says the check is still running,
then that it failed and why, with a way to try again, instead of a bare
gateway error after a minute of spinning.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.polling import poll_until
from tests._helpers.server_runner import server_runner
from tests.e2e_ui.start_session.test_custom_native_agent_picker_identity import (
    STOCK_AGENT_NAME,
    catalog_rows,
    open_landing_picker,
    reveal_row,
)

_REPO = Path(__file__).resolve().parents[3]
# Two 60 s attempts (structured, then legacy) before the host gives the check up.
_CHECK_GIVES_UP_MS = 200_000


@contextmanager
def _hung_claude_stack(tmp_path: Path) -> Iterator[str]:
    """A private server and real host whose ``claude`` hangs on the model check."""
    # The host finds ``claude`` on PATH to judge it installed, then launches the
    # configured command for the model check: both are this launcher.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    launcher = bin_dir / "claude"
    launcher.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "2.1.200 (Claude Code)"; exit 0; fi\n'
        'if [ "$1 $2" = "auth status" ]; then echo \'{"loggedIn": true}\'; exit 0; fi\n'
        "exec sleep 600\n"
    )
    launcher.chmod(0o755)
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(
        json.dumps({"harness": {"claude-native": {"command": str(launcher)}}})
    )
    claude_dir = tmp_path / "claude-config"
    claude_dir.mkdir()
    (claude_dir / ".claude.json").write_text(json.dumps({"hasCompletedOnboarding": True}))
    base_env = {
        key: value
        for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
    }
    env = {
        "PYTHONPATH": str(_REPO),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "OMNIGENT_CONFIG_HOME": str(config),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
        # A gateway-style token makes the host report claude-native as configured.
        "ANTHROPIC_AUTH_TOKEN": "mock-token",
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_NO_UPDATE_CHECK": "1",
    }
    web_ui = os.environ.get("OMNIGENT_WEB_UI_DIST") or str(_REPO / "omnigent/server/static/web-ui")
    with (
        server_runner(
            tmp_path / "stack",
            server_cwd=_REPO,
            base_env=base_env,
            server_env={
                **env,
                "OMNIGENT_RUNNER_TUNNEL_TOKEN": None,
                "OMNIGENT_WEB_UI_DIST": web_ui,
            },
            poll_interval=0.2,
        ) as stack,
        httpx.Client(
            base_url=stack.base_url,
            timeout=30,
            trust_env=False,
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        ) as client,
    ):
        stack.start_host(env=env, cwd=_REPO)
        readiness: list[object] = []

        def claude_ready() -> bool:
            hosts = client.get("/v1/hosts").json()["hosts"]
            found = [h.get("configured_harnesses") for h in hosts if h["status"] == "online"]
            readiness[:] = found
            return any(isinstance(m, dict) and m.get("claude-native") is True for m in found)

        # The picker offers the model menu only once the host reports Claude Code ready.
        try:
            poll_until(claude_ready, timeout_s=90)
        except AssertionError as exc:
            raise AssertionError(f"host never reported claude-native ready: {readiness}") from exc
        yield stack.base_url


@pytest.mark.min_server_version("0.26.0")
@pytest.mark.min_runner_version("0.26.0")
def test_new_chat_model_menu_says_why_the_host_has_no_claude_models(
    request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    """The menu reads "still checking", then the failure and its reason, then retries."""
    with _hung_claude_stack(tmp_path) as base_url:
        page: Page = request.getfixturevalue("page")
        forced_checks: list[str] = []
        page.on(
            "request",
            lambda sent: forced_checks.append(sent.url) if "refresh=true" in sent.url else None,
        )
        open_landing_picker(page, base_url)
        stock_id = str(catalog_rows(base_url)[STOCK_AGENT_NAME]["id"])
        reveal_row(page, stock_id)
        page.get_by_test_id(f"new-chat-landing-agent-config-{stock_id}").get_by_text(
            "Edit", exact=True
        ).click()

        reason = page.get_by_test_id("new-chat-model-catalog-reason")
        expect(reason).to_have_text(
            "Still checking which Claude models this host can use.", timeout=45_000
        )
        expect(reason).to_contain_text(
            "Claude didn't answer the model check within 60 s on this host",
            timeout=_CHECK_GIVES_UP_MS,
        )
        retry = page.get_by_test_id("new-chat-model-check-retry")
        expect(retry).to_be_visible()
        retry.click()
        # The retry asks the host to run the check again, which is running once more.
        expect(reason).to_have_text(
            "Still checking which Claude models this host can use.", timeout=30_000
        )
        assert forced_checks, "Try again did not ask the host to check again"
        if os.environ.get("OMNIGENT_E2E_RECORD_DIR"):
            page.wait_for_timeout(2_000)
