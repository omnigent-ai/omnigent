#!/usr/bin/env python3
"""
End-to-end happy path for the ``aca`` (Azure Container Apps Sandboxes) provider.

Runs against an EXISTING omnigent server configured with ``sandbox.provider:
aca`` and a sandbox group (see ``deploy/aca/README.md``). The driver also reads
the sandbox group directly, with the same ``OMNIGENT_ACA_*`` settings and an
identity holding the Data Owner role, to prove what the server's API cannot:

    OMNIGENT_ACA_SUBSCRIPTION_ID=... OMNIGENT_ACA_RESOURCE_GROUP=... \\
    OMNIGENT_ACA_SANDBOX_GROUP=... OMNIGENT_ACA_REGION=westus3 \\
      python -m tests.e2e.integrations.deploy.aca.e2e_managed --server $SRV

Each step asserts and exits non-zero on failure:

  1. the server advertises managed sandboxes with provider ``aca``
  2. create a managed session; identify its sandbox by diffing the group
  3. wait for the sandbox's host to register
  4. run a real LLM turn and read the reply
  5. write a workspace marker, stop the sandbox through ACA, send a follow-up
     turn, and require the same sandbox id to be Running with the marker intact
  6. delete the session and poll ACA until the sandbox is gone

Set ``OMNIGENT_E2E_TOKEN`` for a server in accounts mode. This is a manual
driver (``e2e_*``, not ``test_*``): it needs a live subscription and never runs
in CI.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable

import httpx

from omnigent.onboarding.sandboxes.aca_sandbox import AcaSandboxLauncher
from tests.e2e.integrations.deploy.lambda_microvm import e2e_managed as shared

PROVIDER = "aca"


def log(msg: str) -> None:
    print(msg, flush=True)


def check_server(base: str) -> None:
    log(f"[1/6] checking {base}/v1/info")
    response = httpx.get(f"{base}/v1/info", headers=shared._HEADERS, timeout=10.0)
    response.raise_for_status()
    info = response.json()
    if not info.get("managed_sandboxes_enabled") or info.get("sandbox_provider") != PROVIDER:
        raise SystemExit(f"server does not offer managed sandboxes from {PROVIDER!r}: {info}")
    log(f"      ✓ managed sandboxes enabled ({PROVIDER})")


def live_sandbox_ids(launcher: AcaSandboxLauncher) -> set[str]:
    """Ids of every sandbox in the group, following pagination."""
    client = launcher._aca()
    ids: set[str] = set()
    params: dict[str, str] = {}
    while True:
        page = client.request("GET", "/sandboxes", params=params)
        items = page if isinstance(page, list) else (page or {}).get("value", [])
        ids.update(str(item["id"]) for item in items if isinstance(item, dict) and item.get("id"))
        next_link = page.get("nextLink") if isinstance(page, dict) else None
        if not next_link:
            return ids
        params = {
            key: value
            for key, value in httpx.URL(next_link).params.items()
            if key != "api-version"
        }


def identify_sandbox(launcher: AcaSandboxLauncher, before: set[str], timeout_s: float) -> str:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        appeared = live_sandbox_ids(launcher) - before
        if len(appeared) == 1:
            sandbox_id = appeared.pop()
            log(f"      ✓ launched sandbox: {sandbox_id}")
            return sandbox_id
        if len(appeared) > 1:
            raise SystemExit(f"ambiguous launch, use a quiet sandbox group: {sorted(appeared)}")
        time.sleep(3.0)
    raise SystemExit(f"no new sandbox appeared within {timeout_s:.0f}s")


def wait_until(check: Callable[[], bool], what: str, timeout_s: float) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if check():
            log(f"      ✓ {what}")
            return
        time.sleep(3.0)
    raise SystemExit(f"timed out waiting for: {what}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", required=True, help="Omnigent server base URL")
    parser.add_argument("--agent-id", default=None, help="Agent to bind (default: first)")
    parser.add_argument("--timeout", type=float, default=300.0, help="Per-step wait (s)")
    parser.add_argument("--keep", action="store_true", help="Leave the session running")
    args = parser.parse_args()
    base = args.server.rstrip("/")

    check_server(base)
    agent_id = shared.pick_agent(base, args.agent_id)
    launcher = AcaSandboxLauncher()
    before = live_sandbox_ids(launcher)
    conv_id = shared.create_managed_session(base, agent_id)
    sandbox_id: str | None = None
    try:
        sandbox_id = identify_sandbox(launcher, before, args.timeout)
        host_id = shared.wait_host_online(base, conv_id, args.timeout)
        reply = shared.wait_for_reply(base, conv_id, args.timeout)
        if "4" not in reply:
            raise SystemExit(f"assistant reply {reply!r} does not contain '4'")
        log("[5/6] suspend and resume: stop the sandbox, then send a follow-up turn")
        marker = shared.create_workspace_marker(base, host_id)
        launcher.stop(sandbox_id)
        wait_until(
            lambda: launcher.is_running(sandbox_id) is False, "sandbox stopped", args.timeout
        )
        shared.followup_turn_reuses_host(base, conv_id, host_id, args.timeout)
        if launcher.is_running(sandbox_id) is not True:
            raise SystemExit(f"sandbox {sandbox_id} is not Running after the follow-up turn")
        if live_sandbox_ids(launcher) - before != {sandbox_id}:
            raise SystemExit("the follow-up turn ran in a replacement sandbox")
        shared.assert_workspace_marker(base, host_id, marker)
    finally:
        if args.keep:
            log(f"[6/6] --keep: leaving session {conv_id} and its sandbox running")
        else:
            log(f"[6/6] deleting session {conv_id}")
            response = httpx.delete(
                f"{base}/v1/sessions/{conv_id}", headers=shared._HEADERS, timeout=60.0
            )
            if response.status_code >= 300:
                raise SystemExit(
                    f"session delete failed: HTTP {response.status_code}: {response.text[:600]}"
                )
            if sandbox_id is not None:
                wait_until(
                    lambda: sandbox_id not in live_sandbox_ids(launcher),
                    f"sandbox {sandbox_id} deleted",
                    args.timeout,
                )
    log("PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
