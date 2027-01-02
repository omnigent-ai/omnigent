"""A managed Codex first message held while Codex starts keeps one consistent outcome.

Real product replicas, sandbox host, runner and Codex CLI; only cloud allocation
is local. A configured Codex command that waits on a gate file stands in for a
slow Codex start, so the runner holds the message past its thread-start budget.
"""

from __future__ import annotations

import asyncio
import json
import shlex
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native.bridge import (
    CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS,
)
from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME
from tests._helpers.async_thread import run_in_fresh_loop
from tests.e2e_ui.start_session.test_managed_first_message_routing import (
    ManagedReplicas,
    _persisted_messages,
    _poll,
    managed_replicas,  # noqa: F401 — shared real-process fixture
)

HOLD_PROMPT = "Can you get all of the Jira tickets assigned to me?"
HOLD_NOTICE = "Codex is still starting in this session's terminal."
SANDBOX_CONFIG = "sandbox-config.yaml"
# Shortened from the production ten minutes; it must outlast the runner's
# 120 s configured-command budget so the hold starts first.
_RECEIPT_TIMEOUT_S = 180


def write_gated_codex(root: Path) -> Path:
    """
    Configure sandbox hosts to start Codex only once a gate file exists.

    :param root: Rig directory that ``--host-config`` paths are relative to.
    :returns: The gate file to create when Codex should finish starting.
    """
    gate = root / "codex-gate-open"
    log = root / "gated-codex.log"
    wrapper = root / "gated-codex.sh"
    wrapper.write_text(
        "#!/bin/sh\n"
        f'echo "$(date +%s) waiting for gate" >> {shlex.quote(str(log))}\n'
        'echo "Preparing Codex..."\n'
        f"while [ ! -e {shlex.quote(str(gate))} ]; do sleep 0.5; done\n"
        f'echo "$(date +%s) starting codex" >> {shlex.quote(str(log))}\n'
        'exec codex "$@"\n'
    )
    wrapper.chmod(0o755)
    (root / SANDBOX_CONFIG).write_text(
        f"harness:\n  codex-native:\n    command: {shlex.quote(str(wrapper))}\n"
    )
    return gate


async def watch_for_hold_notice(stream_url: str) -> None:
    """Return once the session's live stream carries the hold notice."""
    text = ""
    async with (
        httpx.AsyncClient(timeout=None, trust_env=False) as client,
        client.stream("GET", stream_url) as response,
    ):
        async for line in response.aiter_lines():
            if not line.startswith("data: {"):
                continue
            event = json.loads(line.removeprefix("data: "))
            if event.get("type") == "response.output_text.delta":
                text += event.get("delta", "")
            if HOLD_NOTICE in text or HOLD_NOTICE in line:
                return
    raise AssertionError(f"the stream ended without the hold notice; text so far: {text!r}")


def replies_to_prompt(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    """Return assistant messages after the prompt's transcript echo."""
    prompts = _persisted_messages(snapshot, "user", HOLD_PROMPT)
    if not prompts:
        return []
    after = snapshot["items"][snapshot["items"].index(prompts[0]) + 1 :]
    return [item for item in after if item.get("data", {}).get("role") == "assistant"]


def unconfirmed_errors(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        item
        for item in snapshot["items"]
        if item["type"] == "error" and "never confirmed" in item["data"].get("message", "")
    ]


async def release_provisioning(client: httpx.AsyncClient, rig: ManagedReplicas) -> None:
    async def provisioning() -> bool:
        for url in (rig.a, rig.b):
            if (await client.get(f"{url}/__test/state")).json()["provisioning"]:
                return True
        return False

    deadline = asyncio.get_running_loop().time() + 30
    while not await provisioning():
        assert asyncio.get_running_loop().time() < deadline, "no sandbox launch started"
        await asyncio.sleep(0.1)
    for url in (rig.a, rig.b):
        (await client.post(f"{url}/__test/provision/release")).raise_for_status()


@pytest.mark.timeout(720)
@pytest.mark.parametrize(
    "managed_replicas",
    [
        (
            False,
            False,
            None,
            ("--host-config", SANDBOX_CONFIG, "--receipt-timeout-s", str(_RECEIPT_TIMEOUT_S)),
        )
    ],
    indirect=True,
)
def test_codex_first_message_held_while_starting_is_not_marked_undelivered(
    managed_replicas: ManagedReplicas,  # noqa: F811 — pytest injects the imported fixture
) -> None:
    """The held first message is neither failed nor resent while Codex starts, then sent once."""
    run_in_fresh_loop(_drive(managed_replicas))


async def _drive(rig: ManagedReplicas) -> None:
    gate = write_gated_codex(rig.logs)
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        agents = (await client.get(f"{rig.a}/v1/agents", params={"limit": 100})).json()["data"]
        agent_id = next(a["id"] for a in agents if a["name"] == CODEX_NATIVE_AGENT_NAME)
        created = await client.post(
            f"{rig.ingress}/v1/sessions",
            json={
                "agent_id": agent_id,
                "host_type": "managed",
                "initial_input": {
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": HOLD_PROMPT}],
                    },
                },
            },
        )
        assert created.status_code == 201, created.text
        session_path = f"/v1/sessions/{created.json()['id']}"
        session_url = rig.b + session_path
        watcher = asyncio.create_task(watch_for_hold_notice(f"{rig.ingress}{session_path}/stream"))
        try:
            await release_provisioning(client, rig)
            await asyncio.wait_for(watcher, timeout=300)
        finally:
            watcher.cancel()
        # The notice follows dispatch, which armed the deadline, by the thread-start budget.
        deadline_after_notice = (
            _RECEIPT_TIMEOUT_S - CODEX_NATIVE_CONFIGURED_COMMAND_STARTUP_TIMEOUT_SECONDS
        )
        loop = asyncio.get_running_loop()
        held_until = loop.time() + deadline_after_notice + 20
        while loop.time() < held_until:
            snapshot = (await client.get(session_url)).json()
            assert not snapshot["failed_inputs"], (
                "the held message was marked Not delivered while Codex was still starting"
            )
            assert not unconfirmed_errors(snapshot), unconfirmed_errors(snapshot)
            await asyncio.sleep(1)
        assert not gate.exists()
        gate.touch()
        snapshot = await _poll(
            client,
            session_url,
            lambda data: not data["pending_inputs"] and bool(replies_to_prompt(data)),
            timeout=180,
        )
        assert len(_persisted_messages(snapshot, "user", HOLD_PROMPT)) == 1
        assert not snapshot["failed_inputs"]
        assert not unconfirmed_errors(snapshot)
