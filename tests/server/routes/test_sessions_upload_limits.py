"""Attachment upload type/size enforcement on POST /v1/sessions/{id}/resources/files."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.entities.conversation import ResourceEventData
from omnigent.errors import OmnigentError
from omnigent.harness_plugins import CLAUDE_NATIVE_CODING_AGENT
from omnigent.host.frames import HOST_CAPABILITIES, HostHelloFrame
from omnigent.inner.native_attachments import (
    CAP_FILESYSTEM_ATTACHMENTS,
    MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES,
    FilesystemAttachmentPolicy,
)
from omnigent.native.native_coding_agents import native_coding_agent_for_harness
from omnigent.runtime.content_resolver import (
    MAX_TEXT_UPLOAD_BYTES,
)
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes.sessions import create_sessions_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore


@pytest.fixture
def upload_client(db_uri: str, tmp_path) -> Iterator[tuple[TestClient, str]]:
    """A sessions route client with file + artifact stores and one session."""
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store.create(
        agent_id="087b7cb7ac30abf4debfaa578d052ec6",
        name="test-agent",
        bundle_location="087b7cb7ac30abf4debfaa578d052ec6/bundle",
    )
    conv = conversation_store.create_conversation(
        title="upload session", agent_id="087b7cb7ac30abf4debfaa578d052ec6"
    )
    # A Claude Code session, so filesystem types are accepted.
    conversation_store.set_labels(conv.id, CLAUDE_NATIVE_CODING_AGENT.presentation_labels)
    conversation_store.set_host_id(
        conv.id, "d75381f2c94b4e49a3c684946d4ddbc4", workspace=str(tmp_path)
    )
    host_registry = HostRegistry()
    host_registry.register(
        "d75381f2c94b4e49a3c684946d4ddbc4",
        Mock(),
        HostHelloFrame(
            version="0.15.0",
            frame_protocol_version=1,
            name="upload",
            capabilities=HOST_CAPABILITIES,
        ),
        owner=None,
    )

    app = FastAPI()
    app.state.host_registry = host_registry

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(request: Request, exc: OmnigentError) -> JSONResponse:
        del request
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(
        create_sessions_router(
            conversation_store=conversation_store,
            agent_store=agent_store,
            file_store=file_store,
            artifact_store=artifact_store,
            host_registry=host_registry,
        ),
        prefix="/v1",
    )

    with TestClient(app) as client:
        yield client, conv.id


def _upload(
    client: TestClient,
    session_id: str,
    filename: str,
    data: bytes = b"data",
    content_type: str = "application/octet-stream",
) -> httpx.Response:
    """Post a multipart file through the actual upload route."""
    return client.post(
        f"/v1/sessions/{session_id}/resources/files",
        files={"file": (filename, data, content_type)},
    )


@pytest.mark.parametrize(
    "filename,content_type,delivery",
    [
        ("notes.txt", "text/plain", None),
        ("archive.zip", "application/zip", "filesystem"),
        (
            "deck.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "filesystem",
        ),
        ("app.db", "application/octet-stream", "filesystem"),
        ("report.docx", "application/zip", "filesystem"),
        ("data.csv", "application/vnd.ms-excel", None),
        ("clip.mp4", "video/mp4", "filesystem"),
        ("clip.MP4", "application/octet-stream", "filesystem"),
        ("clip.mp4", "text/plain", "filesystem"),
        ("Screen Recording.mov", "video/quicktime", "filesystem"),
        ("clip.MOV", "application/octet-stream", "filesystem"),
        ("demo.webm", "video/webm", "filesystem"),
    ],
)
def test_upload_supported_types(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    filename: str,
    content_type: str,
    delivery: str | None,
) -> None:
    """Supported extensions remain usable even with common browser MIME mismatches."""
    client, session_id = upload_client
    response = _upload(client, session_id, filename, content_type=content_type)
    assert response.status_code == 201, response.text
    assert response.json()["name"] == filename
    stored = SqlAlchemyFileStore(db_uri).get(response.json()["id"])
    assert stored is not None
    assert (stored.source_metadata or {}).get("delivery") == delivery


def test_upload_rejects_unsupported_type(upload_client: tuple[TestClient, str]) -> None:
    """Unsupported formats are rejected with 415."""
    client, session_id = upload_client
    resp = _upload(
        client, session_id, "clip.avi", b"\x00\x00\x00 fake video bytes", "video/x-msvideo"
    )
    assert resp.status_code == 415, resp.text
    assert "Unsupported attachment type" in resp.text


@pytest.mark.parametrize(
    "key", ["pi", "cursor", "kiro", "goose", "antigravity", "qwen", "kimi", "hermes", "devin"]
)
@pytest.mark.parametrize("filename", ["archive.zip", "clip.mp4"])
def test_native_harness_uploads_files(
    upload_client: tuple[TestClient, str], db_uri: str, key: str, filename: str
) -> None:
    """Other local-file native adapters admit recorded binary uploads, including MP4."""
    client, session_id = upload_client
    native = native_coding_agent_for_harness(f"{key}-native")
    assert native is not None
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, native.presentation_labels)
    response = _upload(
        client, session_id, filename, b"synthetic binary", "application/octet-stream"
    )
    assert response.status_code == 201, response.text
    stored = SqlAlchemyFileStore(db_uri).get(response.json()["id"])
    assert stored is not None
    assert stored.source_metadata["delivery"] == "filesystem"


@pytest.fixture
def all_types_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure the server to deliver every file that can't be inlined as a file."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_policy",
        lambda: FilesystemAttachmentPolicy(all_types=True),
    )


@pytest.mark.parametrize(
    "filename,content_type,delivery",
    [
        ("trace.gz", "application/gzip", "filesystem"),
        ("site.har", "application/octet-stream", "filesystem"),
        ("bundle.zip", "text/plain", "filesystem"),
        ("notes.txt", "text/plain", None),
    ],
)
@pytest.mark.usefixtures("all_types_policy")
def test_all_types_policy_records_filesystem_delivery(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    filename: str,
    content_type: str,
    delivery: str | None,
) -> None:
    """Files that can't be inlined are stored for file delivery; inline types are unchanged."""
    client, session_id = upload_client
    response = _upload(client, session_id, filename, content_type=content_type)
    assert response.status_code == 201, response.text
    stored = SqlAlchemyFileStore(db_uri).get(response.json()["id"])
    assert stored is not None
    assert (stored.source_metadata or {}).get("delivery") == delivery


