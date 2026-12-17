"""E2E: forking a long session doesn't slow down every other session's requests.

A fork copies the source's whole history in a worker thread. That thread holds
the GIL for as long as the copy runs Python: for a 10k-item session that was
about 1.5 s, most of it SQLAlchemy compiling a fresh multi-row INSERT for every
chunk of rows. Meanwhile each request on any other session that hops to a
thread for its database read waits behind the fork thread for the GIL, on
every hop. A user with another session open sees it load several times slower
while anyone forks a long chat.

The server is real and runs on SQLite. The test imports a 10k-item coding
session and a small unrelated one, then probes the unrelated session's
snapshot (``GET /v1/sessions/{id}``) and the web sidebar's updates socket back
to back. It records a quiet window, then forks the long session three times,
and requires each probe's median during the forks to stay within a small
multiple of its quiet median.

Run: uv run --no-sync pytest tests/e2e/test_long_session_fork_responsiveness_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path

import httpx

from tests._helpers.live_server import isolated_local_server
from tests._helpers.loop_responsiveness import (
    ProbeWindow,
    ResponsivenessProbe,
    rest_probe,
    session_updates_probe,
)

_REPO = Path(__file__).resolve().parents[2]
_LONG_SESSION_ITEMS = 10_000
_FORKS = 3
_QUIET_WINDOW_S = 2.0
# Quiet medians are a few to ten milliseconds. Behind a copy that compiles
# every chunk they rose six- to tenfold; a copy that reuses its statements
# keeps them under 2x.
_MAX_MEDIAN_RATIO = 3.0
_MEDIAN_SLACK_S = 0.010
_MIN_SAMPLES = 10
_OUTPUT = "\n".join(
    f"pkg/mod.py:{line}: def lookup(cache, key):  # matched line {line} with trailing context"
    for line in range(30)
)


def _transcript(item_count: int, tag: str) -> list[dict[str, object]]:
    """A coding-agent history: prompt, tool call, ~2.5 KB tool output, reply per turn."""
    items: list[dict[str, object]] = []
    turn = 0
    while len(items) < item_count:
        response_id, call_id = f"resp_{tag}_{turn}", f"call_{tag}_{turn}"
        items += [
            {
                "type": "message",
                "response_id": response_id,
                "data": {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": f"[{tag} {turn}] check pkg/mod.py"}
                    ],
                },
            },
            {
                "type": "function_call",
                "response_id": response_id,
                "data": {
                    "call_id": call_id,
                    "name": "grep",
                    "agent": "claude-native-ui",
                    "arguments": json.dumps({"pattern": "def lookup", "path": "pkg"}),
                },
            },
            {
                "type": "function_call_output",
                "response_id": response_id,
                "data": {"call_id": call_id, "output": _OUTPUT},
            },
            {
                "type": "message",
                "response_id": response_id,
                "data": {
                    "role": "assistant",
                    "agent": "claude-native-ui",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"Turn {turn}: the handler walks the list per request. " * 12,
                        }
                    ],
                },
            },
        ]
        turn += 1
    return items[:item_count]


def _import_session(client: httpx.Client, item_count: int, tag: str) -> str:
    """Import a transcript through the real import route; return its session id."""
    response = client.post(
        "/v1/imports",
        json={
            "source": "claude",
            "external_session_id": f"fork-long-{tag}-{uuid.uuid4().hex}",
            "title": tag,
            "items": _transcript(item_count, tag),
        },
    )
    response.raise_for_status()
    assert response.json()["item_count"] == item_count, response.json()
    return str(response.json()["session_id"])


def _last_item(client: httpx.Client, session_id: str) -> dict[str, object]:
    page = client.get(f"/v1/sessions/{session_id}/items", params={"limit": 1, "order": "desc"})
    page.raise_for_status()
    data = page.json()["data"]
    assert len(data) == 1, page.json()
    return data[0]


def _assert_median_held(quiet: ProbeWindow, forking: ProbeWindow) -> None:
    assert not quiet.errors and not forking.errors, f"{quiet.describe()}\n{forking.describe()}"
    assert len(quiet.samples) >= _MIN_SAMPLES, quiet.describe()
    assert len(forking.samples) >= _MIN_SAMPLES, forking.describe()
    quiet_median, fork_median = quiet.quantile(0.5), forking.quantile(0.5)
    limit = _MAX_MEDIAN_RATIO * quiet_median + _MEDIAN_SLACK_S
    assert fork_median <= limit, (
        f"{forking.label}: median {fork_median * 1000:.1f} ms while forking vs "
        f"{quiet_median * 1000:.1f} ms quiet (limit {limit * 1000:.1f} ms)\n"
        f"{quiet.describe()}\n{forking.describe()}"
    )


def test_forking_a_long_session_keeps_other_sessions_fast(tmp_path: Path) -> None:
    with (
        isolated_local_server(tmp_path / "server", cwd=_REPO) as base_url,
        httpx.Client(base_url=base_url, trust_env=False, timeout=300.0) as client,
    ):
        long_session = _import_session(client, _LONG_SESSION_ITEMS, "long")
        other = _import_session(client, 40, "other")
        with (
            rest_probe(base_url, f"/v1/sessions/{other}") as snapshot_call,
            session_updates_probe(base_url, [other]) as watch_call,
            ResponsivenessProbe(snapshot_call, interval_s=0.05, name="snapshot") as snapshot,
            ResponsivenessProbe(watch_call, interval_s=0.05, name="watch") as watch,
        ):
            snapshot.wait_for_samples(5)
            watch.wait_for_samples(5)
            quiet_start = ResponsivenessProbe.mark()
            time.sleep(_QUIET_WINDOW_S)
            quiet_end = fork_start = ResponsivenessProbe.mark()
            forks = [
                client.post(f"/v1/sessions/{long_session}/fork", json={"title": f"fork {index}"})
                for index in range(_FORKS)
            ]
            fork_end = ResponsivenessProbe.mark()
            windows = [
                (
                    probe.window(quiet_start, quiet_end, label=f"{name} with no fork"),
                    probe.window(fork_start, fork_end, label=f"{name} while forking"),
                )
                for name, probe in (
                    ("GET /v1/sessions/{other}", snapshot),
                    ("WS /v1/sessions/updates watch", watch),
                )
            ]

        # Positive evidence: every fork copied the whole long history.
        source_last = _last_item(client, long_session)
        for fork in forks:
            assert fork.status_code == 201, fork.text
            fork_last = _last_item(client, fork.json()["id"])
            assert fork_last.pop("id") != source_last["id"]
            assert fork_last == {key: value for key, value in source_last.items() if key != "id"}
        print(
            json.dumps(
                {
                    "fork_s": round(fork_end - fork_start, 3),
                    **{
                        forking.label: {
                            "quiet_p50_ms": round(quiet.quantile(0.5) * 1000, 1),
                            "fork_p50_ms": round(forking.quantile(0.5) * 1000, 1),
                            "fork_p95_ms": round(forking.quantile(0.95) * 1000, 1),
                            "fork_samples": len(forking.samples),
                        }
                        for quiet, forking in windows
                    },
                }
            )
        )
        for quiet, forking in windows:
            _assert_median_held(quiet, forking)
