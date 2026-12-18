"""Parity tests for the workspace API, on every route that serves it.

The API must answer exactly what the REST file routes answer, because both
read through :class:`WorkspaceReader`. Each parity test runs the real Connect
client on both routes (the host's service directly, and the server forwarding
over an in-memory host tunnel) and both browser-capable protocols, so neither
a route nor a protocol can change an answer. The reader's own input matrix
lives in ``tests/test_workspace_fs.py``.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import signal
import socket
import stat
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from connectrpc.code import Code
from connectrpc.errors import ConnectError
from connectrpc.protocol import ProtocolType
from fastapi import FastAPI
from google.protobuf.message import Message
from pyqwest import Client
from pyqwest.testing import ASGITransport

from omnigent.api.workspace.v1alpha1.workspace_connect import (
    WorkspaceServiceASGIApplication,
    WorkspaceServiceClient,
)
from omnigent.api.workspace.v1alpha1.workspace_pb2 import (
    CHANGE_STATUS_MODIFIED,
    CONTENT_ENCODING_UTF8,
    ENTRY_TYPE_DIRECTORY,
    ENTRY_TYPE_FILE,
    FILE_SEARCH_MODE_SUBSTRING,
    FILE_SEARCH_SOURCE_GIT_INDEX,
    FILE_SEARCH_SOURCE_WORKING_TREE,
    GetCapabilitiesRequest,
    ListBranchCommitsRequest,
    ListDirectoryRequest,
    ListRepositoryRefsRequest,
    ListWorkingCopyChangesRequest,
    ReadBaseFileRequest,
    ReadFileRequest,
    ReadLinkTextRequest,
    ResolveRepositoryContextRequest,
    SearchFilesRequest,
    SearchTextRequest,
    SearchTextResponse,
    StatPathRequest,
)
from omnigent.host.frames import (
    CAP_WORKSPACE_API,
    HostHelloFrame,
    HostWorkspaceCallFrame,
    HostWorkspaceReplyFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.workspace_binding import bind_workspace_socket
from omnigent.host.workspace_git.ignored import DirectoryIgnores
from omnigent.host.workspace_git.runner import Deadline, GitError, GitProblem, GitRepository
from omnigent.host.workspace_methods import WORKSPACE_METHODS
from omnigent.host.workspace_service import (
    _SERVED,
    WRITE_ACCOUNT_FEATURE,
    WorkspaceService,
    _Served,
    serve_tunnel_call,
    start_workspace_socket,
)
from omnigent.host.workspace_tokens import mint_token
from omnigent.runner import github_resource, pull_request_metadata
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.host_registry import HostConnection, HostRegistry, deliver_workspace_reply
from omnigent.workspace_fs import WorkspaceReader, single_child_chain
from tests._helpers.polling import poll_until_async
from tests.host.test_workspace_git_runner import _git, _repository
from tests.server.routes.test_shell_permission_gate import _StubAgentStore, _StubConversationStore

pytestmark = pytest.mark.asyncio

_RG_METHODS = {"SearchText", "text_search_priority"}
_WITH_RG = _RG_METHODS if shutil.which("rg") else set()
PROTOCOLS = pytest.mark.parametrize("protocol", [ProtocolType.CONNECT, ProtocolType.GRPC_WEB])
_SESSION = "conv_ws"
_SERVER_BASE = f"http://server/v1/sessions/{_SESSION}/workspace"


def _workspace(root: Path) -> Path:
    """A workspace with text, binary, unicode, nested and multi-chunk files."""
    (root / "notes.md").write_text("# Title\nbody\n")
    (root / "café.txt").write_text("héllo")
    (root / "blob.bin").write_bytes(b"\xff\xfe\x00\x01")
    (root / "latin1.txt").write_bytes("caf\xe9".encode("latin-1"))
    (root / "big.txt").write_text("x" * 200_000)  # several 64 KiB chunks
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("print('hi')\n")
    (root / "empty.txt").write_bytes(b"")
    try:
        (root / "link.md").symlink_to("notes.md")
        (root / "broken").symlink_to("gone")
    except OSError:
        pass  # symlinks need extra privileges on some Windows machines
    return root


def _connect(app: Any, base: str, protocol: ProtocolType) -> WorkspaceServiceClient:
    return WorkspaceServiceClient(base, protocol=protocol, http_client=Client(ASGITransport(app)))


def _server_app(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    host: bool = True,
    capable: bool = True,
    sandbox: str | None = "none",
    flag: bool = True,
    side_chat: bool = False,
    remote_host: bool = False,
    content_search: bool = False,
    read_only_code_hosts: tuple[str, ...] = (),
    access: dict[str, Any] | None = None,
) -> FastAPI:
    """The sessions API, with the session's host answering over an in-memory tunnel.

    Each keyword can break one precondition of the server route, make the
    session a side chat of a host-bound source, or put the host's tunnel on
    another replica. ``access`` passes the router an auth provider and permission store.
    """
    from fastapi import Request
    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError, WrongReplicaError
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.server.routes import sessions as sessions_module
    from omnigent.server.routes.sessions import create_sessions_router
    from omnigent.spec.types import AgentSpec
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    store = _StubConversationStore()
    store.add(_SESSION)
    conv = store.get_conversation(_SESSION)
    assert conv is not None
    if side_chat:
        # A side chat has no host of its own; its source session owns host and workspace.
        store.add("conv_source")
        conv.labels = {SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: "conv_source"}
        conv = store.get_conversation("conv_source")
        assert conv is not None
    conv.host_id, conv.workspace = "host_ws", str(root)
    registry = HostRegistry()
    if host and not remote_host:
        hello = HostHelloFrame(
            version="0.1.0-test",
            frame_protocol_version=1,
            name="ws",
            capabilities=[CAP_WORKSPACE_API] if capable else [],
        )
        registry.register("host_ws", object(), hello, owner=None)  # type: ignore[arg-type]
    answering: set[asyncio.Task[None]] = set()

    def tunnel(conn: HostConnection, text: str) -> None:
        call = decode_host_frame(text)
        assert isinstance(call, HostWorkspaceCallFrame)

        async def answer() -> None:
            async for reply in serve_tunnel_call(lambda ws: WorkspaceReader(Path(ws)), call):
                wire = decode_host_frame(encode_host_frame(reply))
                assert isinstance(wire, HostWorkspaceReplyFrame)
                deliver_workspace_reply(conn, wire)

        task = asyncio.get_running_loop().create_task(answer())
        answering.add(task)
        task.add_done_callback(answering.discard)

    monkeypatch.setattr(registry, "send_text", tunnel)
    os_env = OSEnvSpec(sandbox=OSEnvSandboxSpec(type=sandbox) if sandbox else None)
    spec = AgentSpec(spec_version=1, os_env=os_env)
    monkeypatch.setattr(sessions_module, "_load_agent_spec_for_session", lambda *_: spec)
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _omnigent_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.http_status,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    if remote_host:
        app.state.host_store = SimpleNamespace(get_host=lambda _host_id: object())
        monkeypatch.setattr(
            "omnigent.server.routes.sessions.routes_resources.host_absent_error",
            lambda _host: WrongReplicaError("host is on another replica", host_id="host_ws"),
        )
    if flag:
        features = {Feature.WORKSPACE_API_SERVER_ACCESS}
        if content_search:
            features.add(Feature.WORKSPACE_CONTENT_SEARCH)
        app.state.feature_flags = FeatureFlags(frozenset(features))
    router = create_sessions_router(
        store,  # type: ignore[arg-type]
        _StubAgentStore(),  # type: ignore[arg-type]
        host_registry=registry,
        read_only_code_hosts=read_only_code_hosts,
        **(access or {}),
    )
    app.include_router(router, prefix="/v1")
    return app


ClientFor = Callable[[Path], WorkspaceServiceClient]


@pytest.fixture(
    params=[
        ("host", ProtocolType.CONNECT),
        ("host", ProtocolType.GRPC_WEB),
        ("server", ProtocolType.CONNECT),
        ("server", ProtocolType.GRPC_WEB),
    ],
    ids=["host-connect", "host-grpc-web", "server-connect", "server-grpc-web"],
)
def client_for(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> ClientFor:
    """Return a client for one workspace on one route, over one protocol."""
    route, protocol = request.param

    def make(root: Path) -> WorkspaceServiceClient:
        if route == "server":
            app = _server_app(root, monkeypatch, content_search=True)
            return _connect(app, _SERVER_BASE, protocol)
        reader = WorkspaceReader(root)
        app = WorkspaceServiceASGIApplication(WorkspaceService(lambda _ctx: reader))
        return _connect(app, "http://workspace.test", protocol)

    return make


async def test_list_directory_matches_rest_listing_across_pages(
    tmp_path: Path, client_for: ClientFor
) -> None:
    reader = WorkspaceReader(_workspace(tmp_path))
    client = client_for(tmp_path)

    listed = []
    token = ""
    while True:
        page = await client.list_directory(ListDirectoryRequest(page_size=2, page_token=token))
        assert len(page.entries) <= 2
        listed += [
            (
                e.name,
                e.path,
                "directory" if e.type == ENTRY_TYPE_DIRECTORY else "file",
                e.size if e.HasField("size") else None,
                e.modify_time.seconds,
                e.is_symlink,
            )
            for e in page.entries
        ]
        token = page.next_page_token
        if not token:
            break

    rest = reader.list_or_read("", limit=1000, order="asc")["data"]
    assert listed == [
        (
            e["name"],
            e["path"],
            e["type"],
            e["bytes"],
            e["modified_at"],
            (tmp_path / str(e["path"])).is_symlink(),
        )
        for e in cast("list[dict[str, object]]", rest)
    ]


def _ignoring_workspace(root: Path) -> Path:
    """A repository where Git ignores a folder and a pattern, beside a tracked match."""
    _repository(root)
    (root / ".gitignore").write_text("build/\n*.log\n")
    (root / "build").mkdir()
    (root / "build" / "out.o").write_text("x")
    for name in ("debug.log", "main.py", "tracked.log", "zeta.md"):
        (root / name).write_text("x")
    _git(root, "add", "-f", "tracked.log")
    return root


def _listed(entries: Any) -> dict[str, bool]:
    """Each listed path and whether it's marked ignored, leaving out Git's own folder."""
    return {entry.path: entry.ignored for entry in entries if entry.path != ".git"}


async def test_list_directory_marks_what_git_ignores_and_hides_it_when_asked(
    tmp_path: Path, client_for: ClientFor
) -> None:
    client = client_for(_ignoring_workspace(tmp_path / "repo"))

    listed = await client.list_directory(ListDirectoryRequest())
    hidden = await client.list_directory(ListDirectoryRequest(hide_ignored=True))

    assert _listed(listed.entries) == {
        ".gitignore": False,
        "a.txt": False,
        "build": True,
        "debug.log": True,
        "main.py": False,
        "tracked.log": False,
        "zeta.md": False,
    }
    assert _listed(hidden.entries) == {
        ".gitignore": False,
        "a.txt": False,
        "main.py": False,
        "tracked.log": False,
        "zeta.md": False,
    }


async def test_list_directory_reads_past_hidden_entries_so_no_page_is_empty_before_the_end(
    tmp_path: Path, client_for: ClientFor
) -> None:
    client = client_for(_ignoring_workspace(tmp_path / "repo"))

    pages: list[list[str]] = []
    token = ""
    while True:
        page = await client.list_directory(
            ListDirectoryRequest(page_size=1, page_token=token, hide_ignored=True)
        )
        pages.append([entry.path for entry in page.entries])
        token = page.next_page_token
        if not token:
            break

    # `build` and `debug.log` sit between `a.txt` and `main.py`; the page holding
    # `main.py` read past them.
    assert all(len(page) == 1 for page in pages[:-1])
    listed = [path for page in pages for path in page if path != ".git"]
    assert listed == [".gitignore", "a.txt", "main.py", "tracked.log", "zeta.md"]


async def test_list_directory_answers_with_nothing_marked_when_git_cant_say(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def time_out(*_args: object) -> set[str]:
        raise GitError(GitProblem.TIMEOUT)

    monkeypatch.setattr(DirectoryIgnores, "ignored", time_out)
    reader = WorkspaceReader(_ignoring_workspace(tmp_path / "repo"))
    app = WorkspaceServiceASGIApplication(WorkspaceService(lambda _ctx: reader))
    client = _connect(app, "http://workspace.test", ProtocolType.CONNECT)

    listed = await client.list_directory(ListDirectoryRequest(hide_ignored=True))

    assert "build" in _listed(listed.entries)
    assert not any(_listed(listed.entries).values())


async def test_list_directory_lists_plainly_where_git_cant_run(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a host whose Git runner can't own processes, as on native Windows, nothing asks Git."""

    async def unusable_runner(*_args: object) -> None:
        raise AttributeError("module 'os' has no attribute 'killpg'")

    # No POSIX process groups, and discovery fails as it does there.
    monkeypatch.delattr(os, "killpg")
    monkeypatch.setattr(DirectoryIgnores, "for_directory", unusable_runner)
    client = client_for(_ignoring_workspace(tmp_path / "repo"))

    listed = await client.list_directory(ListDirectoryRequest(hide_ignored=False))
    capabilities = await client.get_capabilities(GetCapabilitiesRequest())

    assert "build" in _listed(listed.entries)
    assert not any(_listed(listed.entries).values())
    assert "gitignore" not in capabilities.capabilities