@pytest.mark.parametrize(
    "filename,status",
    [
        ("trace.gz", 409),
        ("bundle.zip", 201),
        ("clip.mp4", 409),
        ("Screen Recording.mov", 409),
        ("demo.webm", 409),
    ],
)
@pytest.mark.usefixtures("all_types_policy")
def test_host_without_delivery_support_refuses_only_new_types(
    upload_client: tuple[TestClient, str], filename: str, status: int
) -> None:
    """A host that predates per-file delivery keeps accepting the original extensions."""
    client, session_id = upload_client
    host = client.app.state.host_registry.get("d75381f2c94b4e49a3c684946d4ddbc4")
    host.hello.capabilities = [CAP_FILESYSTEM_ATTACHMENTS]
    response = _upload(client, session_id, filename)
    assert response.status_code == status, response.text
    if status == 409:
        assert "this file type" in response.text


@pytest.mark.parametrize(
    "filename,content_type",
    [
        ("bundle.zip", "application/zip"),
        ("bundle.zip", "text/plain"),
        ("clip.mp4", "video/mp4"),
        ("clip.mp4", "text/plain"),
        ("Screen Recording.mov", "video/quicktime"),
        ("demo.webm", "text/plain"),
    ],
)
def test_empty_policy_refuses_default_filesystem_types(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content_type: str,
) -> None:
    """An empty extension list turns filesystem attachments off, even for a text MIME."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_policy",
        lambda: FilesystemAttachmentPolicy(frozenset()),
    )
    client, session_id = upload_client
    response = _upload(client, session_id, filename, content_type=content_type)
    assert response.status_code == 415, response.text
    refused_type = {
        ".zip": "application/zip",
        ".mp4": "video/mp4",
        ".mov": "video/quicktime",
        ".webm": "video/webm",
    }[Path(filename).suffix]
    assert f"'{refused_type}'" in response.text
    assert "Claude Code or Codex" not in response.text
    assert SqlAlchemyFileStore(db_uri).list(session_id).data == []


def test_unsupported_type_message_names_the_configured_extensions(
    upload_client: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refused upload lists the extensions this server delivers as files."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_policy",
        lambda: FilesystemAttachmentPolicy(frozenset({".har", ".gz"})),
    )
    client, session_id = upload_client
    response = _upload(client, session_id, "clip.mp4", content_type="video/mp4")
    assert response.status_code == 415, response.text
    assert "use a supported native coding agent for .gz, .har files." in response.text


_GZ_BYTES = "data:application/gzip;base64,H4s="


@pytest.mark.parametrize(
    "policy,block,named",
    [
        (
            FilesystemAttachmentPolicy(all_types=True),
            {"type": "input_file", "filename": "trace.gz", "file_data": _GZ_BYTES},
            "trace.gz",
        ),
        (
            FilesystemAttachmentPolicy(all_types=True),
            {"type": "input_file", "file_data": _GZ_BYTES},
            "application/gzip",
        ),
        (
            FilesystemAttachmentPolicy(frozenset({".gz"})),
            {"type": "input_file", "filename": "trace.gz", "file_data": _GZ_BYTES},
            "trace.gz",
        ),
        (
            FilesystemAttachmentPolicy(frozenset({".gz"})),
            {"type": "input_file", "file_data": _GZ_BYTES},
            "application/gzip",
        ),
        # mimetypes has no extension for bzip2, so the name comes from a fixed table.
        (
            FilesystemAttachmentPolicy(frozenset({".bz2"})),
            {"type": "input_file", "file_data": "data:application/x-bzip2;base64,QlpoOQ=="},
            "application/x-bzip2",
        ),
    ],
    ids=["all-types-named", "all-types-unnamed", "listed-named", "listed-unnamed", "listed-bz2"],
)
def test_policy_refuses_inline_bytes_for_file_types(
    upload_client: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
    policy: FilesystemAttachmentPolicy,
    block: dict[str, str],
    named: str,
) -> None:
    """A type delivered as a file must be uploaded, so the upload checks apply."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_policy", lambda: policy
    )
    client, session_id = upload_client
    resp = client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": [block]}},
    )
    assert resp.status_code == 400, resp.text
    assert named in resp.text


