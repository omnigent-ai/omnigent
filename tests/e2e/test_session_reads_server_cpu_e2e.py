"""E2E server-CPU budget: the session read behind nearly every session request.

Nearly every request about a session authorizes it first, and authorizing reads the
session: its row, its metadata row and its labels. The session-updates stream reads
its watched sessions the same way in bulk. Each read is a few primary-key statements,
so what it costs is mostly the server building and running them, not the database.

This boots a real ``omnigent server`` on SQLite, seeds ``SESSIONS`` sessions with
labels and metadata through the store, and reads them round-robin with
``GET /v1/sessions/{id}/labels``, a route that does that read and little else. It
counts the instructions every server thread retires over each batch of requests
(:mod:`tests._helpers.instruction_count`). The control is batches of bare
``GET /health``, which reads no store, counted the same way before and after each
read batch. The budget is a read batch's cost in control batches:

    instructions per read batch / instructions per control batch

Correctness always runs: every session's labels come back, a missing session is a
404, the snapshot carries the session's metadata, and a session-updates ``watch``
returns every watched session with its labels.

The budget is a constant, identical on every branch, and runs only with
``OMNIGENT_CPU_BUDGETS=1`` where ``perf_event_open`` may count the server's threads:

    OMNIGENT_CPU_BUDGETS=1 .venv/bin/python -m pytest \\
        tests/e2e/test_session_reads_server_cpu_e2e.py -q -s
"""

from __future__ import annotations

import json
import os
import statistics
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from websockets.sync.client import connect

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.cpu_budget import requires_cpu_budgets, server_pid
from tests._helpers.instruction_count import count_process, instruction_counting_unavailable
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="reads /proc for the server's pid and counts its instructions",
    ),
    pytest.mark.timeout(600),
    pytest.mark.min_server_version("0.26.0"),
]

SESSIONS = 50
LABELS_PER_SESSION = 5
READ_PATH = "/v1/sessions/{session_id}/labels"
CONTROL_PATH = "/health"
REQUESTS_PER_BATCH = 200
BATCHES = 3
WARMUP_REQUESTS = 200

# A read batch's instructions in /health batches: per-call statement builds and ORM
# loads measured 5.7-6.7, statements built once 3.3-3.6.
INSTRUCTION_RATIO_BUDGET = 4.5


@dataclass(frozen=True)
class _Server:
    base_url: str
    pid: int
    session_ids: list[str]


def _labels(index: int) -> dict[str, str]:
    return {f"example.label-{key}": f"value-{index}-{key}" for key in range(LABELS_PER_SESSION)}


@contextmanager
def _server(tmp_path: Path) -> Iterator[_Server]:
    root = tmp_path / "server"
    with isolated_local_server(root) as base_url:
        db_path = root / "chat.db"
        store = SqlAlchemyConversationStore(f"sqlite:///{db_path}")
        session_ids = [
            store.create_conversation(
                title=f"session {index}",
                agent_id=uuid4().hex,
                runner_id=f"runner-{index % 5}",
                workspace="/workspace/project",
                git_branch="main",
                labels=_labels(index),
            ).id
            for index in range(SESSIONS)
        ]
        yield _Server(base_url=base_url, pid=server_pid(db_path), session_ids=session_ids)


def _batch_instructions(server: _Server, client: httpx.Client, path: str) -> int:
    def run() -> None:
        for index in range(REQUESTS_PER_BATCH):
            session_id = server.session_ids[index % SESSIONS]
            client.get(path.format(session_id=session_id)).raise_for_status()

    counts, _ = count_process(server.pid, run)
    return counts.instructions


def test_session_reads_return_each_session(tmp_path: Path) -> None:
    with (
        _server(tmp_path) as server,
        httpx.Client(base_url=server.base_url, trust_env=False, timeout=30) as client,
    ):
        for index, session_id in enumerate(server.session_ids):
            response = client.get(READ_PATH.format(session_id=session_id))
            assert response.status_code == 200, response.text
            assert _labels(index).items() <= response.json()["labels"].items(), response.json()
        missing = client.get(READ_PATH.format(session_id=uuid4().hex))
        assert missing.status_code == 404, missing.text

        snapshot = client.get(
            f"/v1/sessions/{server.session_ids[1]}",
            params={"include_items": "false", "include_liveness": "false"},
        )
        assert snapshot.status_code == 200, snapshot.text
        body = snapshot.json()
        assert (body["title"], body["workspace"], body["git_branch"]) == (
            "session 1",
            "/workspace/project",
            "main",
        ), body

        websocket_url = "ws" + server.base_url.removeprefix("http") + "/v1/sessions/updates"
        with connect(websocket_url) as socket:
            socket.send(json.dumps({"type": "watch", "session_ids": server.session_ids}))
            deadline = time.monotonic() + 30
            while True:
                frame = json.loads(socket.recv(timeout=max(deadline - time.monotonic(), 0.1)))
                if frame.get("type") == "snapshot":
                    break
        watched = {item["id"]: item for item in frame["items"]}
        assert set(watched) == set(server.session_ids), sorted(watched)
        for index, session_id in enumerate(server.session_ids):
            assert watched[session_id]["title"] == f"session {index}", watched[session_id]
            assert _labels(index).items() <= watched[session_id]["labels"].items(), watched[
                session_id
            ]


@requires_cpu_budgets
def test_session_read_server_cpu(tmp_path: Path) -> None:
    with _server(tmp_path) as server:
        unavailable = instruction_counting_unavailable(server.pid)
        if unavailable is not None:
            pytest.skip(f"cannot count server instructions: {unavailable}")
        with httpx.Client(base_url=server.base_url, trust_env=False, timeout=30) as client:
            for index in range(WARMUP_REQUESTS):
                session_id = server.session_ids[index % SESSIONS]
                client.get(READ_PATH.format(session_id=session_id)).raise_for_status()
                client.get(CONTROL_PATH).raise_for_status()
            controls = [_batch_instructions(server, client, CONTROL_PATH)]
            reads = []
            for _ in range(BATCHES):
                reads.append(_batch_instructions(server, client, READ_PATH))
                controls.append(_batch_instructions(server, client, CONTROL_PATH))
    ratios = [
        read / statistics.mean(controls[index : index + 2]) for index, read in enumerate(reads)
    ]
    ratio = statistics.median(ratios)
    print(
        json.dumps(
            {
                "ratio": round(ratio, 3),
                "ratios": [round(value, 3) for value in ratios],
                "budget": INSTRUCTION_RATIO_BUDGET,
                "read_instructions": reads,
                "control_instructions": controls,
                "loadavg": [round(value, 1) for value in os.getloadavg()],
            }
        )
    )
    assert ratio <= INSTRUCTION_RATIO_BUDGET, (
        f"{REQUESTS_PER_BATCH} session reads cost {ratio:.2f} batches of {CONTROL_PATH} "
        f"(budget {INSTRUCTION_RATIO_BUDGET})"
    )
