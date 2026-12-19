"""E2E: board pages fill in their cards without making cyclic garbage per page.

Every open board tab polls its stage pages. Each page of up to 50 cards fills in its
cards' newest linked sessions, capped link totals and open asks with one batched
statement per kind. Building those statements afresh for every page leaves thousands
of cyclic SQLAlchemy objects (subquery column proxies and annotations) per page, so
polling tabs keep the server's collector busy and trigger frequent full collections,
each of which holds the GIL while it walks the heap.

This boots a real ``omnigent server`` on SQLite with the factory on and opts a project
in. Through the API it seeds a 50-card stage whose cards link to real sessions (one of
them archived) and to sessions that no longer exist, with open asks on some cards. It
then fetches the stage page repeatedly, as a polling tab does. A test-owned
``gc.callbacks`` counter in the server (identical on every branch) totals the objects
the collector frees; the test forces a full collection at both edges of the window, so
the total is the cyclic garbage the window's page fetches left behind.

Correctness always runs: every card shows its newest three links in order, its exact
link total, and its open ask. The garbage budget counts objects, not time, so it does
not depend on the machine and always runs.
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server

pytestmark = [
    pytest.mark.min_server_version("0.26.0"),
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX server process"),
]

CARDS = 50
# Links per card cycle through these counts: none, fewer than, exactly and more than the
# three a card shows.
LINK_COUNTS = (0, 1, 3, 5, 2, 4)
ASK_EVERY = 5
WARM_PAGES = 5
MEASURED_PAGES = 20
# Cyclic objects the server's collector frees per measured page fetch, from every source.
CYCLIC_GARBAGE_BUDGET_PER_PAGE = 500

_PROBE_ENV = "BOARD_GC_PROBE_DIR"

# Test-owned collector counter and snapshot channel, run before the CLI on every branch.
_GC_PROBE_BOOTSTRAP = r"""
import gc as _gc
import json as _json
import os as _os
import threading as _threading
import time as _time

_probe_dir = _os.environ["BOARD_GC_PROBE_DIR"]
_collected = [0, 0, 0]
_collections = [0, 0, 0]


def _on_gc(phase, info):
    if phase == "stop":
        _collections[info["generation"]] += 1
        _collected[info["generation"]] += info["collected"]


def _serve():
    while True:
        _time.sleep(0.02)
        for name in sorted(_os.listdir(_probe_dir)):
            if not (name.startswith("req-") and name.endswith(".json")):
                continue
            _os.unlink(_os.path.join(_probe_dir, name))
            _gc.collect()
            path = _os.path.join(_probe_dir, "snap-" + name[4:])
            with open(path + ".tmp", "w") as out:
                _json.dump({"collected": _collected, "collections": _collections}, out)
            _os.replace(path + ".tmp", path)


_gc.callbacks.append(_on_gc)
_threading.Thread(target=_serve, name="test-board-gc-probe", daemon=True).start()

from omnigent.cli import main

main()
"""


class _GcProbe:
    """Ask the server for a full collection, then its collector totals."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._sequence = 0

    def collect(self) -> dict[str, list[int]]:
        self._sequence += 1
        label = f"{self._sequence:03d}.json"
        request = self.directory / f"req-{label}"
        request.with_suffix(".tmp").write_text("{}")
        os.replace(request.with_suffix(".tmp"), request)
        answer = self.directory / f"snap-{label}"
        deadline = time.monotonic() + 60
        while not answer.exists():
            assert time.monotonic() < deadline, "server GC probe did not answer"
            time.sleep(0.02)
        return json.loads(answer.read_text())


def _agent_yaml(path: Path) -> Path:
    path.write_text(
        yaml.safe_dump(
            {
                "name": "board-card-agent",
                "prompt": "You are a terse test assistant.",
                "executor": {
                    "harness": "openai-agents",
                    "model": "board-card-model",
                    "profile": "",
                    "auth": {
                        "type": "api_key",
                        "api_key": "unused-key",
                        "base_url": "http://127.0.0.1:9/v1",
                    },
                },
            }
        )
    )
    return path


def _ok(response: httpx.Response) -> Any:
    assert response.status_code in (200, 201), (response.request.url, response.text)
    return response.json()