@pytest.mark.usefixtures("all_types_policy")
def test_quota_counts_files_recorded_for_filesystem_delivery(
    upload_client: tuple[TestClient, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Types beyond the defaults spend the same per-session quota."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit", lambda: 1
    )
    client, session_id = upload_client
    assert _upload(client, session_id, "a.gz", content_type="application/gzip").status_code == 201
    response = _upload(client, session_id, "b.zip", content_type="application/zip")
    assert response.status_code == 413, response.text


@pytest.mark.parametrize(
    "filename,content_type,policy",
    [
        ("archive.zip", "application/zip", None),
        ("clip.mp4", "video/mp4", None),
        ("Screen Recording.mov", "video/quicktime", None),
        # Configured types are still delivered as files, so they need native tools too.
        ("trace.gz", "application/gzip", FilesystemAttachmentPolicy(all_types=True)),
    ],
    ids=["default-type", "mp4", "mov", "all-types"],
)
@pytest.mark.parametrize("harness", ["openai-agents", "opencode-native"])
def test_upload_rejects_filesystem_types_for_an_unsupported_harness(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content_type: str,
    policy: FilesystemAttachmentPolicy | None,
    harness: str,
) -> None:
    """An SDK session refuses formats requiring native filesystem tools."""
    if policy is not None:
        monkeypatch.setattr(
            "omnigent.server.server_config.filesystem_attachment_policy", lambda: policy
        )
    client, _ = upload_client
    sdk_session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="sdk session", agent_id="087b7cb7ac30abf4debfaa578d052ec6"
    )
    native = native_coding_agent_for_harness(harness)
    if native is not None:
        SqlAlchemyConversationStore(db_uri).set_labels(sdk_session.id, native.presentation_labels)
    resp = _upload(client, sdk_session.id, filename, b"PK\x03\x04 fake", content_type)
    assert resp.status_code == 415, resp.text
    assert "local file attachments" in resp.text


@pytest.mark.parametrize(
    "block",
    [
        {
            "type": "input_file",
            "filename": "payload.zip",
            "file_data": "data:application/zip;base64,UEs=",
        },
        # A file_id alongside inline bytes would skip re-resolution, so it is refused too.
        {
            "type": "input_file",
            "file_id": "file_abc",
            "filename": "payload.zip",
            "file_data": "data:application/zip;base64,UEs=",
        },
        {
            "type": "input_file",
            "filename": "payload.mp4",
            "file_data": "data:video/mp4;base64,AAAA",
        },
    ],
)
def test_message_cannot_inline_a_filesystem_attachment(
    upload_client: tuple[TestClient, str], block: dict[str, str]
) -> None:
    """Inline bytes would reach the harness without the upload route's checks."""
    client, session_id = upload_client
    resp = client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "message", "data": {"role": "user", "content": [block]}},
    )
    assert resp.status_code == 400, resp.text
    assert block["filename"] in resp.text


