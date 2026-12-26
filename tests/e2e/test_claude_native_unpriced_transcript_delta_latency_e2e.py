"""Streamed text stays live in a long Claude session that ran a sub-agent.

Once a claude-native session has run a sub-agent, the transcript forwarder
re-estimates the session's cost on every poll in which the transcript grew,
in the same serial poll that relays streamed text. A gateway model id the
pricing catalog doesn't know (``<gateway>.default.claude-*``, ``opus``,
``<synthetic>``) is looked up again for every assistant record, so a long
transcript makes each poll take seconds and every streamed chunk waits for it.

This drives a real ``omnigent server`` and the real forwarder loop over a
long transcript from such a gateway, with one registered sub-agent and a turn
that keeps writing. Each streamed chunk must reach a live SSE viewer within
two seconds, and the sub-agent's cost estimate must still equal the cost of
its deduplicated responses.

Run::

    uv run --no-sync pytest \
        tests/e2e/test_claude_native_unpriced_transcript_delta_latency_e2e.py -v
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import re
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests._helpers.live_server import isolated_local_server
from tests._helpers.model_catalog import offline_catalog_isolated, seed_offline_catalog
from tests._helpers.native_session import create_native_session

pytestmark = offline_catalog_isolated

# CI shells can carry an egress proxy; every HTTP call here targets 127.0.0.1.
_http = httpx.Client(trust_env=False, timeout=30.0)

_PRICED_MODEL = "claude-sonnet-4-5"
_INPUT_PER_MILLION = 3.0
_OUTPUT_PER_MILLION = 15.0
# Shaped like a Databricks AI Gateway endpoint id: absent from the catalog.
_UNPRICED_MODEL = "acme_gateway.default.claude-opus-5-5"
# Each unpriced record costs a catalog miss (~0.7 ms on a dev box), so one
# re-estimate of this history takes over ten seconds: 5x the latency bound.
_HISTORY_RECORDS = 18_000
# About the size of the published OpenRouter catalog, which every miss scans.
_OPENROUTER_CATALOG_MODELS = 520
_DELTA_BOUND_S = 2.0
_DELTA_SAMPLES = 5
_MARKER = re.compile(r"chunk-\d+-[0-9a-f]{8}")


def _assistant_record(
    *, model: str, message_id: str, text: str, input_tokens: int, output_tokens: int, **extra: Any
) -> dict[str, Any]:
    return {
        "type": "assistant",
        "uuid": str(uuid.uuid4()),
        "timestamp": "2026-12-19T00:00:00.000Z",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": text}],
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        },
        **extra,
    }


def _append(path: Path, records: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write("".join(json.dumps(record) + "\n" for record in records))


def _cost(input_tokens: int, output_tokens: int) -> float:
    return (input_tokens * _INPUT_PER_MILLION + output_tokens * _OUTPUT_PER_MILLION) / 1_000_000


@pytest.fixture
def offline_catalog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Price ``claude-sonnet-4-5`` offline in this process, where the forwarder runs."""
    from omnigent.harnesses.claude_native import bridge
    from omnigent.onboarding import providers

    cache_dir = tmp_path / "catalog-cache"
    env = seed_offline_catalog(
        cache_dir,
        "anthropic",
        {
            _PRICED_MODEL: {
                "mode": "chat",
                "pricing": {
                    "input_per_million_tokens": _INPUT_PER_MILLION,
                    "output_per_million_tokens": _OUTPUT_PER_MILLION,
                },
            }
        },
    )
    seed_offline_catalog(
        cache_dir,
        "openrouter",
        {
            f"vendor-{index % 40}/model-{index}": {
                "mode": "chat",
                "context_window": {"max_input": 128_000, "max_output": 8_192},
                "capabilities": {"function_calling": True, "vision": index % 2 == 0},
                "pricing": {"input_per_million_tokens": 1.0, "output_per_million_tokens": 2.0},
            }
            for index in range(_OPENROUTER_CATALOG_MODELS)
        },
    )
    config_home = tmp_path / "omnigent-config"
    config_home.mkdir()
    for name, value in {**env, "OMNIGENT_CONFIG_HOME": str(config_home)}.items():
        monkeypatch.setenv(name, value)
    providers._catalog_cache.clear()
    bridge._TRANSCRIPT_PRICING_CACHE.clear()
    yield
    providers._catalog_cache.clear()
    bridge._TRANSCRIPT_PRICING_CACHE.clear()