async def test_list_directory_resumes_after_the_last_entry_it_returned(
    tmp_path: Path, client_for: ClientFor
) -> None:
    client = client_for(_ignoring_workspace(tmp_path / "repo"))

    # The second source page fills the response at `main.py`, ahead of the page's end.
    first = await client.list_directory(ListDirectoryRequest(page_size=4, hide_ignored=True))
    rest = await client.list_directory(
        ListDirectoryRequest(page_size=4, page_token=first.next_page_token, hide_ignored=True)
    )

    assert [entry.path for entry in first.entries] == [".git", ".gitignore", "a.txt", "main.py"]
    assert [entry.path for entry in rest.entries] == ["tracked.log", "zeta.md"]
    assert rest.next_page_token == ""


async def test_list_directory_stops_where_git_stopped_answering(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = DirectoryIgnores.ignored
    calls = 0

    async def answer_once(self: DirectoryIgnores, *args: Any) -> set[str]:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise GitError(GitProblem.TIMEOUT)
        return await answer(self, *args)

    monkeypatch.setattr(DirectoryIgnores, "ignored", answer_once)
    client = client_for(_ignoring_workspace(tmp_path / "repo"))

    listed = await client.list_directory(ListDirectoryRequest(page_size=4, hide_ignored=True))

    # No unfiltered `debug.log` after the filtered first page; the token resumes there.
    assert [entry.path for entry in listed.entries] == [".git", ".gitignore", "a.txt"]
    assert listed.next_page_token == "build"


@pytest.mark.parametrize("hide_ignored", [True, False])
async def test_list_directory_ends_a_folder_chain_before_an_ignored_folder(
    tmp_path: Path, client_for: ClientFor, hide_ignored: bool
) -> None:
    root = _ignoring_workspace(tmp_path / "repo")
    (root / ".gitignore").write_text("build/\n*.log\nsrc/generated/\napp/deep/out/\n")
    (root / "src" / "generated" / "leaf").mkdir(parents=True)
    (root / "src" / "generated" / "leaf" / "output.txt").write_text("x")
    (root / "app" / "deep" / "out").mkdir(parents=True)
    # An ignored folder holding a tracked file stays in the chain, as it lists too.
    (root / "lib" / "vendor" / "pkg").mkdir(parents=True)
    (root / "lib" / "vendor" / "pkg" / "kept.txt").write_text("x")
    _git(root, "add", "-f", "lib/vendor/pkg/kept.txt")
    client = client_for(root)

    listed = await client.list_directory(
        ListDirectoryRequest(collapse_single_child_directories=True, hide_ignored=hide_ignored)
    )

    leaves = {entry.path: entry.leaf_directory_path for entry in listed.entries}
    assert leaves["src"] == ""
    assert leaves["app"] == "app/deep"
    assert leaves["lib"] == "lib/vendor/pkg"


async def test_list_directory_drops_folder_chains_git_couldnt_check(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = DirectoryIgnores.ignored

    async def fail_on_inner_folders(self: DirectoryIgnores, names: Any, *args: Any) -> set[str]:
        if any("/" in name for name in names):
            raise GitError(GitProblem.TIMEOUT)
        return await answer(self, names, *args)

    monkeypatch.setattr(DirectoryIgnores, "ignored", fail_on_inner_folders)
    root = _ignoring_workspace(tmp_path / "repo")
    (root / "app" / "deep" / "out").mkdir(parents=True)
    client = client_for(root)

    listed = await client.list_directory(
        ListDirectoryRequest(collapse_single_child_directories=True, hide_ignored=True)
    )

    # The entries still list; only the hint Git couldn't check is left out.
    leaves = {entry.path: entry.leaf_directory_path for entry in listed.entries}
    assert leaves["app"] == ""
    assert "main.py" in leaves and "debug.log" not in leaves


async def test_list_directory_marks_ignored_entries_of_a_subfolder(
    tmp_path: Path, client_for: ClientFor
) -> None:
    root = _ignoring_workspace(tmp_path / "repo")
    (root / "src").mkdir()
    (root / "src" / ".gitignore").write_text("generated.py\n")
    for name in ("main.py", "generated.py", "debug.log"):
        (root / "src" / name).write_text("x")
    client = client_for(root)

    listed = await client.list_directory(ListDirectoryRequest(path="src"))

    assert _listed(listed.entries) == {
        "src/.gitignore": False,
        "src/debug.log": True,
        "src/generated.py": True,
        "src/main.py": False,
    }


async def test_list_directory_reads_ignore_rules_where_the_listing_is_read(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _ignoring_workspace(tmp_path / "repo")
    (root / "allowed").mkdir()
    (root / "allowed" / "main.py").write_text("x")
    # Outside the workspace, a repository whose rules would hide the same name.
    outside = _repository(tmp_path / "outside")
    (outside / "inner").mkdir()
    (outside / "allowed").mkdir()
    (outside / "allowed" / ".gitignore").write_text("main.py\n")
    (root / "link").symlink_to(outside / "inner")
    discovered: list[Path] = []
    discover = GitRepository.discover

    async def record(directory: Path, deadline: Deadline) -> GitRepository | None:
        discovered.append(directory)
        return await discover(directory, deadline)

    monkeypatch.setattr(GitRepository, "discover", record)
    client = client_for(root)

    # The listing reads "link/../allowed" as "allowed", so Git must look there too.
    direct = await client.list_directory(ListDirectoryRequest(path="allowed"))
    through_link = await client.list_directory(ListDirectoryRequest(path="link/../allowed"))

    assert _listed(through_link.entries) == _listed(direct.entries) == {"allowed/main.py": False}
    assert discovered == [root.resolve() / "allowed"] * 2


async def test_read_file_matches_rest_file_content(tmp_path: Path, client_for: ClientFor) -> None:
    reader = WorkspaceReader(_workspace(tmp_path))
    client = client_for(tmp_path)

    paths = [
        "notes.md",
        "café.txt",
        "blob.bin",
        "latin1.txt",
        "big.txt",
        "empty.txt",
        "src/main.py",
    ]
    for path in paths:
        messages = [m async for m in client.read_file(ReadFileRequest(path=path))]
        metadata = messages[0].metadata
        data = b"".join(m.data for m in messages)
        assert messages[0].HasField("metadata") and not messages[0].data, path
        assert not any(m.HasField("metadata") for m in messages[1:]), path
        assert all(len(m.data) <= 64 * 1024 for m in messages), path

        rest = reader.list_or_read(path)
        text = rest["encoding"] == "utf-8"
        content = str(rest["content"])
        assert data == (content.encode() if text else base64.b64decode(content)), path
        assert (metadata.encoding == CONTENT_ENCODING_UTF8) is text, path
        assert metadata.size == rest["bytes"] == len(data), path
        assert metadata.truncated is rest["truncated"], path
        assert metadata.content_type == (rest["content_type"] or ""), path


async def test_list_directory_resumes_after_the_cursor_entry_is_removed(
    tmp_path: Path, client_for: ClientFor
) -> None:
    """An agent may delete files while a client pages; the listing must not restart."""
    client = client_for(_workspace(tmp_path))
    first = await client.list_directory(ListDirectoryRequest(page_size=2))
    (tmp_path / first.entries[-1].path).unlink()

    rest = await client.list_directory(
        ListDirectoryRequest(page_size=1000, page_token=first.next_page_token)
    )

    names = [e.name for e in first.entries] + [e.name for e in rest.entries]
    assert len(names) == len(set(names))
    assert sorted(names) == sorted({e.name for e in first.entries} | set(os.listdir(tmp_path)))


async def test_list_directory_reports_single_child_directory_chains(
    tmp_path: Path, client_for: ClientFor
) -> None:
    """A tree shows "com/example/app" on one row; only asked-for listings carry the leaf."""
    (tmp_path / "com" / "example" / "app").mkdir(parents=True)
    (tmp_path / "com" / "example" / "app" / "Main.java").write_text("")
    for name in ("one", "two"):
        (tmp_path / "split" / name).mkdir(parents=True)
    (tmp_path / "empty").mkdir()
    (tmp_path / "src" / "lib").mkdir(parents=True)
    client = client_for(tmp_path)

    collapsed = await client.list_directory(
        ListDirectoryRequest(collapse_single_child_directories=True)
    )
    nested = await client.list_directory(
        ListDirectoryRequest(path="com", collapse_single_child_directories=True)
    )
    plain = await client.list_directory(ListDirectoryRequest())

    leaves = {e.name: e.leaf_directory_path for e in collapsed.entries}
    assert leaves == {"com": "com/example/app", "split": "", "empty": "", "src": "src/lib"}
    assert [(e.path, e.leaf_directory_path) for e in nested.entries] == [
        ("com/example", "com/example/app")
    ]
    assert all(e.leaf_directory_path == "" for e in plain.entries)


def test_single_child_chains_stop_where_the_helper_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file, a second entry, a symlink or the depth cap ends a chain; a listed link has none."""
    (tmp_path / "file_inside" / "a").mkdir(parents=True)
    (tmp_path / "file_inside" / "a" / "x.txt").write_text("")
    (tmp_path / "only_file").mkdir()
    (tmp_path / "only_file" / "x.txt").write_text("")
    (tmp_path / "hidden" / ".git").mkdir(parents=True)
    (tmp_path / "linked" / "a").mkdir(parents=True)
    (tmp_path / "linked" / "a" / "to_src").symlink_to(tmp_path / "file_inside")
    (tmp_path / "link_to_chain").symlink_to(tmp_path / "file_inside")
    (tmp_path / "deep" / "1" / "2" / "3" / "4").mkdir(parents=True)
    monkeypatch.setattr("omnigent.workspace_fs._MAX_DIRECTORY_CHAIN", 2)
    reader = WorkspaceReader(tmp_path)

    page = reader.list_directory("", limit=100, after=None, collapse_single_child_directories=True)

    leaves = {e["name"]: e.get("leaf_directory_path") for e in page.data}
    assert leaves == {
        "file_inside": "file_inside/a",
        "only_file": None,
        "hidden": "hidden/.git",
        "linked": "linked/a",
        "link_to_chain": None,
        "deep": "deep/1/2",
    }


def test_a_single_child_chain_stops_at_an_unreadable_directory(tmp_path: Path) -> None:
    (tmp_path / "top" / "locked" / "inner").mkdir(parents=True)
    (tmp_path / "top" / "locked").chmod(0)
    try:
        if os.access(tmp_path / "top" / "locked", os.R_OK):
            pytest.skip("running as a user that reads any directory")
        assert single_child_chain(tmp_path / "top") == ["locked"]
    finally:
        (tmp_path / "top" / "locked").chmod(0o755)


async def test_read_file_flags_a_truncated_stream_like_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client_for: ClientFor
) -> None:
    """A cap that splits "é" keeps the text prefix, marked truncated, on every route."""
    monkeypatch.setattr("omnigent.workspace_fs._MAX_READ_BYTES", 2)
    reader = WorkspaceReader(_workspace(tmp_path))
    client = client_for(tmp_path)

    messages = [m async for m in client.read_file(ReadFileRequest(path="café.txt"))]

    metadata = messages[0].metadata
    rest = reader.list_or_read("café.txt")
    assert metadata.truncated is rest["truncated"] is True
    assert metadata.encoding == CONTENT_ENCODING_UTF8
    assert b"".join(m.data for m in messages) == str(rest["content"]).encode() == b"h"


def _workspace_with_escapes(tmp_path: Path) -> Path:
    """A workspace with symlinks that lead out of it, and a FIFO."""
    (tmp_path / "workspace").mkdir()
    root = _workspace(tmp_path / "workspace")
    (tmp_path / "outside.txt").write_text("secret")
    (tmp_path / "outside-link").symlink_to("outside.txt")
    (root / "escape").symlink_to("../outside.txt")
    (root / "up").symlink_to("..")
    os.mkfifo(root / "fifo")
    return root


async def test_stat_path_describes_a_path_as_its_parents_listing_does(
    tmp_path: Path, client_for: ClientFor
) -> None:
    root = _workspace_with_escapes(tmp_path)
    (root / "src" / "inner").symlink_to("main.py")
    client = client_for(root)

    for parent in ("", "src"):
        listed = (await client.list_directory(ListDirectoryRequest(path=parent))).entries
        assert listed
        for entry in listed:
            described = (await client.stat_path(StatPathRequest(path=entry.path))).entry
            assert described == entry, entry.path

    workspace = (await client.stat_path(StatPathRequest(path=""))).entry
    assert (workspace.name, workspace.path, workspace.type) == (
        "workspace",
        "",
        ENTRY_TYPE_DIRECTORY,
    )
    assert not workspace.is_symlink


async def test_read_link_text_returns_a_links_own_text_wherever_it_points(
    tmp_path: Path, client_for: ClientFor
) -> None:
    """Outward and dangling links answer with their text; nothing is followed."""
    root = _workspace_with_escapes(tmp_path)
    client = client_for(root)

    texts = {
        path: (await client.read_link_text(ReadLinkTextRequest(path=path))).target
        for path in ("link.md", "broken", "escape", "up")
    }

    assert texts == {
        "link.md": b"notes.md",
        "broken": b"gone",
        "escape": b"../outside.txt",
        "up": b"..",
    }


@pytest.mark.parametrize(
    ("call", "path", "code"),
    [
        ("stat", "missing.txt", Code.NOT_FOUND),
        ("stat", "../outside.txt", Code.INVALID_ARGUMENT),
        ("stat", "up/outside.txt", Code.INVALID_ARGUMENT),
        ("link", "notes.md", Code.FAILED_PRECONDITION),
        ("link", "src", Code.FAILED_PRECONDITION),
        ("link", "missing", Code.NOT_FOUND),
        ("link", "", Code.INVALID_ARGUMENT),
        ("link", "../outside.txt", Code.INVALID_ARGUMENT),
        # The leaf may point outside, but the path to it may not.
        ("link", "up/outside-link", Code.INVALID_ARGUMENT),
    ],
)
async def test_stat_and_link_refusals_map_to_connect_codes(
    tmp_path: Path, client_for: ClientFor, call: str, path: str, code: Code
) -> None:
    client = client_for(_workspace_with_escapes(tmp_path))

    with pytest.raises(ConnectError) as excinfo:
        if call == "stat":
            await client.stat_path(StatPathRequest(path=path))
        else:
            await client.read_link_text(ReadLinkTextRequest(path=path))
    assert excinfo.value.code == code


@pytest.mark.parametrize(
    ("call", "path", "code"),
    [
        ("read", "missing.txt", Code.NOT_FOUND),
        ("read", "src", Code.NOT_FOUND),
        ("read", "../outside.txt", Code.INVALID_ARGUMENT),
        ("read", "", Code.INVALID_ARGUMENT),
        ("list", "notes.md", Code.NOT_FOUND),
        ("list", "../", Code.INVALID_ARGUMENT),
    ],
)
async def test_errors_map_to_connect_codes(
    tmp_path: Path, client_for: ClientFor, call: str, path: str, code: Code
) -> None:
    client = client_for(_workspace(tmp_path))

    with pytest.raises(ConnectError) as excinfo:
        if call == "read":
            [m async for m in client.read_file(ReadFileRequest(path=path))]
        else:
            await client.list_directory(ListDirectoryRequest(path=path))
    assert excinfo.value.code == code


@PROTOCOLS
async def test_reader_for_refusal_reaches_the_client(
    tmp_path: Path, protocol: ProtocolType
) -> None:
    def refuse(_ctx: object) -> WorkspaceReader:
        raise ConnectError(Code.PERMISSION_DENIED, "not yours")

    app = WorkspaceServiceASGIApplication(WorkspaceService(refuse))
    client = _connect(app, "http://workspace.test", protocol)

    with pytest.raises(ConnectError) as excinfo:
        [m async for m in client.read_file(ReadFileRequest(path="notes.md"))]
    assert excinfo.value.code == Code.PERMISSION_DENIED


@pytest.mark.parametrize(
    ("query", "fields"),
    [
        ("main", {}),
        ("src", {}),
        ("o", {"include": ["*.{py,md}"]}),
        ("x", {"exclude": ["big.*"]}),
    ],
)
async def test_search_files_matches_the_rest_file_search(
    tmp_path: Path, client_for: ClientFor, query: str, fields: dict[str, Any]
) -> None:
    """With ignored files included, a tree within the walk budget answers as REST does."""
    root = _workspace(tmp_path)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "notes.md", "src"], check=True)
    (root / ".gitignore").write_text("big.txt\n")
    reader = WorkspaceReader(root)
    client = client_for(root)

    response = await client.search_files(
        SearchFilesRequest(
            query=query,
            mode=FILE_SEARCH_MODE_SUBSTRING,
            source=FILE_SEARCH_SOURCE_WORKING_TREE,
            include_git_ignored=True,
            **fields,
        )
    )

    rest = reader.search(
        query,
        include=",".join(fields.get("include", [])) or None,
        exclude=",".join(fields.get("exclude", [])) or None,
    )
    assert [
        (
            r.entry.path,
            "directory" if r.entry.type == ENTRY_TYPE_DIRECTORY else "file",
            r.entry.size if r.entry.HasField("size") else None,
        )
        for r in response.results
    ] == [(e["path"], e["type"], e["bytes"]) for e in cast("list[dict[str, Any]]", rest["data"])]
    assert response.truncated is bool(rest["has_more"])


@pytest.mark.parametrize("include_git_ignored", [False, True])
async def test_only_a_working_tree_search_finds_untracked_and_ignored_files(
    tmp_path: Path, client_for: ClientFor, include_git_ignored: bool
) -> None:
    """A request that names no source searches Git's index alone, as one asking for it does."""
    root = _workspace(tmp_path)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "notes.md", "src"], check=True)
    (root / ".gitignore").write_text("build.log\n")
    (root / "build.log").write_text("x")
    (root / "notes_draft.md").write_text("x")
    client = client_for(root)

    def search(**fields: Any) -> Any:
        request = SearchFilesRequest(
            query="o",
            mode=FILE_SEARCH_MODE_SUBSTRING,
            include_git_ignored=include_git_ignored,
            **fields,
        )
        return client.search_files(request)

    working_tree = await search(source=FILE_SEARCH_SOURCE_WORKING_TREE)
    unnamed = await search()
    indexed = await search(source=FILE_SEARCH_SOURCE_GIT_INDEX)

    def paths(response: Any) -> set[str]:
        return {r.entry.path for r in response.results if r.entry.type == ENTRY_TYPE_FILE}

    assert {"notes.md", "notes_draft.md"} <= paths(working_tree)
    assert ("build.log" in paths(working_tree)) is include_git_ignored
    assert not working_tree.untracked_unavailable
    assert working_tree.source == FILE_SEARCH_SOURCE_WORKING_TREE
    for index_only in (unnamed, indexed):
        assert "notes.md" in paths(index_only)
        assert not paths(index_only) & {"notes_draft.md", "build.log", ".gitignore"}
        assert index_only.untracked_unavailable
        assert index_only.source == FILE_SEARCH_SOURCE_GIT_INDEX


@pytest.mark.skipif(shutil.which("rg") is None, reason="needs ripgrep")
@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"case_sensitive": True},
        {"include": "*.{py,md}", "exclude": "big.txt"},
        {"maximum_results": 1},
    ],
)
async def test_search_text_matches_the_rest_content_search(
    tmp_path: Path, client_for: ClientFor, fields: dict[str, Any]
) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.os_env import create_os_environment
    from omnigent.runner.content_search import search_content

    root = _workspace(tmp_path)
    (root / "src" / "more.py").write_text("Title = 'title'\nnothing\n")
    client = client_for(root)
    # Unconfined, as the host's workspaces are.
    spec = OSEnvSpec(type="caller_process", cwd=str(root), sandbox=OSEnvSandboxSpec(type="none"))
    environment = create_os_environment(spec)
    assert environment is not None

    try:
        responses = [
            m async for m in client.search_text(SearchTextRequest(query="title", **fields))
        ]
        rest = await search_content(
            environment,
            "title",
            case_sensitive=fields.get("case_sensitive", False),
            include=fields.get("include", ""),
            exclude=fields.get("exclude", ""),
            limit=fields.get("maximum_results", 500),
        )
    finally:
        environment.close()

    matches = [
        {
            "path": m.path,
            "line": m.line,
            "column": m.column,
            "text": m.text,
            "match_start": m.match_start,
            "match_end": m.match_end,
        }
        for response in responses
        for m in response.matches
    ]
    assert rest["matches"]
    if "maximum_results" in fields:
        # ripgrep searches files in parallel, so which match comes first varies.
        assert len(matches) == len(rest["matches"])
    else:
        assert sorted(matches, key=str) == sorted(rest["matches"], key=str)
    assert responses[-1].done and not any(r.done for r in responses[:-1])
    assert responses[-1].truncated is rest["truncated"]
    assert (responses[-1].warning or None) == rest["warning"]


