"""Optional live end-to-end tests for the Cloudflare managed-host lifecycle.

Both tests are opt-in because they start billable containers. They target an
existing Omnigent server configured with the built-in ``cloudflare`` provider
and the controller Worker deployed from ``deploy/cloudflare-sandbox``:

* the managed session test goes through the server: it creates one session
  without sending an LLM prompt, waits for the host and the runner to connect,
  writes a file in the workspace and reads it back, and deletes the session;
* the controller test drives the launcher directly, because the server's API
  does not expose sandbox IDs. It proves that ``terminate`` releases the
  container and that a released sandbox cannot be started again.

``OMNIGENT_E2E_CLOUDFLARE_SERVER_TOKEN`` is optional for auth-disabled servers
and is sent as an Omnigent server Bearer token when present. The server URL
must be the controller's ``OMNIGENT_ORIGIN``.

    OMNIGENT_E2E_CLOUDFLARE=1 \
    OMNIGENT_E2E_CLOUDFLARE_SERVER_URL=https://omnigent.example.com \
    OMNIGENT_E2E_CLOUDFLARE_AGENT_ID=ag_example \
    OMNIGENT_E2E_CLOUDFLARE_SERVER_TOKEN=... \
    CLOUDFLARE_SANDBOX_CONTROLLER_URL=https://omnigent-sandbox.example.workers.dev \
    CLOUDFLARE_SANDBOX_API_TOKEN=... \
    .venv/bin/python -m pytest \
        tests/e2e/integrations/deploy/cloudflare/test_cloudflare_lifecycle.py -v
"""

from __future__ import annotations

import os
import time
import uuid
from urllib.parse import quote

import httpx
import pytest

from omnigent.onboarding.sandboxes.cloudflare import (
    CloudflareControlError,
    CloudflareSandboxLauncher,
)

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("OMNIGENT_E2E_CLOUDFLARE") != "1",
        reason="set OMNIGENT_E2E_CLOUDFLARE=1 to start live Cloudflare containers",
    ),
    pytest.mark.timeout(900),
]

# The first start after a deploy pulls the image and takes longer.
_READY_TIMEOUT_S = 300.0
_RELEASE_TIMEOUT_S = 60.0
_POLL_INTERVAL_S = 3.0


def _required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        pytest.fail(f"{name} must be set when OMNIGENT_E2E_CLOUDFLARE=1")
    return value


def _server_url() -> str:
    return _required_env("OMNIGENT_E2E_CLOUDFLARE_SERVER_URL").rstrip("/")


def _server_headers() -> dict[str, str]:
    token = os.environ.get("OMNIGENT_E2E_CLOUDFLARE_SERVER_TOKEN", "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _assert_cloudflare_enabled(client: httpx.Client) -> None:
    response = client.get("/v1/info")
    response.raise_for_status()
    info = response.json()
    providers = info.get("sandbox_providers") or []
    assert "cloudflare" in providers or info.get("sandbox_provider") == "cloudflare", (
        "the target Omnigent server does not advertise Cloudflare as a managed sandbox provider"
    )


def _wait_until_ready(client: httpx.Client, session_path: str) -> dict[str, object]:
    deadline = time.monotonic() + _READY_TIMEOUT_S
    snapshot: dict[str, object] = {}
    while time.monotonic() < deadline:
        response = client.get(session_path, params={"include_items": "false"})
        response.raise_for_status()
        snapshot = response.json()
        sandbox_status = snapshot.get("sandbox_status") or {}
        if isinstance(sandbox_status, dict) and sandbox_status.get("stage") == "failed":
            pytest.fail(f"Cloudflare managed launch failed: {sandbox_status.get('error')}")
        if snapshot.get("host_online") is True and snapshot.get("runner_online") is True:
            return snapshot
        time.sleep(_POLL_INTERVAL_S)
    pytest.fail(
        f"Cloudflare host and runner did not become ready within {_READY_TIMEOUT_S:.0f}s; "
        f"last sandbox status was {snapshot.get('sandbox_status')!r}"
    )


def test_cloudflare_managed_session_lifecycle() -> None:
    """A managed session comes online, has a working workspace, and is deleted."""
    agent_id = _required_env("OMNIGENT_E2E_CLOUDFLARE_AGENT_ID")

    session_path: str | None = None
    deleted = False
    with httpx.Client(
        base_url=f"{_server_url()}/", headers=_server_headers(), timeout=60.0
    ) as client:
        _assert_cloudflare_enabled(client)
        try:
            response = client.post(
                "/v1/sessions",
                json={
                    "agent_id": agent_id,
                    "host_type": "managed",
                    "sandbox_provider": "cloudflare",
                    "title": f"Cloudflare managed lifecycle E2E {int(time.time())}",
                },
            )
            response.raise_for_status()
            session_path = f"/v1/sessions/{quote(response.json()['id'], safe='')}"

            snapshot = _wait_until_ready(client, session_path)
            assert snapshot.get("workspace") == "/sandbox/workspace"

            file_path = f"{session_path}/resources/environments/default/filesystem/e2e.txt"
            client.put(file_path, json={"content": "from the e2e test\n"}).raise_for_status()
            response = client.get(file_path)
            response.raise_for_status()
            assert "from the e2e test" in response.text

            client.delete(session_path, timeout=120.0).raise_for_status()
            deleted = True
            assert client.get(session_path).status_code == 404
        finally:
            if session_path is not None and not deleted:
                cleanup = client.delete(session_path, timeout=120.0)
                assert cleanup.status_code in {200, 404}, (
                    f"cleanup failed for {session_path}: HTTP {cleanup.status_code}"
                )


def test_cloudflare_controller_releases_the_container() -> None:
    """``terminate`` destroys the container, and its ID stays unusable."""
    _required_env("CLOUDFLARE_SANDBOX_CONTROLLER_URL")
    _required_env("CLOUDFLARE_SANDBOX_API_TOKEN")
    launcher = CloudflareSandboxLauncher()
    launcher.prepare()
    sandbox_id = launcher.provision("e2e")
    # The host cannot register with this token; only the container matters here.
    launch = {
        "token": "e2e-not-a-launch-token",
        "host_id": f"host_{uuid.uuid4().hex}",
        "host_name": "cloudflare-e2e",
        "server_url": _server_url(),
    }
    try:
        assert launcher.is_running(sandbox_id) is False
        assert launcher.start_host(sandbox_id, **launch) == "/sandbox/workspace"
        assert launcher.is_running(sandbox_id) is True
    finally:
        launcher.terminate(sandbox_id)

    deadline = time.monotonic() + _RELEASE_TIMEOUT_S
    while launcher.is_running(sandbox_id) is not False:
        assert time.monotonic() < deadline, f"{sandbox_id} still runs after terminate"
        time.sleep(_POLL_INTERVAL_S)
    launcher.terminate(sandbox_id)
    with pytest.raises(CloudflareControlError, match="terminated"):
        launcher.start_host(sandbox_id, **launch)