def _seed_board(
    client: httpx.Client, host: Host, workspace: Path
) -> tuple[str, dict[str, dict[str, Any]], list[str]]:
    """Seed a 50-card stage; return the project, each card's expected status and the
    real sessions, the last of them archived."""
    project = _ok(
        client.post(
            "/v1/projects",
            json={
                "name": "Card reads",
                "factory_enabled": True,
                "config": {"host_id": host.host_id, "workspace": str(workspace)},
            },
        )
    )
    project_id = project["id"]
    _ok(client.put(f"/v1/projects/{project_id}/factory", json={"enabled": True}))
    agent_id = next(
        agent["id"]
        for agent in _ok(client.get("/v1/agents", params={"limit": 100}))["data"]
        if agent["name"] == "board-card-agent"
    )
    sessions = [
        _ok(
            client.post(
                "/v1/sessions",
                json={"agent_id": agent_id, "project_id": project_id, "title": f"Agent {index}"},
            )
        )["id"]
        for index in range(3)
    ]
    _ok(client.patch(f"/v1/sessions/{sessions[2]}", json={"archived": True}))
    tickets = f"/v1/projects/{project_id}/tickets"
    expected: dict[str, dict[str, Any]] = {}
    for index in range(CARDS):
        asks = index % ASK_EVERY == 0
        labels = [{"key": "needs-human", "value": "question"}] if asks else []
        ticket_id = _ok(client.post(tickets, json={"title": f"Card {index}", "labels": labels}))[
            "id"
        ]
        count = LINK_COUNTS[index % len(LINK_COUNTS)]
        # Real sessions first on some cards, so they are older than the missing ones. Links
        # made in the same second tie on created_at, so each real session also links to
        # cards with at most three links, where it always shows: the archived one alone on
        # every one-link card, the other two together on three-link cards.
        linked = [sessions[(index + 1 + k) % 3] for k in range(min(index % 4, count))]
        linked += [uuid.uuid4().hex for _ in range(count - len(linked))]
        for session_id in linked:
            _ok(client.put(f"{tickets}/{ticket_id}/sessions/{session_id}", json={}))
        links = _ok(client.get(f"{tickets}/{ticket_id}/sessions", params={"limit": 50}))["data"]
        assert len(links) == count
        newest = sorted(links, key=lambda link: (link["created_at"], link["session_id"]))
        expected[ticket_id] = {
            "agents": [link["session_id"] for link in reversed(newest)][:3],
            "agents_total": count,
            "asks": asks,
        }
    return project_id, expected, sessions


def _check_page(page: dict[str, Any], expected: dict[str, dict[str, Any]]) -> None:
    cards = {row["id"]: row for row in page["data"]}
    assert set(cards) == set(expected)
    for ticket_id, want in expected.items():
        status = cards[ticket_id]["card_status"]
        assert [agent["session_id"] for agent in status["agents"]] == want["agents"]
        assert status["agents_total"] == want["agents_total"]
        assert status["agents_total_capped"] is False
        assert (cards[ticket_id]["ask"] is not None) == want["asks"]


def test_board_stage_pages_fill_cards_without_per_page_cyclic_garbage(tmp_path: Path) -> None:
    probe_dir = tmp_path / "gc-probe"
    probe_dir.mkdir()
    agent = _agent_yaml(tmp_path / "agent.yaml")
    with (
        isolated_local_server(
            tmp_path / "server",
            bootstrap=_GC_PROBE_BOOTSTRAP,
            env={_PROBE_ENV: str(probe_dir), "OMNIGENT_FEATURES": "factory"},
            extra_args=["--agent", str(agent)],
        ) as base_url,
        isolated_host(tmp_path / "host", base_url) as host,
        httpx.Client(base_url=base_url, timeout=60, trust_env=False) as client,
    ):
        host.wait_online(client, timeout=180)
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        project_id, expected, sessions = _seed_board(client, host, workspace)
        page_path = f"/v1/projects/{project_id}/tickets"
        params = {"stage_id": "open", "limit": CARDS}
        first = _ok(client.get(page_path, params=params))
        _check_page(first, expected)
        shown = [agent for row in first["data"] for agent in row["card_status"]["agents"]]
        # Real sessions, the archived one included, are named; links to missing ones are not.
        assert all(agent["redacted"] == (agent["session_id"] not in sessions) for agent in shown)
        assert set(sessions) <= {agent["session_id"] for agent in shown}
        for _ in range(WARM_PAGES):
            _ok(client.get(page_path, params=params))

        probe = _GcProbe(probe_dir)
        before = probe.collect()
        pages = [_ok(client.get(page_path, params=params)) for _ in range(MEASURED_PAGES)]
        after = probe.collect()

    for page in pages:
        _check_page(page, expected)
    collected = [
        end - start for start, end in zip(before["collected"], after["collected"], strict=True)
    ]
    full = after["collections"][2] - before["collections"][2]
    per_page = sum(collected) / MEASURED_PAGES
    print(
        f"BOARD_CARD_GC pages={MEASURED_PAGES} cards={CARDS} collected_by_generation={collected} "
        f"full_collections={full} cyclic_garbage_per_page={per_page:.0f} "
        f"budget={CYCLIC_GARBAGE_BUDGET_PER_PAGE}"
    )
    assert per_page <= CYCLIC_GARBAGE_BUDGET_PER_PAGE, (
        f"each 50-card board page left {per_page:.0f} cyclic objects for the collector "
        f"(budget {CYCLIC_GARBAGE_BUDGET_PER_PAGE}); its card reads rebuild per-card "
        "statements on every page"
    )
