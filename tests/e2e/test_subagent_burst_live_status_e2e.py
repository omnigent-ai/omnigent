"""E2E: a burst of sub-agent status changes doesn't delay their stored status.

Every status change of a sub-agent queues two jobs on the server's live-state
worker: a fan-out that reads the child and publishes its summary to the
parent's stream, and the write of the child's ``live_status`` column, which is
what every other replica reads. Both ran on one ordered worker, so when many
children changed status together each child's status write waited behind
every fan-out queued before it. The fan-out reads the child's newest messages,
which is slow on a large workspace, so the stored status of the last children
in a burst landed seconds after their idle edge.

The server is real and nothing is slowed or stubbed. Eight imported sessions
hold 40,000 items. A parent gets 25 children through the real create API, each
with a few messages through the real events API. All children report
``running``, then all report ``idle`` at once through the events API, as the
claude-native forwarder does. Each child's stored ``live_status`` must reach ``idle``
within a second of its idle report, and the family must end in the same state:
every child stored and listed as idle with its newest message as preview.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_subagent_burst_live_status_e2e.py -v -s
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.db.enum_codecs import decode_session_live_status
from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from omnigent.util.uuid import uuid_to_bytes
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_OTHER_SESSIONS = 8
_ITEMS_PER_OTHER_SESSION = 5_000
_CHILDREN = 25
_MESSAGES_PER_CHILD = 5
# A status write is one small UPDATE; only queueing behind other work delays it.
_MAX_STORE_LAG_S = 1.0
_SETTLE_TIMEOUT_S = 240.0
_INTERNAL = {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}


def _bundle() -> bytes:
    """A minimal agent bundle for the parent and its children."""
    config = {
        "spec_version": 1,
        "name": "orchestrator",
        "prompt": "Delegate the work to workers.",
        "executor": {
            "type": "omnigent",
            "model": "orchestrator",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }
    return bundle_files({"config.yaml": yaml.safe_dump(config).encode()})


def _import_items(session: int) -> list[dict[str, object]]:
    """A long imported transcript of alternating user and assistant messages."""
    items: list[dict[str, object]] = []
    for index in range(_ITEMS_PER_OTHER_SESSION):
        data: dict[str, object] = {"role": "user", "content": [{"type": "input_text"}]}
        if index % 2:
            data = {"role": "assistant", "agent": "worker", "content": [{"type": "output_text"}]}
        data["content"][0]["text"] = f"session {session} turn {index}"  # type: ignore[index]
        items.append(
            {"type": "message", "response_id": f"resp_{session}_{index // 2}", "data": data}
        )
    return items


def _child_message(child: int, index: int) -> dict[str, object]:
    """One assistant message posted to a child through the events API."""
    return {
        "type": "external_conversation_item",
        "data": {
            "item_type": "message",
            "response_id": f"resp_child_{child}_{index}",
            "item_data": {
                "role": "assistant",
                "agent": "worker",
                "content": [{"type": "output_text", "text": f"child {child} message {index}"}],
            },
        },
    }


def _running() -> dict[str, object]:
    """A native harness's report that one child started a turn."""
    return {"type": "external_session_status", "data": {"status": "running"}}


def _idle() -> dict[str, object]:
    """The claude-native forwarder's report that one sub-agent went idle."""
    return {"type": "subagent.status", "data": {"idle": True}}


def _stored_statuses(db: Path, child_ids: list[str]) -> dict[str, str | None]:
    """Read each child's ``live_status`` column, as another replica would."""
    by_key = {uuid_to_bytes(child_id): child_id for child_id in child_ids}
    marks = ",".join("?" * len(by_key))
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30.0) as conn:
        rows = conn.execute(
            f"SELECT id, live_status FROM omnigent_conversation_metadata WHERE id IN ({marks})",
            list(by_key),
        ).fetchall()
    stored: dict[str, str | None] = dict.fromkeys(child_ids)
    for key, code in rows:
        stored[by_key[bytes(key)]] = None if code is None else decode_session_live_status(code)
    return stored


def _wait_stored(
    db: Path, child_ids: list[str], status: str, timeout_s: float
) -> dict[str, float]:
    """Poll the stored statuses; return when each child first stored *status*."""
    landed: dict[str, float] = {}
    deadline = time.monotonic() + timeout_s
    while len(landed) < len(child_ids) and time.monotonic() < deadline:
        now = time.monotonic()
        for child_id, stored in _stored_statuses(db, child_ids).items():
            if stored == status and child_id not in landed:
                landed[child_id] = now
        time.sleep(0.02)
    return landed


