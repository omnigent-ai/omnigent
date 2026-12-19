"""E2E: a large session snapshot is encoded without FastAPI's pure-Python encoder.

``GET /v1/sessions/{id}`` returns the session with its latest 100 committed items,
and tool output makes those items large: production snapshots of 2.5 MB and more
are common, re-fetched every few seconds by pollers. FastAPI encodes a route's
returned model with ``jsonable_encoder``, a Python walk of every nested value on
the event loop, which for a snapshot that size holds every other request and
socket message for tens of milliseconds.

This boots a real ``omnigent server`` on SQLite, creates a session from an
uploaded bundle and appends 100 large items (about 2.5 MB of snapshot). A server
bootstrap, identical on every branch, wraps the ``jsonable_encoder`` that FastAPI's
request handler calls with a recorder that calls straight through, and records the
type of every model it encodes per HTTP request.

After a warm-up read, every snapshot read must send the session exactly as before:
all 100 items in order, ``Cache-Control: no-store``, ``application/json`` and a
correct ``Content-Length``. And it must not hand the snapshot model to
``jsonable_encoder``. The test also prints the event loop's CPU per read.

Run:
    uv run --no-sync pytest tests/e2e/test_session_snapshot_encoding_e2e.py -v -s
"""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import yaml

from omnigent.runner.identity import OMNIGENT_INTERNAL_WS_ORIGIN
from tests._helpers.compat import (
    COMPAT_SERVER_VERSION_ENV,
    compat_server_python,
    meets_min_server_version,
)
from tests._helpers.server_runner import server_runner
from tests._helpers.session import bundle_files, post_session_bundle

pytestmark = pytest.mark.min_server_version("0.27.0")

_REPO = Path(__file__).resolve().parents[2]
_MIN_SERVER_VERSION = "0.27.0"
_ROUTE = "/v1/sessions/{session_id}"
# The snapshot carries the latest 100 items; tool output makes each one large.
_ITEMS = 120
_OUTPUT_BYTES = 72_000
_MIN_BODY_BYTES = 2_000_000
_READS = 3

_RECORD_ENCODER_BOOTSTRAP = """
import contextvars
import json
import os

import fastapi.routing
import starlette.routing

_RECORDS_FILE = os.environ["E2E_ENCODER_RECORDS_FILE"]
_request = contextvars.ContextVar("e2e_encoded_models", default=None)
_jsonable_encoder = fastapi.routing.jsonable_encoder


def _recording_jsonable_encoder(obj, *args, **kwargs):
    encoded = _request.get()
    if encoded is not None:
        encoded.append(type(obj).__name__)
    return _jsonable_encoder(obj, *args, **kwargs)


fastapi.routing.jsonable_encoder = _recording_jsonable_encoder


def _route_path(route, scope):
    # Newer fastapi serves included routers through the original route object, whose
    # path lacks the include prefix; the prefixed path rides the effective context.
    effective = (scope.get("fastapi") or {}).get("effective_route_context")
    if getattr(effective, "original_route", None) is route and effective.path:
        return effective.path
    return route.path


def _recording(handle):
    async def _handle_recording(self, scope, receive, send):
        if scope["type"] != "http" or _request.get() is not None:
            return await handle(self, scope, receive, send)
        encoded = []
        token = _request.set(encoded)
        try:
            await handle(self, scope, receive, send)
        finally:
            _request.reset(token)
            route = _route_path(self, scope)
            row = {"method": scope["method"], "route": route, "encoded": encoded}
            with open(_RECORDS_FILE, "a") as records:
                records.write(json.dumps(row) + "\\n")

    return _handle_recording


# Older fastapi dispatches API routes through Starlette's Route.handle; newer
# fastapi overrides it on APIRoute and skips Starlette's for included routes.
starlette.routing.Route.handle = _recording(starlette.routing.Route.handle)
if "handle" in vars(fastapi.routing.APIRoute):
    fastapi.routing.APIRoute.handle = _recording(fastapi.routing.APIRoute.handle)

from omnigent.cli import main

main()
"""


@dataclass(frozen=True)
class Read:
    """One snapshot read: the response and the models its handler JSON-encoded in Python."""

    status: int
    headers: dict[str, str]
    body: bytes
    encoded: list[str]
    loop_cpu_s: float | None


def _spec(name: str) -> dict[str, object]:
    return {
        "spec_version": 1,
        "name": name,
        "prompt": "Answer the user.",
        "executor": {
            "type": "omnigent",
            "model": "gpt-4o",
            "config": {"harness": "openai-agents"},
            "auth": {"type": "api_key", "api_key": "unused", "base_url": "http://127.0.0.1:9/v1"},
        },
    }


