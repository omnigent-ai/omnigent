"""E2E: a parent in a large sub-agent family launches a burst of workers quickly.

Every usage report re-sums the reporting session's spawn tree, and so does
every session read that shows usage. Within a large family each sum reads every
member under the root. When the store reads those members as full rows, labels
and metadata included, a burst of workers keeps the server's worker threads
busy re-reading the family, and the burst's own launches queue behind those
reads: the parent's turn takes about 2.4x as long as it does when the sum reads
only ids, parents and usage.

The server, host, runners and harnesses are real; only the model is scripted.
The test grows a family of 1,000 sessions under one root through the API, gives
some of them usage and archives a few of those. It then binds a parent under the
same root to the host and has its turn launch 25 workers at once. The turn must
finish within the bound, and the root's usage must still be the sum of every
member's own usage, archived members included.

Run: uv run --no-sync pytest tests/e2e/test_subagent_burst_in_large_family_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import (
    configure_mock_llm,
    poll_session_until_terminal,
    send_user_message_to_session,
    set_fallback_mock_llm,
)

pytestmark = [pytest.mark.posix_only, pytest.mark.timeout(900, method="signal")]

_REPO = Path(__file__).resolve().parents[2]
_FAMILY_SIZE = 1_000
_WORKERS = 25
# Every 20th family member reports usage; every 5th of those is archived.
_USAGE_EVERY = 20
_ARCHIVE_EVERY = 5
_SEED_CONCURRENCY = 8
# A parent turn whose usage sums read only ids, parents and usage launches the
# 25 workers in about 10 s; full-row sums of the same family take about 24 s.
_MAX_BURST_TURN_S = 15.0
_SEED_MODEL = "seed-model"
_PARENT_TURN_DONE = "BURST_PARENT_TURN_DONE"
_WORKER_DONE = "BURST_WORKER_DONE"
_USAGE_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_input_tokens")
_SETTLE_TIMEOUT_S = 120.0


def _agent(name: str, model: str, mock_url: str, prompt: str) -> dict[str, Any]:
    return {
        "spec_version": 1,
        "name": name,
        "executor": {
            "type": "omnigent",
            "model": model,
            "auth": {"type": "api_key", "api_key": "mock-key", "base_url": f"{mock_url}/v1"},
            "config": {"harness": "openai-agents"},
        },
        "prompt": prompt,
        "os_env": {"type": "caller_process", "cwd": "."},
    }


def _bundle(configs: dict[str, dict[str, Any]]) -> bytes:
    return bundle_files({path: yaml.safe_dump(cfg).encode() for path, cfg in configs.items()})


def _create(client: httpx.Client, bundle: bytes, metadata: dict[str, Any]) -> str:
    response = post_session_bundle(client.post, "/v1/sessions", bundle, metadata=metadata)
    assert response.status_code in (200, 201), response.text
    return response.json()["session_id"]


def _post_usage(client: httpx.Client, session_id: str, index: int) -> None:
    """Report native usage for a family member that never runs a turn."""
    response = client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_session_usage",
            "data": {
                "model": _SEED_MODEL,
                "cumulative_input_tokens": 100 + index,
                "cumulative_output_tokens": 20 + index,
                "cumulative_cache_read_input_tokens": 25,
            },
        },
    )
    assert response.status_code == 202, response.text


def _usage(client: httpx.Client, session_id: str) -> dict[str, dict[str, int]]:
    """A session's usage per model, as its snapshot shows it."""
    response = client.get(
        f"/v1/sessions/{session_id}",
        params={"include_items": "false", "include_liveness": "false"},
    )
    response.raise_for_status()
    by_model = response.json().get("usage_by_model") or {}
    return {
        model: {field: int(row.get(field) or 0) for field in _USAGE_FIELDS}
        for model, row in by_model.items()
    }