@pytest.mark.parametrize(
    "filename,target_harness,event_type,block_type,status",
    [
        ("archive.zip", "cursor-native", "message", "input_file", 202),
        ("archive.zip", "openai-agents", "message", "input_file", 415),
        ("archive.zip", "openai-agents", "message", "input_image", 415),
        ("archive.zip", "cursor-native", "slash_command", "input_file", 202),
        ("archive.zip", "pi-native", "message", "input_file", 202),
        ("archive.zip", "opencode-native", "message", "input_file", 415),
        ("archive.zip", "claude-native", "message", "input_file", 202),
        ("archive.zip", "codex-native", "message", "input_file", 202),
        ("notes.txt", "openai-agents", "message", "input_file", 202),
    ],
)
def test_send_rechecks_unsent_upload_after_fork_into_another_harness(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    target_harness: str,
    event_type: str,
    block_type: str,
    status: int,
) -> None:
    """Stored filenames govern admission before policy, persistence, or runner dispatch."""
    from omnigent.server.routes import sessions
    from omnigent.server.routes.sessions import routes_events

    client, source_id = upload_client
    uploaded = _upload(client, source_id, filename)
    assert uploaded.status_code == 201, uploaded.text
    target = SqlAlchemyAgentStore(db_uri).create("c" * 32, "target", "target/bundle")

    def load(_agent_id: str, bundle_location: str, **_kwargs: object) -> SimpleNamespace:
        harness = target_harness if bundle_location == target.bundle_location else "claude-native"
        return SimpleNamespace(
            spec=SimpleNamespace(executor=SimpleNamespace(harness_kind=harness))
        )

    monkeypatch.setattr(sessions, "get_agent_cache", lambda: SimpleNamespace(load=load))
    changed = client.post(f"/v1/sessions/{source_id}/fork", json={"agent_id": target.id})
    assert changed.status_code == 201, changed.text
    session_id = changed.json()["id"]
    files = SqlAlchemyFileStore(db_uri).list(session_id).data
    assert len(files) == 1
    assert files[0].filename == filename
    conversations = SqlAlchemyConversationStore(db_uri)
    before = conversations.list_items(session_id).data

    # Stop admitted inputs at policy so the test never needs a live runner.
    policy = AsyncMock(return_value={"verdict": "deny", "reason": "test policy"})
    dispatch = AsyncMock()
    monkeypatch.setattr(routes_events, "_evaluate_input_policy", policy)
    monkeypatch.setattr(routes_events, "_persist_policy_deny_sentinel", AsyncMock())
    monkeypatch.setattr(routes_events, "_dispatch_session_event_to_runner", dispatch)
    response = client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": event_type,
            "data": {
                "name": "inspect",
                "role": "user",
                "content": [
                    {"type": block_type, "file_id": files[0].id, "filename": "renamed.txt"}
                ],
            },
        },
    )
    assert response.status_code == status, response.text
    if status == 415:
        assert filename in response.text
        assert "local file attachments" in response.text
        policy.assert_not_awaited()
    else:
        assert response.json()["denied"] is True
        policy.assert_awaited_once()
    dispatch.assert_not_awaited()
    assert conversations.list_items(session_id).data == before


@pytest.mark.parametrize("filename", ["huge.zip", "huge.mp4", "huge.mov"])
def test_upload_rejects_oversized_filesystem_file(
    upload_client: tuple[TestClient, str],
    filename: str,
) -> None:
    """A filesystem attachment over the per-file cap is rejected with 413."""
    client, session_id = upload_client
    oversized = b"\x00" * (MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES + 1)
    resp = _upload(client, session_id, filename, oversized)
    assert resp.status_code == 413, resp.status_code


def test_upload_rejects_undecodable_oversized_image(
    upload_client: tuple[TestClient, str],
) -> None:
    """Image bytes over the model budget that don't decode are rejected 413.

    Real images are downscaled under the budget; garbage that only claims to
    be an image can't be compressed, so the route surfaces a 413 instead of
    storing an oversized attachment.
    """
    from omnigent.runtime.content_resolver import IMAGE_MODEL_BUDGET_BYTES

    client, session_id = upload_client
    oversized = b"\x00" * (IMAGE_MODEL_BUDGET_BYTES + 1)
    resp = _upload(client, session_id, "huge.png", oversized, "image/png")
    assert resp.status_code == 413, resp.status_code