class _Viewer:
    """An open chat tab: records when each streamed chunk's text arrives over SSE."""

    def __init__(self, base_url: str, session_id: str) -> None:
        self.arrivals: dict[str, float] = {}
        self.connected = threading.Event()
        self._stop = threading.Event()
        self._url = f"{base_url}/v1/sessions/{session_id}/stream"
        self._thread = threading.Thread(target=self._run, name="sse-viewer", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        with (
            httpx.Client(trust_env=False, timeout=httpx.Timeout(10.0, read=None)) as client,
            client.stream("GET", self._url) as response,
        ):
            response.raise_for_status()
            self.connected.set()
            for line in response.iter_lines():
                if self._stop.is_set():
                    return
                if line.startswith("data:"):
                    now = time.monotonic()
                    for marker in _MARKER.findall(line):
                        self.arrivals.setdefault(marker, now)

    def wait_for(self, marker: str, timeout_s: float) -> float | None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if marker in self.arrivals:
                return self.arrivals[marker]
            time.sleep(0.01)
        return None

    def stop(self) -> None:
        self._stop.set()


def _child_estimate(base_url: str, session_id: str) -> tuple[str | None, float | None]:
    response = _http.get(f"{base_url}/v1/sessions/{session_id}/agent_costs")
    response.raise_for_status()
    children = [row for row in response.json()["data"] if row["id"] != session_id]
    if not children:
        return None, None
    return children[0]["id"], children[0].get("estimated_cost_usd")


@pytest.mark.posix_only
@pytest.mark.timeout(300)
def test_streamed_text_stays_live_after_a_subagent_on_an_unpriced_gateway_model(
    tmp_path: Path, offline_catalog: None
) -> None:
    """Each streamed chunk reaches the viewer within 2 s; the sub-agent estimate stays exact."""
    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir, record_hook_event
    from omnigent.harnesses.claude_native.forwarder import forward_claude_transcript_to_session
    from omnigent.harnesses.claude_native.message_display_hook import MESSAGE_DELTAS_FILE

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    claude_session_id = str(uuid.uuid4())
    transcript = tmp_path / "claude" / "projects" / "-workspace" / f"{claude_session_id}.jsonl"
    transcript.parent.mkdir(parents=True)

    # A long session on the gateway model, then a turn that ran a sub-agent.
    filler = "Reviewed the module and summarized the findings. " * 4
    _append(
        transcript,
        [
            _assistant_record(
                model=_UNPRICED_MODEL,
                message_id=f"msg_history_{index}",
                text=filler,
                input_tokens=1_200,
                output_tokens=300,
            )
            for index in range(_HISTORY_RECORDS)
        ],
    )
    _append(
        transcript,
        [
            {
                "type": "assistant",
                "uuid": str(uuid.uuid4()),
                "message": {
                    "id": "msg_spawn",
                    "role": "assistant",
                    "model": _UNPRICED_MODEL,
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "toolu_subagent_spawn",
                            "name": "Task",
                            "input": {"description": "survey the repo", "prompt": "survey"},
                        }
                    ],
                },
            }
        ],
    )
    subagents = transcript.parent / claude_session_id / "subagents"
    subagents.mkdir(parents=True)
    (subagents / "agent-a1.meta.json").write_text(
        json.dumps(
            {
                "agentType": "general-purpose",
                "description": "survey the repo",
                "toolUseId": "toolu_subagent_spawn",
            }
        ),
        encoding="utf-8",
    )
    child_transcript = subagents / "agent-a1.jsonl"
    # Claude repeats a response's usage on each of its records; the last one counts.
    child_usage: dict[str, tuple[int, int]] = {}

    def child_response(message_id: str, input_tokens: int, output_tokens: int) -> dict[str, Any]:
        child_usage[message_id] = (input_tokens, output_tokens)
        return _assistant_record(
            model=_PRICED_MODEL,
            message_id=message_id,
            text=f"sub-agent step {message_id}",
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            isSidechain=True,
            agentId="a1",
        )

    _append(
        child_transcript,
        [
            child_response("msg_child_1", 10_000, 500),
            child_response("msg_child_1", 10_000, 900),
            child_response("msg_child_2", 20_000, 1_500),
        ],
    )

    stop_writer = threading.Event()

    def turn_writer() -> None:
        # The parent turn keeps writing records, so every poll sees the transcript grow.
        step = 0
        while not stop_writer.wait(0.15):
            step += 1
            _append(
                transcript,
                [
                    _assistant_record(
                        model=_UNPRICED_MODEL,
                        message_id=f"msg_turn_{step}",
                        text=f"turn step {step}",
                        input_tokens=800,
                        output_tokens=40,
                    )
                ],
            )
            if step % 10 == 0:
                # The sub-agent's newest response, written in two records a poll apart.
                message_id = f"msg_child_live_{step}"
                _append(child_transcript, [child_response(message_id, 5_000, 100)])
                time.sleep(0.3)
                _append(child_transcript, [child_response(message_id, 5_000, 250 + step)])

    with isolated_local_server(tmp_path / "server") as base_url:
        session_id = str(create_native_session(_http, base_url, harness="claude")["session_id"])
        bridge_dir = prepare_bridge_dir(session_id, workspace=workspace)
        record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "source": "startup",
                "session_id": claude_session_id,
                "transcript_path": str(transcript),
                "cwd": str(workspace),
            },
        )

        loop = asyncio.new_event_loop()
        forwarder = loop.create_task(
            forward_claude_transcript_to_session(
                base_url=base_url,
                headers={},
                session_id=session_id,
                bridge_dir=bridge_dir,
                agent_name="claude-native-ui",
                start_at_end=True,
            )
        )

        def run_forwarder() -> None:
            with contextlib.suppress(asyncio.CancelledError):
                loop.run_until_complete(forwarder)

        forwarder_thread = threading.Thread(
            target=run_forwarder, name="claude-forwarder", daemon=True
        )
        forwarder_thread.start()
        viewer = _Viewer(base_url, session_id)
        writer = threading.Thread(target=turn_writer, name="turn-writer", daemon=True)
        try:
            assert viewer.connected.wait(30), "SSE viewer never connected"
            deadline = time.monotonic() + 90
            while _child_estimate(base_url, session_id)[0] is None:
                assert time.monotonic() < deadline, "the sub-agent was never registered"
                time.sleep(0.5)
            writer.start()
            time.sleep(1.0)

            latencies: list[float] = []
            deltas_file = bridge_dir / MESSAGE_DELTAS_FILE
            message_id = str(uuid.uuid4())
            for index in range(_DELTA_SAMPLES):
                marker = f"chunk-{index}-{uuid.uuid4().hex[:8]}"
                written_at = time.monotonic()
                with deltas_file.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "message_id": message_id,
                                "index": index,
                                "final": False,
                                "delta": f" {marker} ",
                            }
                        )
                        + "\n"
                    )
                arrived = viewer.wait_for(marker, timeout_s=60)
                latencies.append(math.inf if arrived is None else arrived - written_at)
                time.sleep(0.4 + 0.15 * index)

            stop_writer.set()
            writer.join(timeout=10)
            print(f"chunk latencies (s): {[round(value, 3) for value in latencies]}")
            assert max(latencies) < _DELTA_BOUND_S, (
                f"streamed chunks took {[round(value, 2) for value in latencies]} s to reach "
                f"the viewer (bound {_DELTA_BOUND_S} s)"
            )

            expected = sum(_cost(*tokens) for tokens in child_usage.values())
            readings: list[float | None] = []
            deadline = time.monotonic() + 90
            while True:
                readings.append(_child_estimate(base_url, session_id)[1])
                if readings[-1] is not None and math.isclose(readings[-1], expected, rel_tol=1e-9):
                    break
                assert time.monotonic() < deadline, (
                    f"sub-agent estimate {readings[-3:]} never reached {expected}"
                )
                time.sleep(0.5)
        finally:
            stop_writer.set()
            viewer.stop()
            loop.call_soon_threadsafe(forwarder.cancel)
            forwarder_thread.join(timeout=30)
            with contextlib.suppress(Exception):
                loop.close()