def _sum(usages: Iterable[dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    total: dict[str, dict[str, int]] = {}
    for usage in usages:
        for model, row in usage.items():
            into = total.setdefault(model, dict.fromkeys(_USAGE_FIELDS, 0))
            for field in _USAGE_FIELDS:
                into[field] += row[field]
    return total


def _children(client: httpx.Client, parent_id: str) -> list[str]:
    response = client.get(
        "/v1/sessions",
        params={
            "visibility": "all",
            "kind": "sub_agent",
            "include_archived": "true",
            "limit": 1000,
        },
    )
    response.raise_for_status()
    rows = response.json()["data"]
    return [row["id"] for row in rows if row.get("parent_session_id") == parent_id]


def _wait_idle(client: httpx.Client, session_ids: list[str]) -> None:
    deadline = time.monotonic() + _SETTLE_TIMEOUT_S
    pending = set(session_ids)
    while pending and time.monotonic() < deadline:
        for session_id in list(pending):
            snap = client.get(
                f"/v1/sessions/{session_id}",
                params={"include_items": "false", "include_usage": "false"},
            ).json()
            # A worker that has finished its turn: idle, with a completed task's usage.
            if snap.get("status") == "idle" and snap.get("last_total_tokens") is not None:
                pending.discard(session_id)
        time.sleep(0.5)
    assert not pending, f"workers never went idle: {sorted(pending)}"


def test_a_burst_of_workers_in_a_large_family_launches_quickly_and_sums_usage(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> None:
    mock_url = isolated_mock_llm_server_url
    uid = uuid.uuid4().hex[:8]
    parent_model, worker_model = f"mock-burst-parent-{uid}", f"mock-burst-worker-{uid}"
    set_fallback_mock_llm(mock_url, key="_policy_llm_", text='{"action":"allow","reason":""}')
    configure_mock_llm(
        mock_url,
        [
            {
                "tool_calls": [
                    {
                        "call_id": f"call_spawn_{i}",
                        "name": "sys_session_send",
                        "arguments": json.dumps(
                            {"agent": "worker", "title": f"burst-{i}", "args": f"Do task {i}."}
                        ),
                    }
                    for i in range(_WORKERS)
                ]
            },
            {"text": _PARENT_TURN_DONE},
        ],
        key=parent_model,
    )
    set_fallback_mock_llm(mock_url, key=parent_model, text="PARENT_WAKE_DONE")
    set_fallback_mock_llm(mock_url, key=worker_model, text=_WORKER_DONE)

    seed_bundle = _bundle(
        {"config.yaml": _agent(f"family-member-{uid}", worker_model, mock_url, "Idle member.")}
    )
    parent_bundle = _bundle(
        {
            "config.yaml": {
                **_agent(
                    f"burst-parent-{uid}",
                    parent_model,
                    mock_url,
                    "Dispatch the worker sub-agent once per task with sys_session_send.",
                ),
                "tools": {"agents": ["worker"]},
            },
            "agents/worker/config.yaml": _agent(
                "worker", worker_model, mock_url, "Acknowledge the task and finish."
            ),
        }
    )

    with server_runner(tmp_path / "stack", server_cwd=_REPO) as stack:
        stack.start_host(cwd=_REPO)
        with httpx.Client(base_url=stack.base_url, timeout=180, trust_env=False) as client:
            # A family under a root with no runner: its members never run, so the
            # host only carries the parent and its workers.
            root = _create(client, seed_bundle, {"title": "family root"})
            with ThreadPoolExecutor(_SEED_CONCURRENCY) as pool:
                members = list(
                    pool.map(
                        lambda i: _create(
                            client,
                            seed_bundle,
                            {"parent_session_id": root, "title": f"member-{i}"},
                        ),
                        range(_FAMILY_SIZE),
                    )
                )
                reporting = members[::_USAGE_EVERY]
                list(
                    pool.map(
                        lambda pair: _post_usage(client, pair[1], pair[0]),
                        enumerate(reporting),
                    )
                )
            for session_id in reporting[::_ARCHIVE_EVERY]:
                archived = client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
                assert archived.status_code == 200, archived.text
            seeded_usage = _sum(_usage(client, session_id) for session_id in reporting)
            assert seeded_usage[_SEED_MODEL]["input_tokens"] > 0, seeded_usage

            parent = _create(
                client,
                parent_bundle,
                {
                    "parent_session_id": root,
                    "host_id": stack.host_id,
                    "workspace": str(stack.workspace),
                    "title": "burst parent",
                },
            )
            started = time.monotonic()
            response_id = send_user_message_to_session(
                client, session_id=parent, content=f"Run {_WORKERS} tasks."
            )
            result = poll_session_until_terminal(
                client, session_id=parent, response_id=response_id, timeout=300
            )
            turn_s = time.monotonic() - started
            print(json.dumps({"burst_turn_s": round(turn_s, 2), "family": _FAMILY_SIZE + 1}))
            assert result["status"] == "completed", result.get("error")

            workers = _children(client, parent)
            assert len(workers) == _WORKERS, workers
            _wait_idle(client, workers)

            # Usage reports land asynchronously; give the last ones time to arrive.
            deadline = time.monotonic() + _SETTLE_TIMEOUT_S
            while True:
                worker_usage = _sum(_usage(client, session_id) for session_id in workers)
                parent_usage = _usage(client, parent)
                root_usage = _usage(client, root)
                expected_root = _sum([seeded_usage, parent_usage])
                settled = (
                    parent_usage.get(worker_model) == worker_usage.get(worker_model)
                    and root_usage == expected_root
                )
                if settled or time.monotonic() > deadline:
                    break
                time.sleep(1.0)

    assert worker_model in worker_usage and parent_model in parent_usage, (
        worker_usage,
        parent_usage,
    )
    assert parent_usage.get(worker_model) == worker_usage.get(worker_model), (
        f"parent's usage {parent_usage} is not its workers' sum {worker_usage}"
    )
    assert root_usage == expected_root, (
        f"root's usage {root_usage} is not its members' sum {expected_root}"
    )
    assert turn_s < _MAX_BURST_TURN_S, (
        f"the parent's turn launching {_WORKERS} workers in a {_FAMILY_SIZE}-member family "
        f"took {turn_s:.1f} s (limit {_MAX_BURST_TURN_S:.0f} s)"
    )