async def test_base_reads_match_file_reads_and_changes_list_on_every_route(
    tmp_path: Path, client_for: ClientFor
) -> None:
    """An unchanged file reads the same at HEAD as from the disk; a change lists with its blob."""
    root = _workspace(tmp_path)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    for argv in (
        ["init", "-qb", "main"],
        ["add", "notes.md", "big.txt", "src"],
        ["commit", "-qm", "c"],
    ):
        subprocess.run(["git", "-C", str(root), *argv], check=True, env=env)
    (root / "src" / "main.py").write_text("print('changed')\n")
    client = client_for(root)

    changes = await client.list_working_copy_changes(ListWorkingCopyChangesRequest())
    modified = next(f for f in changes.files if f.path == "src/main.py")
    listed = await client.list_repository_refs(ListRepositoryRefsRequest())
    head = changes.base.head
    tree = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "--object-only", head, "big.txt"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    base = [
        m
        async for m in client.read_base_file(
            ReadBaseFileRequest(commit=head, path="big.txt", object=tree)
        )
    ]
    disk = [m async for m in client.read_file(ReadFileRequest(path="big.txt"))]

    # Untracked files are listed as added; the committed ones that didn't change aren't.
    assert {"src/main.py", "café.txt"} <= {f.path for f in changes.files}
    assert not {"notes.md", "big.txt"} & {f.path for f in changes.files}
    assert modified.status == CHANGE_STATUS_MODIFIED
    assert modified.base_object and modified.HasField("working")
    assert listed.refs and not listed.truncated
    context = await client.resolve_repository_context(ResolveRepositoryContextRequest())
    assert context.branch == "main" and context.head_sha == head
    assert b"".join(m.data for m in base) == b"".join(m.data for m in disk)
    assert base[0].metadata.size == disk[0].metadata.size
    assert base[0].metadata.encoding == disk[0].metadata.encoding
    assert base[0].metadata.content_type == disk[0].metadata.content_type