def test_upload_large_image_is_compressed_under_budget(
    upload_client: tuple[TestClient, str],
) -> None:
    """A large but valid image uploads and is stored shrunk under the model budget."""
    import os
    from io import BytesIO

    from PIL import Image

    from omnigent.runtime.content_resolver import IMAGE_MODEL_BUDGET_BYTES

    client, session_id = upload_client
    side = 1600
    buffer = BytesIO()
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(buffer, format="PNG")
    payload = buffer.getvalue()
    assert len(payload) > IMAGE_MODEL_BUDGET_BYTES

    resp = _upload(client, session_id, "screenshot.png", payload, "image/png")
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert body["metadata"]["bytes"] <= IMAGE_MODEL_BUDGET_BYTES
    # Opaque image re-encodes (WebP preferred, JPEG fallback), so the stored
    # name is realigned to match the new type.
    assert body["name"] in ("screenshot.webp", "screenshot.jpg")


def test_image_delivered_as_a_file_keeps_its_bytes(
    upload_client: tuple[TestClient, str], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A listed image type skips inline compression, so the agent gets the original file."""
    import os
    from io import BytesIO

    from PIL import Image

    from omnigent.runtime.content_resolver import IMAGE_MODEL_BUDGET_BYTES

    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_policy",
        lambda: FilesystemAttachmentPolicy(frozenset({".png"})),
    )
    client, session_id = upload_client
    side = 1600
    buffer = BytesIO()
    Image.frombytes("RGB", (side, side), os.urandom(side * side * 3)).save(buffer, format="PNG")
    payload = buffer.getvalue()
    assert len(payload) > IMAGE_MODEL_BUDGET_BYTES

    resp = _upload(client, session_id, "screenshot.png", payload, "image/png")
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["name"] == "screenshot.png"
    assert body["metadata"]["bytes"] == len(payload)
    stored = SqlAlchemyFileStore(db_uri).get(body["id"])
    assert stored is not None
    assert stored.source_metadata == {"delivery": "filesystem"}


def test_upload_text_just_under_limit_succeeds(upload_client: tuple[TestClient, str]) -> None:
    """A text file just under the text cap is accepted."""
    client, session_id = upload_client
    payload = b"a" * (MAX_TEXT_UPLOAD_BYTES - 1024)
    resp = _upload(client, session_id, "big.txt", payload, "text/plain")
    assert resp.status_code in (200, 201), resp.status_code


@pytest.mark.parametrize("size,rejected", [(100, False), (101, True)])
async def test_read_upload_capped_boundary(size: int, rejected: bool) -> None:
    """The read cap admits the exact limit and rejects one byte more."""
    from io import BytesIO

    from fastapi import HTTPException, UploadFile

    from omnigent.server.routes.sessions import _read_upload_capped

    data = b"x" * size
    upload = UploadFile(file=BytesIO(data))
    if rejected:
        with pytest.raises(HTTPException) as error:
            await _read_upload_capped(upload, 100)
        assert error.value.status_code == 413
    else:
        assert await _read_upload_capped(upload, 100) == data


@pytest.mark.parametrize(
    "filename,content_type,status",
    [
        ("archive.zip", "application/zip", 415),
        ("archive.zip", "text/plain", 415),
        ("report.docx", "application/zip", 201),
    ],
)
def test_upload_denylist_uses_filename(
    upload_client: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content_type: str,
    status: int,
) -> None:
    """The denylist rejects matching extensions regardless of the declared MIME."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_denied_extensions",
        lambda: frozenset({".zip"}),
    )
    client, session_id = upload_client
    response = _upload(client, session_id, filename, content_type=content_type)
    assert response.status_code == status, response.text
    if status == 415:
        assert "not accepted by this deployment" in response.text
    else:
        assert response.json()["name"] == filename


@pytest.mark.parametrize(
    "existing,limit,status",
    [
        (["a.zip", "b.zip"], 2, 413),
        (["a.txt", "b.txt", "c.txt"], 1, 201),
        ([f"report-{index:02d}.zip" for index in range(20)], None, 201),
    ],
)
def test_upload_quota_counts_only_filesystem_types(
    upload_client: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
    existing: list[str],
    limit: int | None,
    status: int,
) -> None:
    """Only filesystem formats spend the quota; the default admits a 21st file."""
    if limit is None:
        monkeypatch.setattr("omnigent.server.server_config.load_server_config", dict)
    else:
        monkeypatch.setattr(
            "omnigent.server.server_config.filesystem_attachment_file_limit", lambda: limit
        )
    client, session_id = upload_client
    for filename in existing:
        response = _upload(client, session_id, filename)
        assert response.status_code == 201, response.text
    response = _upload(client, session_id, "bundle.zip")
    assert response.status_code == status, response.text
    if status == 413:
        assert "(limit 2). Start a new session to attach more." in response.text