def _seed_history(database_uri: str, session_id: str) -> list[str]:
    """Append a long tool-using history straight into the server's store; return its ids."""
    from omnigent.entities import (
        FunctionCallData,
        FunctionCallOutputData,
        MessageData,
        NewConversationItem,
    )
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )

    store = SqlAlchemyConversationStore(database_uri)
    output = ("line of tool output — résumé ✓ " * (_OUTPUT_BYTES // 32))[:_OUTPUT_BYTES]
    items: list[NewConversationItem] = []
    for index in range(_ITEMS):
        turn = f"resp_{index // 3}"
        if index % 3 == 0:
            data: object = MessageData(
                role="user", content=[{"type": "input_text", "text": f"step {index}: «go»"}]
            )
            items.append(NewConversationItem(type="message", response_id=turn, data=data))
        elif index % 3 == 1:
            data = FunctionCallData(
                agent="assistant",
                name="sys_os_read",
                arguments=json.dumps({"path": f"src/module_{index}.py"}),
                call_id=f"call_{index}",
            )
            items.append(NewConversationItem(type="function_call", response_id=turn, data=data))
        else:
            data = FunctionCallOutputData(call_id=f"call_{index - 1}", output=output)
            items.append(
                NewConversationItem(type="function_call_output", response_id=turn, data=data)
            )
    stored = []
    for start in range(0, len(items), 40):
        stored.extend(store.append(session_id, items[start : start + 40]))
    return [item.id for item in stored]


def _main_thread_cpu_s(pid: int) -> float | None:
    """The server's event-loop thread CPU, where ``/proc`` exposes it."""
    stat = Path(f"/proc/{pid}/task/{pid}/stat")
    if not stat.exists():
        return None
    fields = stat.read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


def _records(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _snapshot_records(path: Path, start: int) -> tuple[list[dict[str, object]], int]:
    """Wait for a snapshot read's record past *start*; the server writes it after the body.

    :returns: The snapshot-read records past *start*, and the record count to start from next.
    """
    deadline = time.monotonic() + 10.0
    while True:
        records = _records(path)
        rows = [
            row for row in records[start:] if row["method"] == "GET" and row["route"] == _ROUTE
        ]
        if rows or time.monotonic() > deadline:
            return rows, len(records)
        time.sleep(0.01)


@pytest.fixture(scope="module")
def reads(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[list[Read], list[str]]]:
    """Read one large session's snapshot repeatedly; the tests judge the reads."""
    # The module fixture is set up before the marker's autouse skip runs.
    compat_version = os.environ.get(COMPAT_SERVER_VERSION_ENV) or "0"
    if compat_server_python() is not None and not meets_min_server_version(
        compat_version, _MIN_SERVER_VERSION
    ):
        pytest.skip(f"pinned server {compat_version} predates the pydantic snapshot encoding")
    root = tmp_path_factory.mktemp("snapshot-encoding")
    records_file = root / "encoded-models.jsonl"
    with (
        server_runner(
            root / "stack",
            server_bootstrap=_RECORD_ENCODER_BOOTSTRAP,
            server_env={"E2E_ENCODER_RECORDS_FILE": str(records_file)},
            server_cwd=_REPO,
        ) as stack,
        httpx.Client(base_url=stack.base_url, trust_env=False, timeout=120.0) as client,
    ):
        name = f"snapshot-encoding-{uuid.uuid4().hex[:6]}"
        created = post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": yaml.safe_dump(_spec(name)).encode()}),
            headers={"Origin": OMNIGENT_INTERNAL_WS_ORIGIN},
        )
        created.raise_for_status()
        session_id = str(created.json()["session_id"])
        item_ids = _seed_history(stack.database_uri, session_id)
        assert stack.server is not None
        client.get(f"/v1/sessions/{session_id}").raise_for_status()  # warm the agent cache
        _, start = _snapshot_records(records_file, 0)
        measured = []
        for _ in range(_READS):
            before = _main_thread_cpu_s(stack.server.pid)
            response = client.get(f"/v1/sessions/{session_id}")
            after = _main_thread_cpu_s(stack.server.pid)
            rows, start = _snapshot_records(records_file, start)
            assert len(rows) == 1, rows
            measured.append(
                Read(
                    status=response.status_code,
                    headers={key.lower(): value for key, value in response.headers.items()},
                    body=response.content,
                    encoded=list(rows[0]["encoded"]),  # type: ignore[call-overload]
                    loop_cpu_s=None if before is None or after is None else after - before,
                )
            )
        for read in measured:
            print(
                json.dumps(
                    {
                        "session_snapshot_read": {
                            "bytes": len(read.body),
                            "encoded_in_python": read.encoded,
                            "loop_cpu_ms": None
                            if read.loop_cpu_s is None
                            else round(1000 * read.loop_cpu_s, 1),
                        }
                    }
                )
            )
        yield measured, item_ids


def test_the_snapshot_sends_every_latest_item_in_order(
    reads: tuple[list[Read], list[str]],
) -> None:
    """Each read returns the session with its latest 100 items, oldest first."""
    measured, item_ids = reads
    for read in measured:
        assert read.status == 200, read.body[:300]
        assert len(read.body) >= _MIN_BODY_BYTES, len(read.body)
        snapshot = json.loads(read.body)
        assert [item["id"] for item in snapshot["items"]] == item_ids[-100:]
        assert snapshot["harness"] == "openai-agents", snapshot["harness"]
    assert len({read.body for read in measured}) == 1, "reads of an idle session differ"


def test_the_snapshot_keeps_its_headers(reads: tuple[list[Read], list[str]]) -> None:
    """The response carries the same cache, type and length headers as before."""
    measured, _ = reads
    for read in measured:
        assert read.headers["cache-control"] == "no-store", read.headers
        assert read.headers["content-type"] == "application/json", read.headers
        assert int(read.headers["content-length"]) == len(read.body), read.headers


def test_the_snapshot_is_not_encoded_by_fastapis_python_encoder(
    reads: tuple[list[Read], list[str]],
) -> None:
    """The handler never walks the snapshot model through ``jsonable_encoder``."""
    measured, _ = reads
    for read in measured:
        assert "SessionResponse" not in read.encoded, (
            f"GET {_ROUTE} encoded its {len(read.body):,}-byte snapshot with FastAPI's "
            f"pure-Python jsonable_encoder on the event loop: {read.encoded}"
        )
