"""E2E: sub-agent previews stay fast when other sessions hold many items.

``GET /v1/sessions/{id}/child_sessions`` and every sub-agent status change read
each child's newest messages through one store query. That query ranked every
message of each child with a window function and joined the ranked keys back to
``conversation_items``. SQLite drove that join from every item in the
workspace, so reading the previews of ten children took tens of seconds once
other sessions held ~40k items. Each status change ran the same read on the
single live-state worker, so liveness and status writes queued behind it.

The server is real and nothing is slowed or stubbed. Eight imported sessions
hold 40,000 items. A parent session gets ten children through the real create
API, and each child gets 150 assistant messages through the real events API.
The parent's child listing must then answer in under a second, every time,
with each child's newest message as its preview.

Run:
    uv run --no-sync pytest \\
        tests/e2e/test_child_session_previews_with_large_workspace_e2e.py -v -s
"""

from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

_REPO = Path(__file__).resolve().parents[2]
_OTHER_SESSIONS = 8
_ITEMS_PER_OTHER_SESSION = 5_000
_CHILDREN = 10
_MESSAGES_PER_CHILD = 150
_LISTINGS = 3
# A listing of ten children reads at most 100 message rows. Main took tens of
# seconds here.
_MAX_LISTING_S = 1.0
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


@pytest.mark.min_server_version("0.26.0")
def test_child_previews_stay_fast_beside_a_large_workspace(tmp_path: Path) -> None:
    bundle = _bundle()
    with (
        server_runner(tmp_path / "stack", server_cwd=_REPO) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as client,
    ):

        def import_session(session: int) -> str:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as own:
                response = own.post(
                    "/v1/imports",
                    json={
                        "source": "claude",
                        "external_session_id": f"e2e-large-{session}-{uuid.uuid4().hex}",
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

        def post_messages(child: int) -> list[int]:
            with httpx.Client(base_url=stack.base_url, trust_env=False, timeout=300.0) as own:
                return [
                    own.post(
                        f"/v1/sessions/{child_ids[child]}/events",
                        json=_child_message(child, index),
                        headers=_INTERNAL,
                    ).status_code
                    for index in range(_MESSAGES_PER_CHILD)
                ]

        with ThreadPoolExecutor(_CHILDREN) as pool:
            per_child = list(pool.map(post_messages, range(_CHILDREN)))
        posted = [code for codes in per_child for code in codes]
        assert set(posted) <= {200, 201, 202}, sorted(set(posted))

        listing = f"/v1/sessions/{parent_id}/child_sessions"
        took_s: list[float] = []
        responses: list[httpx.Response] = []
        for _ in range(_LISTINGS):
            started = time.monotonic()
            responses.append(client.get(listing))
            took_s.append(time.monotonic() - started)

    print(json.dumps({"listing_s": [round(t, 3) for t in took_s]}))
    problems = []
    expected = {
        child_id: f"child {child} message {_MESSAGES_PER_CHILD - 1}"
        for child, child_id in enumerate(child_ids)
    }
    for i, (response, took) in enumerate(zip(responses, took_s, strict=True), start=1):
        if response.status_code != 200:
            problems.append(f"listing {i}: HTTP {response.status_code} {response.text[:300]}")
            continue
        # Positive evidence: every child is listed with its newest message as preview.
        previews = {row["id"]: row.get("last_message_preview") for row in response.json()["data"]}
        if previews != expected:
            problems.append(f"listing {i}: previews {previews} != {expected}")
        if took > _MAX_LISTING_S:
            problems.append(
                f"listing {i} of {_CHILDREN} children took {took:.2f} s "
                f"(budget {_MAX_LISTING_S:.0f} s) beside "
                f"{_OTHER_SESSIONS * _ITEMS_PER_OTHER_SESSION} items in other sessions"
            )
    assert not problems, "\n\n".join(problems)