async def test_parallel_uploads_cannot_overspend_the_filesystem_quota(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two uploads racing for the last free slot: exactly one is stored."""
    import asyncio

    import httpx

    from omnigent.server.routes.sessions import routes_resources

    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit",
        lambda: 1,
    )
    real_read = routes_resources._read_upload_capped

    async def slow_read(file, limit):  # type: ignore[no-untyped-def]
        # Widen the gap between the quota check and the store.
        await asyncio.sleep(0.05)
        return await real_read(file, limit)

    monkeypatch.setattr(routes_resources, "_read_upload_capped", slow_read)
    client, session_id = upload_client
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        responses = await asyncio.gather(
            *(
                http.post(
                    f"/v1/sessions/{session_id}/resources/files",
                    files={"file": (f"race{i}.zip", b"PK\x03\x04 fake zip", "application/zip")},
                )
                for i in range(2)
            )
        )

    assert sorted(r.status_code for r in responses) == [201, 413]
    stored = SqlAlchemyFileStore(db_uri).list(session_id=session_id, limit=10).data
    assert [f.filename for f in stored if f.filename.endswith(".zip")] == [
        next(r.json()["name"] for r in responses if r.status_code == 201)
    ]


def test_quota_counts_filesystem_files_past_any_page_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quota accounting walks beyond 20 pages of ordinary files."""
    from fastapi import HTTPException

    from omnigent.entities import StoredFile
    from omnigent.entities.pagination import PagedList
    from omnigent.server.routes._sessions.helpers import _enforce_filesystem_attachment_policy

    records = [
        StoredFile(id=f"f{i:03d}", created_at=i, filename=f"n{i}.txt", bytes=2) for i in range(30)
    ] + [StoredFile(id="f999", created_at=999, filename="one.zip", bytes=4)]

    class _OnePerPageStore:
        """Serves the session's files one record per page, oldest first."""

        def list(self, session_id: str, limit: int, after: str | None, order: str):
            del session_id, limit, order
            index = 0 if after is None else [r.id for r in records].index(after) + 1
            page = records[index : index + 1]
            return PagedList(
                data=page,
                first_id=page[0].id if page else None,
                last_id=page[-1].id if page else None,
                has_more=index + 1 < len(records),
            )

    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit",
        lambda: 1,
    )

    with pytest.raises(HTTPException) as exc:
        _enforce_filesystem_attachment_policy(
            ["two.zip"],
            session_id="conv_1",
            file_store=_OnePerPageStore(),  # type: ignore[arg-type]
        )

    assert exc.value.status_code == 413


@pytest.mark.parametrize("filename", ["archive.zip", "report.docx", "state.sqlite"])
def test_old_host_refuses_new_types_without_storing(
    upload_client: tuple[TestClient, str], db_uri: str, filename: str
) -> None:
    """A legacy hello cannot promise cold resume; rejection leaves no file row."""
    client, session_id = upload_client
    client.app.state.host_registry.get("d75381f2c94b4e49a3c684946d4ddbc4").hello.capabilities = []
    response = _upload(client, session_id, filename, b"data", "application/octet-stream")
    assert response.status_code == 409, response.text
    assert "Update Omnigent" in response.text
    assert SqlAlchemyFileStore(db_uri).list(session_id).data == []


def test_old_host_keeps_existing_attachment_types(upload_client: tuple[TestClient, str]) -> None:
    """The upgrade requirement does not change existing text/image uploads."""
    from io import BytesIO

    from PIL import Image

    client, session_id = upload_client
    client.app.state.host_registry.get("d75381f2c94b4e49a3c684946d4ddbc4").hello.capabilities = []
    image = BytesIO()
    Image.new("RGB", (2, 2), "red").save(image, format="PNG")
    for filename, data, mime in (
        ("table.csv", b"a,b\n1,2\n", "text/csv"),
        ("picture.png", image.getvalue(), "image/png"),
    ):
        response = _upload(client, session_id, filename, data, mime)
        assert response.status_code == 201, response.text