@pytest.mark.min_server_version("0.27.0")
def test_subagent_status_burst_lands_promptly(tmp_path: Path) -> None:
    bundle = _bundle()
    root = tmp_path / "stack"
    db = root / "chat.db"
    with (
        server_runner(root, server_cwd=_REPO) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as client,
    ):

        def import_session(session: int) -> str:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as own:
                response = own.post(
                    "/v1/imports",
                    json={
                        "source": "claude",
                        "external_session_id": f"e2e-burst-{session}-{uuid.uuid4().hex}",
                        "items": _import_items(session),
                    },
                )
                return f"{response.status_code} {response.text[:300]}"

        with ThreadPoolExecutor(4) as pool:
            imported = list(pool.map(import_session, range(_OTHER_SESSIONS)))
        assert all(result.startswith("201 ") for result in imported), imported

        parent = post_session_bundle(client.post, "/v1/sessions", bundle, headers=_INTERNAL)
        assert parent.status_code == 201, parent.text[:500]
        parent_id = str(parent.json()["session_id"])
        child_ids: list[str] = []
        for child in range(_CHILDREN):
            metadata = {"parent_session_id": parent_id, "title": f"worker:w-{child}"}
            created = post_session_bundle(
                client.post, "/v1/sessions", bundle, metadata=metadata, headers=_INTERNAL
            )
            assert created.status_code == 201, created.text[:500]
            child_ids.append(str(created.json()["session_id"]))

        def post_event(child: int, event: dict[str, object]) -> tuple[int, float]:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as own:
                response = own.post(
                    f"/v1/sessions/{child_ids[child]}/events", json=event, headers=_INTERNAL
                )
                return response.status_code, time.monotonic()

        def post_messages(child: int) -> list[int]:
            return [
                post_event(child, _child_message(child, index))[0]
                for index in range(_MESSAGES_PER_CHILD)
            ]

        with ThreadPoolExecutor(_CHILDREN) as pool:
            per_child = list(pool.map(post_messages, range(_CHILDREN)))
        posted = {code for codes in per_child for code in codes}
        assert posted <= {200, 201, 202}, sorted(posted)

        # Every child starts a turn; wait until all of it is stored and drained.
        with ThreadPoolExecutor(_CHILDREN) as pool:
            started = list(pool.map(lambda c: post_event(c, _running()), range(_CHILDREN)))
        assert {code for code, _ in started} <= {200, 201, 202}, started
        running = _wait_stored(db, child_ids, "running", _SETTLE_TIMEOUT_S)
        assert len(running) == _CHILDREN, f"only {len(running)} children stored running"

        # The burst: every child finishes at once.
        with ThreadPoolExecutor(_CHILDREN) as pool:
            finished = list(pool.map(lambda c: post_event(c, _idle()), range(_CHILDREN)))
        assert {code for code, _ in finished} <= {200, 201, 202}, finished
        idle = _wait_stored(db, child_ids, "idle", _SETTLE_TIMEOUT_S)

        listing = client.get(f"/v1/sessions/{parent_id}/child_sessions", params={"limit": 100})

    lags = {
        child_id: idle[child_id] - finished[child][1]
        for child, child_id in enumerate(child_ids)
        if child_id in idle
    }
    ordered = sorted(lags.values())
    print(
        json.dumps(
            {
                "children": _CHILDREN,
                "stored_idle": len(idle),
                "store_lag_s_p50": round(ordered[len(ordered) // 2], 3) if ordered else None,
                "store_lag_s_max": round(ordered[-1], 3) if ordered else None,
            }
        )
    )
    problems = []
    if len(idle) != _CHILDREN:
        problems.append(f"only {len(idle)} of {_CHILDREN} children stored idle")
    late = {child_id: round(lag, 3) for child_id, lag in lags.items() if lag > _MAX_STORE_LAG_S}
    if late:
        problems.append(
            f"{len(late)} of {_CHILDREN} children stored idle more than "
            f"{_MAX_STORE_LAG_S:.0f} s after their idle report: {late}"
        )
    # Same final family state: every child listed idle with its newest message.
    assert listing.status_code == 200, listing.text[:500]
    rows = {row["id"]: row for row in listing.json()["data"]}
    expected = {
        child_id: (False, f"child {child} message {_MESSAGES_PER_CHILD - 1}")
        for child, child_id in enumerate(child_ids)
    }
    listed = {
        child_id: (row.get("busy"), row.get("last_message_preview"))
        for child_id, row in rows.items()
    }
    if listed != expected:
        problems.append(f"listing {listed} != {expected}")
    assert not problems, "\n\n".join(problems)