async def test_a_named_folder_and_head_reach_the_host_on_every_route(
    tmp_path: Path, client_for: ClientFor
) -> None:
    """A worktree folder compares on its own, and a named head lists its own commits."""
    root = _repository(tmp_path / "repo")
    _git(root, "worktree", "add", "-q", "-b", "feature", ".worktrees/feature")
    feature = root / ".worktrees" / "feature"
    (feature / "a.txt").write_text("changed in the worktree\n")
    _git(feature, "commit", "-qam", "feature work")
    (feature / "new.txt").write_text("new\n")
    client = client_for(root)

    changes = await client.list_working_copy_changes(
        ListWorkingCopyChangesRequest(repository=".worktrees/feature")
    )
    commits = await client.list_branch_commits(
        ListBranchCommitsRequest(base_revision="main", head_revision="feature")
    )
    with pytest.raises(ConnectError) as refused:
        await client.list_working_copy_changes(ListWorkingCopyChangesRequest(repository=".."))

    assert [file.path for file in changes.files] == ["new.txt"]
    assert changes.base.head == _git(feature, "rev-parse", "HEAD").strip()
    assert [commit.subject for commit in commits.commits] == ["feature work"]
    assert refused.value.code == Code.INVALID_ARGUMENT


def _older_branch_commits_request() -> type[Message]:
    """ListBranchCommitsRequest as a server from before head_revision and repository knew it."""
    from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

    file = descriptor_pb2.FileDescriptorProto(name="older_workspace.proto", package="older")
    message = file.message_type.add(name="ListBranchCommitsRequest")
    message.field.add(
        name="base_revision",
        number=1,
        type=descriptor_pb2.FieldDescriptorProto.TYPE_STRING,
        label=descriptor_pb2.FieldDescriptorProto.LABEL_OPTIONAL,
    )
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClass(
        pool.FindMessageTypeByName("older.ListBranchCommitsRequest")
    )