@pytest.mark.asyncio
async def test_first_managed_upload_waits_for_host_binding(
    upload_client: tuple[TestClient, str], db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An upload racing provisioning waits, then checks the newly bound host."""
    import asyncio

    import httpx

    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes.sessions import routes_resources

    client, session_id = upload_client
    store = SqlAlchemyConversationStore(db_uri)
    store.clear_host_binding(session_id)
    tracker = ManagedLaunchTracker()
    tracker.begin(session_id)
    client.app.state.managed_launches = tracker
    waiting = asyncio.Event()
    original = routes_resources._await_settled_managed_launch

    async def observe_wait(launch, conv, conversation_store):
        waiting.set()
        await original(launch, conv, conversation_store)

    monkeypatch.setattr(routes_resources, "_await_settled_managed_launch", observe_wait)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client.app), base_url="http://test"
    ) as async_client:
        upload = asyncio.create_task(
            async_client.post(
                f"/v1/sessions/{session_id}/resources/files",
                files={"file": ("archive.zip", b"data", "application/zip")},
            )
        )
        await asyncio.wait_for(waiting.wait(), timeout=5)
        assert not upload.done()
        assert SqlAlchemyFileStore(db_uri).list(session_id).data == []
        store.set_host_id(
            session_id, "d75381f2c94b4e49a3c684946d4ddbc4", workspace="/tmp/test-upload"
        )
        tracker.finish(session_id)
        response = await upload
    assert response.status_code == 201, response.text


def test_recovered_host_ignores_stale_managed_launch_failure(
    upload_client: tuple[TestClient, str],
) -> None:
    """A retained failure does not block uploads after the session has recovered."""
    from omnigent.server.managed_hosts import ManagedLaunchTracker

    client, session_id = upload_client
    tracker = ManagedLaunchTracker()
    tracker.begin(session_id)
    tracker.fail(session_id, "earlier provision failed")
    client.app.state.managed_launches = tracker
    response = _upload(client, session_id, "archive.zip", b"data", "application/zip")
    assert response.status_code == 201, response.text


def test_unbound_upload_requires_a_connected_runtime(
    upload_client: tuple[TestClient, str],
    db_uri: str,
) -> None:
    """An unknown host cannot be assumed current just because the server is new."""
    client, session_id = upload_client
    SqlAlchemyConversationStore(db_uri).clear_host_binding(session_id)
    response = _upload(client, session_id, "archive.zip", b"data", "application/zip")
    assert response.status_code == 409, response.text
    assert "Connect an updated" in response.text
    assert SqlAlchemyFileStore(db_uri).list(session_id).data == []


def test_upload_wakes_a_sleeping_runtime_before_checking_support(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A first attachment can wake a managed sandbox without requiring a text turn."""
    from unittest.mock import AsyncMock

    from omnigent.server.routes.sessions import routes_resources

    client, session_id = upload_client
    registry = client.app.state.host_registry
    connection = registry.get("d75381f2c94b4e49a3c684946d4ddbc4")
    registry.deregister(connection.host_id)

    async def wake(**kwargs):
        registry.register(connection.host_id, Mock(), connection.hello, owner=None)
        return None, SqlAlchemyConversationStore(db_uri).get_conversation(session_id)

    ensure = AsyncMock(side_effect=wake)
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", ensure)
    response = _upload(client, session_id, "archive.zip", b"data", "application/zip")
    assert response.status_code == 201, response.text
    ensure.assert_awaited_once()


@pytest.mark.parametrize("partial_write", [False, True])
@pytest.mark.parametrize("filename", ["archive.zip", "notes.txt"])
def test_failed_upload_releases_quota_and_can_retry(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    partial_write: bool,
    filename: str,
) -> None:
    """Blob failures leave no metadata, partial bytes, or resource event behind."""
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit", lambda: 1
    )
    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_total_bytes_limit", lambda: 4
    )
    client, session_id = upload_client
    original_put = LocalArtifactStore.put
    attempted_ids: list[str] = []

    def fail_put(store: LocalArtifactStore, key: str, data: bytes) -> None:
        attempted_ids.append(key)
        if partial_write:
            original_put(store, key, data[:1])
        raise OSError("test storage write failure")

    url = f"/v1/sessions/{session_id}/resources/files"
    upload = {"file": (filename, b"data", "application/octet-stream")}
    with monkeypatch.context() as storage_failure:
        storage_failure.setattr(LocalArtifactStore, "put", fail_put)
        failed = client.post(url, files=upload)
    assert failed.status_code == 500, failed.text
    assert "Failed to upload file" in failed.text
    assert len(attempted_ids) == 1
    assert SqlAlchemyFileStore(db_uri).list(session_id).data == []
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    assert not artifacts.exists(attempted_ids[0])
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.list_items(session_id, type="resource_event").data == []

    retried = client.post(url, files=upload)
    assert retried.status_code == 201, retried.text
    assert artifacts.get(retried.json()["id"]) == b"data"
    files = SqlAlchemyFileStore(db_uri).list(session_id).data
    assert [stored.id for stored in files] == [retried.json()["id"]]
    assert len(conversations.list_items(session_id, type="resource_event").data) == 1


