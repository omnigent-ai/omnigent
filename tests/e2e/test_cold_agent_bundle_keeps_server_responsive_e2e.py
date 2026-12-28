"""E2E: opening a session's agent while its bundle is slow to fetch doesn't freeze the server.

``GET /v1/sessions/{id}/agent`` builds the agent card from the agent's spec.
When this server has not loaded that agent yet (after a restart, or on a
replica that hasn't served it), the spec load fetches the agent's bundle from
the artifact store. If that fetch runs on the server's event loop, a slow
store (a remote volume or bucket, retrying) turns one user's click into a
stall of every request and socket message the server handles.

The server is real and stores bundles on disk. A bootstrap fault makes bundle
reads slow: once the test writes the delay file, every artifact-store ``get``
waits that long, in whichever thread runs it. The test creates a session,
restarts the server and removes the agent's extracted copy, so the next card
request has to fetch the bundle, as a fresh replica would. Then it opens the
card while three probes play another open tab: a ``/health`` GET, the snapshot
GET the chat view reads for a second session, and a ``watch`` round trip on
the sidebar's ``/v1/sessions/updates`` socket. Every probe call that overlaps
the request must answer within the limit.

Run: uv run --no-sync pytest tests/e2e/test_cold_agent_bundle_keeps_server_responsive_e2e.py -v -s
"""

from __future__ import annotations

import json
import shutil
import uuid
from contextlib import ExitStack
from pathlib import Path

import httpx
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.loop_responsiveness import (
    ResponsivenessProbe,
    assert_responsive,
    rest_probe,
    session_updates_probe,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
# Installed before the CLI starts. Reading the delay file per call keeps setup
# fast: the delay applies only after the test writes the file.
_SLOW_BUNDLE_READS_BOOTSTRAP = """
import os
import time

from omnigent.stores.artifact_store.local import LocalArtifactStore

_DELAY_FILE = os.environ["E2E_BUNDLE_READ_DELAY_FILE"]
_get = LocalArtifactStore.get


def _slow_get(self, key):
    try:
        with open(_DELAY_FILE) as delay:
            time.sleep(float(delay.read()))
    except FileNotFoundError:
        pass
    return _get(self, key)


LocalArtifactStore.get = _slow_get

from omnigent.cli import main

main()
"""
_BUNDLE_READ_DELAY_S = 2.0
# A healthy call answers in milliseconds meanwhile; with the fetch on the event
# loop, an overlapping call waits for all of it.
_MAX_PROBE_LATENCY_S = 0.5
_MIN_PROBE_CALLS = 5


def _create_session(client: httpx.Client, name: str) -> tuple[str, str]:
    """Create an openai-agents session from an uploaded bundle; return its and its agent's ids."""
    config = {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": name,
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    created = post_session_bundle(
        client.post,
        "/v1/sessions",
        bundle_files({"config.yaml": yaml.safe_dump(config).encode()}),
        headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
    )
    created.raise_for_status()
    session_id = str(created.json()["session_id"])
    snapshot = client.get(f"/v1/sessions/{session_id}")
    snapshot.raise_for_status()
    return session_id, str(snapshot.json()["agent_id"])


def test_opening_an_agent_whose_bundle_is_slow_to_fetch_keeps_other_requests_fast(
    tmp_path: Path,
) -> None:
    delay_file = tmp_path / "bundle-read-delay-seconds"
    name = f"loop-agent-{uuid.uuid4().hex[:6]}"
    with ExitStack() as resources:
        owned = resources.enter_context(
            server_runner(
                tmp_path / "stack",
                server_bootstrap=_SLOW_BUNDLE_READS_BOOTSTRAP,
                server_env={"E2E_BUNDLE_READ_DELAY_FILE": str(delay_file)},
                server_cwd=_REPO,
                health_timeout=120,
            )
        )
        client = resources.enter_context(
            httpx.Client(base_url=owned.base_url, trust_env=False, timeout=120.0)
        )
        session_id, agent_id = _create_session(client, name)
        other, _ = _create_session(client, f"loop-idle-{uuid.uuid4().hex[:6]}")
        # Forget the agent: a restart empties the in-memory specs, and removing
        # the extracted directory leaves the artifact store as the only copy.
        owned.restart_server()
        extracted = owned.artifact_location / ".cache" / agent_id
        assert extracted.is_dir(), f"expected the bundle extracted at {extracted}"
        shutil.rmtree(extracted)

        probes = {
            "GET /health": rest_probe(owned.base_url, "/health"),
            "GET /v1/sessions/{id}": rest_probe(owned.base_url, f"/v1/sessions/{other}"),
            "WS /v1/sessions/updates watch": session_updates_probe(owned.base_url, [other]),
        }
        running = {
            label: resources.enter_context(
                ResponsivenessProbe(resources.enter_context(call), name=label)
            )
            for label, call in probes.items()
        }
        for probe in running.values():
            probe.wait_for_samples(5)
        delay_file.write_text(str(_BUNDLE_READ_DELAY_S))
        started = ResponsivenessProbe.mark()
        card = client.get(f"/v1/sessions/{session_id}/agent")
        ended = ResponsivenessProbe.mark()
        delay_file.unlink()
        windows = [
            probe.window(started, ended, label=f"{label} during GET session agent")
            for label, probe in running.items()
        ]

        # Positive evidence: the card came from a bundle fetched through the slow store.
        card.raise_for_status()
        body = card.json()
        assert body["id"] == agent_id and body["name"] == name, body
        # The card reports no harness when the spec failed to load.
        assert body["harness"] is not None, body
        assert ended - started >= _BUNDLE_READ_DELAY_S, ended - started
        assert extracted.is_dir(), "the bundle was not fetched and extracted again"

    print(json.dumps({"get_agent_s": round(ended - started, 3)}))
    for window in windows:
        print(json.dumps(window.as_dict()))
    for window in windows:
        assert_responsive(window, max_latency_s=_MAX_PROBE_LATENCY_S, min_samples=_MIN_PROBE_CALLS)