async def test_a_server_reencoding_a_request_keeps_fields_its_proto_doesnt_know() -> None:
    """The server decodes and re-encodes each call; an older one still forwards newer fields."""
    sent = ListBranchCommitsRequest(
        base_revision="main", head_revision="feature", repository=".worktrees/feature"
    )
    older = _older_branch_commits_request().FromString(sent.SerializeToString())

    forwarded = ListBranchCommitsRequest.FromString(older.SerializeToString())

    assert forwarded == sent


@pytest.mark.parametrize("metadata_listed", [False, True], ids=["no-metadata", "metadata"])
async def test_capabilities_list_the_served_methods(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch, metadata_listed: bool
) -> None:
    # Whether a host lists the metadata features depends on module state other tests can
    # leave behind (a host id, a gh that names logins); pin it both ways.
    monkeypatch.setattr(github_resource, "_in_sandbox", lambda: False)
    pull_request_metadata.reset_for_tests(token_user_flag=True if metadata_listed else None)
    pull_request_metadata.set_host_id("host-1" if metadata_listed else None)
    monkeypatch.setattr(
        pull_request_metadata, "start_capability_check", lambda: pytest.fail("no check here")
    )
    try:
        client = client_for(tmp_path)
        response = await client.get_capabilities(GetCapabilitiesRequest())
    finally:
        pull_request_metadata.reset_for_tests()
        pull_request_metadata.set_host_id(None)
    if metadata_listed and WRITE_ACCOUNT_FEATURE in response.capabilities:
        # Where pull requests are served, the metadata features come with them.
        assert pull_request_metadata.REVALIDATE_CAPABILITY in response.capabilities

    # SearchText is listed exactly where ripgrep is installed, optional features included.
    # Only the server's route serves pull requests, and it lists only what the caller may
    # call; tests/host/test_workspace_api_pull_requests.py covers both.
    pull_requests = {name for name, method in WORKSPACE_METHODS.items() if method.pull_request}
    pull_requests.update(
        {
            WRITE_ACCOUNT_FEATURE,
            pull_request_metadata.CAPABILITY,
            pull_request_metadata.REVALIDATE_CAPABILITY,
        }
    )
    listed = set(response.capabilities) - pull_requests
    assert listed ^ (_RG_METHODS - _WITH_RG) == {
        "ListDirectory",
        "list_directory.collapse_single_child_directories",
        "gitignore",
        "ReadFile",
        "StatPath",
        "ReadLinkText",
        "SearchFiles",
        "search_files.substring",
        "search_files.git_index",
        "search_files.working_tree",
        "search_files.fuzzy",
        "search_files.browse",
        "SearchText",
        "text_search_priority",
        "ResolveWorkingCopyBase",
        "revision_comparison",
        "comparison.repository",
        "ListWorkingCopyChanges",
        "ReadBaseFile",
        "ReadComparisonPatch",
        "ListRepositoryRefs",
        "ListBranchCommits",
        "branch_commits",
        "branch_commits.head",
        "ResolveRepositoryContext",
    }