@pytest.mark.parametrize("blocked_step", ["blob", "event"])
async def test_cancelled_upload_still_records_its_file_before_the_next_quota_check(
    upload_client: tuple[TestClient, str],
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    blocked_step: str,
) -> None:
    """A request cancelled mid-write finishes the file and its event under the quota lock."""
    from omnigent.runtime import session_stream

    monkeypatch.setattr(
        "omnigent.server.server_config.filesystem_attachment_file_limit", lambda: 1
    )
    writing, release = threading.Event(), threading.Event()
    published: list[str] = []
    published_before_append: list[bool] = []
    real_publish = session_stream.publish

    def recording_publish(session: str, payload: dict) -> None:
        published.append(payload.get("type", ""))
        real_publish(session, payload)

    monkeypatch.setattr(session_stream, "publish", recording_publish)
    if blocked_step == "blob":
        real_put = LocalArtifactStore.put

        def blocked_put(store: LocalArtifactStore, key: str, data: bytes) -> None:
            writing.set()
            assert release.wait(10), "test never released the blob write"
            real_put(store, key, data)

        monkeypatch.setattr(LocalArtifactStore, "put", blocked_put)
    else:
        real_append = SqlAlchemyConversationStore.append

        def blocked_append(store, session: str, items, *args, **kwargs):
            if any(item.type == "resource_event" for item in items):
                published_before_append.append("session.resource.created" in published)
                writing.set()
                assert release.wait(10), "test never released the event append"
            return real_append(store, session, items, *args, **kwargs)

        monkeypatch.setattr(SqlAlchemyConversationStore, "append", blocked_append)
    client, session_id = upload_client
    url = f"/v1/sessions/{session_id}/resources/files"
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        try:
            first = asyncio.create_task(
                http.post(url, files={"file": ("first.zip", b"PK\x03\x04 a", "application/zip")})
            )
            assert await asyncio.to_thread(writing.wait, 10)
            first.cancel()
            second = asyncio.create_task(
                http.post(url, files={"file": ("second.zip", b"PK\x03\x04 b", "application/zip")})
            )
            await asyncio.sleep(0.3)
            # The cancelled upload waits for its write; the next one waits for the lock.
            assert not first.done()
            assert not second.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        # The first file holds the session's only slot.
        assert (await second).status_code == 413

    if blocked_step == "event":
        # The live event goes out before it is persisted.
        assert published_before_append == [True]
    stored = SqlAlchemyFileStore(db_uri).list(session_id=session_id, limit=10).data
    assert [f.filename for f in stored] == ["first.zip"]
    (event,) = (
        SqlAlchemyConversationStore(db_uri).list_items(session_id, type="resource_event").data
    )
    assert isinstance(event.data, ResourceEventData)
    assert event.data.resource_id == stored[0].id


async def test_filesystem_upload_quota_check_reads_files_off_the_event_loop(
    upload_client: tuple[TestClient, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The per-session quota walk over stored files runs in a worker thread."""
    loop_thread = threading.get_ident()
    list_threads: list[int] = []
    real_list = SqlAlchemyFileStore.list

    def recording_list(store: SqlAlchemyFileStore, *args, **kwargs):
        list_threads.append(threading.get_ident())
        return real_list(store, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyFileStore, "list", recording_list)
    client, session_id = upload_client
    transport = httpx.ASGITransport(app=client.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        response = await http.post(
            f"/v1/sessions/{session_id}/resources/files",
            files={"file": ("bundle.zip", b"PK\x03\x04 quota", "application/zip")},
        )
    assert response.status_code == 201, response.text
    assert list_threads, "the filesystem upload never checked its quota"
    assert loop_thread not in list_threads
