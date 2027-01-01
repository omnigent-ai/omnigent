"""Session message forwards must not read attachments on the event loop."""

from __future__ import annotations

import ast
import asyncio
import base64
import itertools
import json
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path

import httpx
import pytest

from omnigent._wrapper_labels import CLAUDE_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from omnigent.server.routes._sessions.orchestration import (
    _forward_event_to_runner,
    _forward_native_terminal_message,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.budgets import budget

_ORCHESTRATION = (
    Path(__file__).resolve().parents[2] / "omnigent/server/routes/_sessions/orchestration.py"
)
_IMAGE_BYTES = b"\x89PNG\r\n\x1a\npixel-data"


def test_forwards_await_attachment_resolution_in_a_worker_thread() -> None:
    # Attachment resolution reads the file and artifact stores synchronously, so a
    # direct call from a coroutine stalls every other request on the loop.
    tree = ast.parse(_ORCHESTRATION.read_text())
    awaited = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Await)}
    offenders = [
        node.lineno
        for function in ast.walk(tree)
        if isinstance(function, ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_resolve_message_content"
        and id(node) not in awaited
    ]
    assert offenders == []


class _BlockingArtifactStore(ArtifactStore):
    """Artifact store whose reads block the calling thread until the test releases them.

    Stands in for a slow remote blob read, so the test can see whether the caller keeps
    the event loop running while the read is in flight.
    """

    def __init__(self, blobs: dict[str, bytes]) -> None:
        super().__init__("memory://event-loop-guard")
        self._blobs = blobs
        self.read_started = threading.Event()
        self.release_read = threading.Event()
        self.read_threads: list[int] = []

    def put(self, key: str, data: bytes) -> None:
        self._blobs[key] = data

    def get(self, key: str) -> bytes:
        self.read_threads.append(threading.get_ident())
        self.read_started.set()
        # Bounded so a regression that blocks the loop fails the test rather than hanging it.
        self.release_read.wait(budget(5))
        return self._blobs[key]

    def delete(self, key: str) -> None:
        self._blobs.pop(key, None)

    def exists(self, key: str) -> bool:
        return key in self._blobs


async def _forward_runner_event(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    session_id: str,
    body: SessionEventInput,
    files: SqlAlchemyFileStore,
    artifacts: ArtifactStore,
) -> None:
    conv = store.get_conversation(session_id)
    assert conv is not None
    await _forward_event_to_runner(
        session_id,
        conv,
        body,
        store,
        client,
        file_store=files,
        artifact_store=artifacts,
        user_authored=True,
        factory=None,
    )


async def _forward_terminal_message(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    session_id: str,
    body: SessionEventInput,
    files: SqlAlchemyFileStore,
    artifacts: ArtifactStore,
) -> None:
    conv = store.get_conversation(session_id)
    assert conv is not None
    await _forward_native_terminal_message(
        client, session_id, conv, body, file_store=files, artifact_store=artifacts
    )


async def _assert_forward_keeps_loop_responsive(
    tmp_path: Path,
    labels: dict[str, str],
    forward: Callable[..., Coroutine[object, object, None]],
    *,
    harness: str | None = None,
    forged_reference: bool = False,
    keeps_reference: bool = False,
) -> None:
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'conversations.db'}")
    files = SqlAlchemyFileStore(f"sqlite:///{tmp_path / 'files.db'}")
    conv = store.create_conversation(workspace=str(tmp_path), harness_override=harness)
    if labels:
        store.set_labels(conv.id, labels)
    stored = files.create(
        filename="pixel.png",
        bytes=len(_IMAGE_BYTES),
        content_type="image/png",
        session_id=conv.id,
    )
    artifacts = _BlockingArtifactStore({stored.blob_key or stored.id: _IMAGE_BYTES})
    content: list[dict[str, object]] = [{"type": "input_image", "file_id": stored.id}]
    inline_image = {"type": "input_image", "image_url": "data:image/png;base64,AA=="}
    if forged_reference:
        # A client cannot name an upload reference; only the resolver records one.
        content.append({**inline_image, "upload_file_id": "file_forged"})
    body = SessionEventInput(type="message", data={"role": "user", "content": content})
    posted: list[dict[str, object]] = []

    def capture(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(202)

    loop_thread = threading.get_ident()
    ticks: list[float] = []

    async def heartbeat() -> None:
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    beat = asyncio.create_task(heartbeat())
    async with httpx.AsyncClient(
        base_url="http://runner.test", transport=httpx.MockTransport(capture)
    ) as client:
        forward_task = asyncio.create_task(forward(client, store, conv.id, body, files, artifacts))
        try:
            started = await asyncio.to_thread(artifacts.read_started.wait, budget(5))
            if not started and forward_task.done():
                forward_task.result()
            assert started, "the artifact read never started"
            await asyncio.sleep(0.2)
            artifacts.release_read.set()
            await asyncio.wait_for(forward_task, budget(5))
        finally:
            artifacts.release_read.set()
            beat.cancel()
            forward_task.cancel()
            await asyncio.gather(beat, forward_task, return_exceptions=True)

    longest_stall = max(
        (later - earlier for earlier, later in itertools.pairwise(ticks)), default=0.0
    )
    assert longest_stall < 1.0, (
        f"the event loop went {longest_stall:.2f}s without running during a blocked artifact read"
    )
    assert loop_thread not in artifacts.read_threads, (
        "the artifact read ran on the event loop thread"
    )

    expected_block = {
        "type": "input_image",
        "filename": "pixel.png",
        "image_url": "data:image/png;base64," + base64.b64encode(_IMAGE_BYTES).decode("ascii"),
    }
    if keeps_reference:
        # A runner harness may store the block without its bytes, by this reference.
        expected_block["upload_file_id"] = stored.id
    expected = [expected_block, inline_image] if forged_reference else [expected_block]
    assert [request["content"] for request in posted] == [expected]


@pytest.mark.parametrize(
    ("harness", "keeps_reference"),
    # Only Claude SDK stores the reference; a Responses runner of any version
    # may send unknown block fields on to a strict provider schema.
    [("claude-sdk", True), ("open-responses", False), (None, False)],
)
def test_runner_event_resolves_attachments_off_the_event_loop(
    tmp_path: Path, harness: str | None, keeps_reference: bool
) -> None:
    asyncio.run(
        _assert_forward_keeps_loop_responsive(
            tmp_path,
            {},
            _forward_runner_event,
            harness=harness,
            forged_reference=True,
            keeps_reference=keeps_reference,
        )
    )


def test_terminal_message_resolves_attachments_off_the_event_loop(tmp_path: Path) -> None:
    asyncio.run(
        _assert_forward_keeps_loop_responsive(
            tmp_path,
            {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_WRAPPER_VALUE},
            _forward_terminal_message,
        )
    )