async def test_capabilities_leave_out_methods_whose_tool_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.host.workspace_service.shutil.which", lambda _name: None)
    app = WorkspaceServiceASGIApplication(WorkspaceService(lambda _ctx: WorkspaceReader(tmp_path)))
    client = _connect(app, "http://workspace.test", ProtocolType.CONNECT)

    response = await client.get_capabilities(GetCapabilitiesRequest())

    assert set(response.capabilities) == {
        "ListDirectory",
        "list_directory.collapse_single_child_directories",
        "ReadFile",
        "StatPath",
        "ReadLinkText",
    }


async def test_capabilities_leave_out_fuzzy_search_where_paths_cant_be_ranked(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.host.workspace_fuzzy._frizbee", lambda: None)
    client = client_for(tmp_path)

    response = await client.get_capabilities(GetCapabilitiesRequest())

    assert "search_files.substring" in response.capabilities
    assert not {"search_files.fuzzy", "search_files.browse"} & set(response.capabilities)


async def test_a_search_mode_not_served_answers_unimplemented(
    tmp_path: Path, client_for: ClientFor, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client that skips GetCapabilities still gets a code it can fall back on."""
    monkeypatch.setattr("omnigent.host.workspace_fuzzy._frizbee", lambda: None)
    client = client_for(tmp_path)

    with pytest.raises(ConnectError) as fuzzy:
        await client.search_files(SearchFilesRequest(query="main"))  # fuzzy, the default

    assert fuzzy.value.code == Code.UNIMPLEMENTED


@PROTOCOLS
@pytest.mark.parametrize(
    ("broken", "code"),
    [
        ({"host": False}, Code.UNAVAILABLE),
        ({"capable": False}, Code.UNIMPLEMENTED),
        ({"sandbox": None}, Code.FAILED_PRECONDITION),
        ({"flag": False}, Code.UNIMPLEMENTED),  # the route 404s; Connect reads that so
    ],
    ids=["host-offline", "host-outdated", "confined-session", "flag-off"],
)
async def test_server_route_refuses_with_a_connect_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    protocol: ProtocolType,
    broken: dict[str, Any],
    code: Code,
) -> None:
    """Clients see a typed error on either protocol, so they can fall back to REST."""
    client = _connect(_server_app(tmp_path, monkeypatch, **broken), _SERVER_BASE, protocol)

    with pytest.raises(ConnectError) as excinfo:
        [m async for m in client.read_file(ReadFileRequest(path="notes.md"))]
    assert excinfo.value.code == code


@PROTOCOLS
async def test_server_route_serves_a_side_chat_from_its_source_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: ProtocolType
) -> None:
    app = _server_app(_workspace(tmp_path), monkeypatch, side_chat=True)
    client = _connect(app, _SERVER_BASE, protocol)

    page = await client.list_directory(ListDirectoryRequest())

    assert "notes.md" in {e.name for e in page.entries}


@pytest.mark.parametrize("content_search", [True, False], ids=["flag-on", "flag-off"])
async def test_server_route_serves_text_search_only_with_its_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_search: bool
) -> None:
    """With its flag off, SearchText is refused and unlisted even when the host serves it."""
    reached: list[str] = []

    async def search_text(
        _self: WorkspaceService, _request: SearchTextRequest, _ctx: object
    ) -> AsyncIterator[SearchTextResponse]:
        reached.append("SearchText")
        yield SearchTextResponse(done=True)

    monkeypatch.setitem(_SERVED, "SearchText", _Served())
    monkeypatch.setattr(WorkspaceService, "search_text", search_text)
    app = _server_app(_workspace(tmp_path), monkeypatch, content_search=content_search)
    client = _connect(app, _SERVER_BASE, ProtocolType.CONNECT)

    capabilities = set((await client.get_capabilities(GetCapabilitiesRequest())).capabilities)
    if content_search:
        searched = [m async for m in client.search_text(SearchTextRequest(query="q"))]
        assert searched[-1].done
    else:
        with pytest.raises(ConnectError) as refused:
            [m async for m in client.search_text(SearchTextRequest(query="q"))]
        assert refused.value.code == Code.UNIMPLEMENTED

    assert ("SearchText" in capabilities) is content_search
    assert reached == (["SearchText"] if content_search else [])


@pytest.mark.parametrize(
    "method",
    ["Bogus", "list_directory", "__init__", "_reader_for", "GetInfo", "OpenWorkspace"],
)
async def test_tunnel_dispatches_only_methods_in_the_table(tmp_path: Path, method: str) -> None:
    """A method name from the wire never selects an attribute the table doesn't list."""
    frame = HostWorkspaceCallFrame(
        request_id="r1", workspace=str(tmp_path), method=method, request=b""
    )

    replies = [
        reply async for reply in serve_tunnel_call(lambda ws: WorkspaceReader(Path(ws)), frame)
    ]

    assert [(r.done, r.error_code) for r in replies] == [(True, Code.UNIMPLEMENTED.value)]


async def test_server_route_readdresses_a_host_on_another_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The REST wrong-replica error lets the client's fetch re-address, as for file reads."""
    app = _server_app(tmp_path, monkeypatch, remote_host=True)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://server") as http:
        response = await http.post(
            f"/v1/sessions/{_SESSION}/workspace"
            "/omnigent.api.workspace.v1alpha1.WorkspaceService/ListDirectory",
            json={},
        )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "wrong_replica"


async def test_host_disconnect_ends_a_waiting_call(tmp_path: Path) -> None:
    """A call waiting on a host that drops gets an error instead of waiting out its timeout."""
    from omnigent.server.workspace_api import HostTarget, HostWorkspaceService

    registry = HostRegistry()
    hello = HostHelloFrame(version="t", frame_protocol_version=1, name="ws")
    conn = registry.register("host_ws", object(), hello, owner=None)  # type: ignore[arg-type]
    registry.send_text = lambda *_: None  # type: ignore[method-assign]
    service = HostWorkspaceService(HostTarget(registry, conn, str(tmp_path)), content_search=False)

    call = asyncio.create_task(service.list_directory(ListDirectoryRequest(), None))  # type: ignore[arg-type]
    await poll_until_async(lambda: conn.pending_workspace_calls, timeout_s=5)
    registry.deregister("host_ws", conn=conn)

    with pytest.raises(ConnectError) as excinfo:
        await call
    assert excinfo.value.code == Code.UNAVAILABLE


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")
async def test_socket_serves_only_valid_tokens_for_this_host(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _workspace(workspace)
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    listener = await start_workspace_socket(lambda ws: WorkspaceReader(Path(ws)), host_id="host_a")
    assert listener is not None
    # The host's own shutdown handlers must stay in charge while the socket runs.
    assert {sig: signal.getsignal(sig) for sig in handlers} == handlers
    key = listener.token_key

    def bearer(
        signing_key: str = key,
        host_id: str = "host_a",
        root: str = str(workspace),
        now: float | None = None,
    ) -> str:
        token, _ = mint_token(
            signing_key, host_id=host_id, session_id="s1", workspace=root, now=now
        )
        return f"Bearer {token}"

    try:
        # Only this user may enter the socket's directory or open the socket.
        assert stat.S_IMODE(listener.path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(listener.path.stat().st_mode) == 0o600
        transport = httpx.AsyncHTTPTransport(uds=str(listener.path))
        async with httpx.AsyncClient(transport=transport, base_url="http://workspace") as http:

            async def list_root(authorization: str | None) -> httpx.Response:
                headers = {"Authorization": authorization} if authorization else {}
                return await http.post(
                    "/omnigent.api.workspace.v1alpha1.WorkspaceService/ListDirectory",
                    json={},
                    headers=headers,
                )

            allowed = await list_root(bearer())
            assert allowed.status_code == 200, allowed.text
            assert {"notes.md", "src"} <= {e["name"] for e in allowed.json()["entries"]}

            refused = {
                "no token": None,
                "not a token": "Bearer not-a-token",
                "another host's token": bearer(host_id="host_b"),
                "another key": bearer(signing_key="another-host-process-key-0123456789"),
                "expired": bearer(now=time.time() - 3600),
            }
            for case, authorization in refused.items():
                response = await list_root(authorization)
                assert response.status_code == 401, case
                assert response.json()["code"] == "unauthenticated", case

            missing = await list_root(bearer(root=str(tmp_path / "gone")))
            assert missing.status_code == 404
    finally:
        await listener.stop()

    assert not listener.path.parent.exists()


async def test_socket_that_cannot_be_prepared_leaves_the_host_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full temp disk or a refused bind turns direct access off instead of failing startup."""

    def no_space(*_args: object, **_kwargs: object) -> str:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("omnigent.host.workspace_binding.tempfile.mkdtemp", no_space)

    assert await start_workspace_socket(lambda ws: WorkspaceReader(Path(ws)), host_id="h") is None


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")
async def test_socket_bound_before_the_service_loads_answers_a_waiting_caller(
    tmp_path: Path,
) -> None:
    """A call made before the service starts is answered once it does, on the announced socket."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _workspace(workspace)
    binding = bind_workspace_socket()
    assert binding is not None
    token, _ = mint_token(
        binding.token_key, host_id="host_a", session_id="s1", workspace=str(workspace)
    )

    # Connect and send before anything serves the socket: the request waits in the backlog.
    reader, writer = await asyncio.open_unix_connection(str(binding.path))
    writer.write(
        b"POST /omnigent.api.workspace.v1alpha1.WorkspaceService/ListDirectory HTTP/1.1\r\n"
        b"Host: workspace\r\nContent-Type: application/json\r\nContent-Length: 2\r\n"
        b"Connection: close\r\nAuthorization: Bearer " + token.encode() + b"\r\n\r\n{}"
    )
    await writer.drain()

    listener = await start_workspace_socket(
        lambda ws: WorkspaceReader(Path(ws)), host_id="host_a", binding=binding
    )
    assert listener is not None
    try:
        assert listener.path == binding.path
        response = await asyncio.wait_for(reader.read(), timeout=5.0)
        assert response.startswith(b"HTTP/1.1 200"), response[:200]
        assert b"notes.md" in response
    finally:
        writer.close()
        await listener.stop()

    assert not binding.path.parent.exists()


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")
async def test_cancelling_socket_startup_stops_the_server_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A start cancelled before the server is up does not leave its serve task running."""
    serving = asyncio.Event()
    serve_cancelled = asyncio.Event()

    class _NeverStartedServer:
        started = False

        def __init__(self, config: object) -> None:
            self.config = config

        async def serve(self, sockets: list[socket.socket]) -> None:
            serving.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                serve_cancelled.set()
                raise

    monkeypatch.setattr("omnigent.host.workspace_service.NoSignalServer", _NeverStartedServer)
    binding = bind_workspace_socket()
    assert binding is not None
    try:
        start = asyncio.create_task(
            start_workspace_socket(
                lambda ws: WorkspaceReader(Path(ws)), host_id="host_a", binding=binding
            )
        )
        await asyncio.wait_for(serving.wait(), timeout=5.0)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start
        await asyncio.wait_for(serve_cancelled.wait(), timeout=5.0)
    finally:
        binding.discard()
