"""A session with no host can attach a new managed sandbox from the UI and the API.

Real server, built SPA, host and runner processes; only cloud allocation is a
local launcher (as in the managed-startup tests) and model output comes from the
mock model. A hostless session is set up through public REST calls: a plain
session create and a transcript import.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from playwright.sync_api import Page, expect

from tests._helpers.polling import poll_until
from tests.e2e_ui.conftest import (
    _find_free_port,
    configure_mock_llm,
    set_fallback_mock_llm,
)
from tests.e2e_ui.start_session._managed_replica_server import terminate

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SANDBOX_OPTION = "Modal Sandbox"
_AGENT_NAME = "hostless_attach_probe"
_IMPORTED_QUESTION = "Why does the parser drop the last line?"
_IMPORTED_ANSWER = "The loop stops one line early; I fixed the bound."


@dataclass(frozen=True)
class SandboxRig:
    base_url: str
    agent_id: str
    logs: Path


@pytest.fixture(scope="module")
def sandbox_rig(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[SandboxRig]:
    """Start the product server with a sandbox launcher that runs a real local host."""
    root = tmp_path_factory.mktemp("hostless_sandbox_attach")
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"
    agent_yaml = root / f"{_AGENT_NAME}.yaml"
    agent_yaml.write_text(
        f"name: {_AGENT_NAME}\nprompt: Answer the user's question.\n"
        "executor:\n  model: gpt-4o-mini\n  harness: openai-agents\n"
    )
    env = {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("OMNIGENT_RUNNER_", "OMNIGENT_HOST_"))
        },
        "PYTHONPATH": str(_REPO_ROOT),
        "OMNIGENT_CONFIG_HOME": str(root / "config"),
        "OMNIGENT_CONFIG": "",
        "OMNIGENT_BUILTIN_AGENT_DIRS": str(agent_yaml),
        "OMNIGENT_DATA_DIR": str(root / "data"),
        "OMNIGENT_SKIP_ONBOARD": "1",
        "OMNIGENT_LOCAL_SINGLE_USER": "1",
        "OMNIGENT_INTERNAL_WS_ORIGIN": "",
        "OPENAI_BASE_URL": f"{mock_llm_server_url}/v1",
        "OPENAI_API_KEY": "mock-key",
        "ANTHROPIC_API_KEY": "",
    }
    features = env.get("OMNIGENT_FEATURES", "")
    env["OMNIGENT_FEATURES"] = ",".join(filter(None, (features, "-automations_v2")))
    set_fallback_mock_llm(mock_llm_server_url, "_policy_llm_", '{"action": "allow", "reason": ""}')
    log_path = root / "server.log"
    with log_path.open("w") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tests.e2e_ui.start_session._managed_replica_server",
                "a",
                "--port",
                str(port),
                "--root",
                str(root),
                "--replica-a",
                base_url,
                "--replica-b",
                base_url,
            ],
            cwd=_REPO_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    try:
        with httpx.Client(timeout=2, trust_env=False) as client:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                assert process.poll() is None, log_path.read_text()[-4000:]
                try:
                    if client.get(f"{base_url}/health").status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                time.sleep(0.2)
            else:
                pytest.fail(f"server did not start:\n{log_path.read_text()[-4000:]}")
            agents = client.get(f"{base_url}/v1/agents", params={"limit": 100}).json()["data"]
        agent_id = next(agent["id"] for agent in agents if agent["name"] == _AGENT_NAME)
        yield SandboxRig(base_url, agent_id, root)
    finally:
        with contextlib.suppress(httpx.HTTPError):
            httpx.post(f"{base_url}/__test/host/stop", timeout=20, trust_env=False)
        terminate(process)


def _create_hostless_session(rig: SandboxRig) -> str:
    """A session no host or runner holds and whose agent can answer; imports can't run here."""
    response = httpx.post(
        f"{rig.base_url}/v1/sessions", json={"agent_id": rig.agent_id}, timeout=10, trust_env=False
    )
    assert response.status_code == 201, response.text
    session = response.json()
    assert session["host_id"] is None and session["runner_id"] is None, session
    return session["id"]


def _import_hostless_session(rig: SandboxRig) -> str:
    """
    An imported conversation whose agent ran on another machine.

    It keeps its history and the directory it had there, but has no host or runner,
    so the page shows the red "Agent disconnected" pill.
    """
    response = httpx.post(
        f"{rig.base_url}/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"hostless-attach-{uuid4().hex}",
            "workspace": "/home/previous-machine/project",
            "items": [
                {
                    "type": "message",
                    "response_id": "resp_1",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": _IMPORTED_QUESTION}],
                    },
                },
                {
                    "type": "message",
                    "response_id": "resp_1",
                    "data": {
                        "role": "assistant",
                        "agent": "claude",
                        "content": [{"type": "output_text", "text": _IMPORTED_ANSWER}],
                    },
                },
            ],
        },
        timeout=30,
        trust_env=False,
    )
    assert response.status_code in (200, 201), response.text
    return response.json()["session_id"]


def _open_disconnected_session(page: Page, rig: SandboxRig) -> str:
    """Open an imported session with history and wait for its red disconnected pill."""
    session_id = _import_hostless_session(rig)
    page.goto(f"{rig.base_url}/c/{session_id}")
    expect(page.get_by_text(_IMPORTED_ANSWER)).to_be_visible(timeout=30_000)
    pill = page.get_by_test_id("disconnected-indicator")
    expect(pill).to_be_visible(timeout=30_000)
    expect(pill).to_contain_text("Agent disconnected")
    return session_id


def _open_switch_host(page: Page) -> None:
    """Open "Switch host…" from the composer's host picker."""
    page.get_by_test_id("composer-host-select").click()
    expect(page.get_by_test_id("composer-host-menu")).to_contain_text("No host bound")
    page.get_by_role("menuitem", name="Switch host…").click()


def _release_provisioning(rig: SandboxRig) -> None:
    """Let the test's local launcher finish "allocating" once a launch reached it."""
    with httpx.Client(base_url=rig.base_url, timeout=10, trust_env=False) as client:
        poll_until(
            lambda: client.get("/__test/state").json()["provisioning"],
            timeout_s=30,
            interval_s=0.2,
        )
        client.post("/__test/provision/release").raise_for_status()


def _wait_for_sandbox_binding(rig: SandboxRig, session_id: str, *, runner: bool) -> dict:
    """Wait for the session to bind its new sandbox host (and runner); return the snapshot."""
    with httpx.Client(base_url=rig.base_url, timeout=10, trust_env=False) as client:
        snapshot: dict = {}

        def bound() -> bool:
            nonlocal snapshot
            snapshot = client.get(f"/v1/sessions/{session_id}").json()
            if not snapshot.get("host_id"):
                return False
            return bool(snapshot.get("runner_id") and snapshot.get("runner_online")) or not runner

        poll_until(bound, timeout_s=120, interval_s=0.5)
        host = client.get(f"/v1/hosts/{snapshot['host_id']}")
        assert host.status_code == 200, host.text
        assert host.json()["sandbox_provider"] == "modal", host.json()
        return snapshot


def test_resume_dialog_offers_new_sandbox_when_no_machine_is_online(
    page: Page, sandbox_rig: SandboxRig
) -> None:
    """From the red pill, with none of the user's machines online, the dialog offers a sandbox."""
    _open_disconnected_session(page, sandbox_rig)
    page.get_by_test_id("disconnected-indicator").click()

    dialog = page.get_by_test_id("resume-dir-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Resume on a machine")
    dialog.get_by_test_id("resume-dir-host-select").click(timeout=10_000)
    expect(page.get_by_role("option", name=_SANDBOX_OPTION)).to_be_visible()


def test_switch_host_offers_sandbox_for_hostless_session(
    page: Page, sandbox_rig: SandboxRig
) -> None:
    """ "Switch host…" on the disconnected session offers a new sandbox, not a dead end."""
    _open_disconnected_session(page, sandbox_rig)
    _open_switch_host(page)

    dialog = page.get_by_test_id("switch-host-dialog")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_test_id("switch-host-no-targets")).to_have_count(0)
    dialog.get_by_test_id("switch-host-select").click(timeout=10_000)
    expect(page.get_by_role("option", name=_SANDBOX_OPTION)).to_be_visible()


def test_managed_host_request_attaches_hostless_session(sandbox_rig: SandboxRig) -> None:
    """The move endpoint binds a new sandbox to a session that has no host to move from."""
    session_id = _import_hostless_session(sandbox_rig)
    with httpx.Client(base_url=sandbox_rig.base_url, timeout=10, trust_env=False) as client:
        response = client.post(
            f"/v1/sessions/{session_id}/managed-host", json={"sandbox_provider": "modal"}
        )
        assert response.status_code == 202, response.text
        _release_provisioning(sandbox_rig)
        snapshot = _wait_for_sandbox_binding(sandbox_rig, session_id, runner=True)
        assert snapshot["runner_id"], snapshot


def test_hostless_session_attaches_sandbox_and_answers_a_message(
    page: Page, sandbox_rig: SandboxRig, mock_llm_server_url: str
) -> None:
    """Choosing the sandbox in "Switch host…" gives the session a host and a working runner."""
    token = f"hostless-attach-{uuid4().hex[:8]}"
    reply = f"Sandbox answered {token}."
    configure_mock_llm(mock_llm_server_url, [{"text": reply}], match=token)
    session_id = _create_hostless_session(sandbox_rig)
    page.goto(f"{sandbox_rig.base_url}/c/{session_id}")
    expect(page.get_by_test_id("composer-host-select")).to_be_visible(timeout=30_000)
    _open_switch_host(page)

    dialog = page.get_by_test_id("switch-host-dialog")
    dialog.get_by_test_id("switch-host-select").click(timeout=10_000)
    page.get_by_role("option", name=_SANDBOX_OPTION).click()
    dialog.get_by_test_id("switch-host-button").click()
    expect(dialog.get_by_test_id("switch-host-error")).to_have_count(0)

    _release_provisioning(sandbox_rig)
    _wait_for_sandbox_binding(sandbox_rig, session_id, runner=True)
    expect(dialog).to_be_hidden()

    composer = page.get_by_label("Message the agent")
    expect(composer).to_be_enabled(timeout=15_000)
    composer.fill(f"Reply to {token}")
    page.get_by_role("button", name="Send", exact=True).click()
    expect(page.get_by_text(reply)).to_be_visible(timeout=60_000)


def test_resume_dialog_attaches_sandbox_to_hostless_session(
    page: Page, sandbox_rig: SandboxRig
) -> None:
    """Choosing the sandbox in the resume dialog binds the disconnected session to it."""
    session_id = _open_disconnected_session(page, sandbox_rig)
    page.get_by_test_id("disconnected-indicator").click()

    dialog = page.get_by_test_id("resume-dir-dialog")
    dialog.get_by_test_id("resume-dir-host-select").click(timeout=10_000)
    page.get_by_role("option", name=_SANDBOX_OPTION).click()
    dialog.get_by_test_id("resume-dir-bind-button").click()
    expect(dialog.get_by_test_id("resume-dir-error")).to_have_count(0)

    _release_provisioning(sandbox_rig)
    snapshot = _wait_for_sandbox_binding(sandbox_rig, session_id, runner=False)
    assert snapshot["host_id"], snapshot
