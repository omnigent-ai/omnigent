"""The runner's terminal-files route: stage one file for the session's own terminal."""

from __future__ import annotations

import logging
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runner.app import create_runner_app
from omnigent.terminals import TerminalRegistry, file_names, file_staging
from omnigent.terminals.file_staging import STAGING_DIRNAME, live_staging_areas
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

FILES = "/v1/sessions/{session}/resources/terminals/{terminal}/files"


def _seed(registry: TerminalRegistry, conversation_id: str, instance: object) -> None:
    slot = registry._by_conversation.setdefault(conversation_id, {})
    slot[(instance.name, instance.session_key)] = instance  # type: ignore[attr-defined]


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "data"
    directory.mkdir(mode=0o700)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(directory))
    monkeypatch.setattr(file_staging, "_process_staging", None)
    return directory


@pytest.fixture
def registry(tmp_path: Path, data_dir: Path) -> TerminalRegistry:
    terminals = TerminalRegistry(conversation_link_base_url="http://127.0.0.1:8000")
    _seed(terminals, "conv_abc", make_test_terminal_instance("bash", "s1", tmp_path))
    _seed(
        terminals, "conv_abc", make_test_terminal_instance("stale", "s3", tmp_path, running=False)
    )
    _seed(terminals, "conv_other", make_test_terminal_instance("other", "s1", tmp_path))
    return terminals


@pytest.fixture
async def client(
    registry: TerminalRegistry, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[httpx.AsyncClient]:
    from omnigent.runtime import _globals

    # The runner app installs its registry process-wide; put the previous one back after.
    monkeypatch.setattr(_globals, "_terminal_registry", _globals._terminal_registry)
    app: FastAPI = create_runner_app(
        terminal_registry=registry,
        server_client=NullServerClient(),  # type: ignore[arg-type]
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as http:
        yield http


async def _stage(
    client: httpx.AsyncClient,
    content: bytes = b"png",
    *,
    name: str = "shot%20one.png",
    session: str = "conv_abc",
    terminal: str = "terminal_bash_s1",
) -> httpx.Response:
    return await client.post(
        FILES.format(session=session, terminal=terminal),
        content=content,
        headers={"Content-Type": "application/octet-stream", "X-Omnigent-Filename": name},
    )


@pytest.mark.asyncio
async def test_says_its_terminal_takes_files_before_any_body(client: httpx.AsyncClient) -> None:
    resp = await client.get(FILES.format(session="conv_abc", terminal="terminal_bash_s1"))

    assert resp.status_code == 200
    assert resp.json() == {"max_bytes": file_names.TERMINAL_FILE_MAX_BYTES}


@pytest.mark.asyncio
async def test_stages_a_private_file_and_answers_its_path(
    client: httpx.AsyncClient, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    resp = await _stage(client)

    assert resp.status_code == 200
    path = Path(resp.json()["path"])
    assert path.read_bytes() == b"png"
    assert path.name == "shot one.png"
    assert path.parent.parent == data_dir / STAGING_DIRNAME / "bash-s1"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "shot one" not in caplog.text and str(path) not in caplog.text


@pytest.mark.asyncio
async def test_replaces_a_refused_character_the_server_let_through(
    client: httpx.AsyncClient,
) -> None:
    resp = await _stage(client, name="a%E2%80%AEb.png")

    assert resp.status_code == 200
    assert Path(resp.json()["path"]).name == "a_b.png"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session", "terminal"),
    [
        ("conv_abc", "terminal_other_s1"),
        ("conv_other", "terminal_bash_s1"),
        ("conv_abc", "terminal_missing_s9"),
        ("conv_abc", "terminal_stale_s3"),
    ],
)
async def test_another_sessions_or_a_stopped_terminal_is_the_same_404(
    client: httpx.AsyncClient, data_dir: Path, session: str, terminal: str
) -> None:
    asked = await client.get(FILES.format(session=session, terminal=terminal))
    sent = await _stage(client, session=session, terminal=terminal)

    for resp in (asked, sent):
        assert resp.status_code == 404
        assert resp.json()["error"]["code"] == "not_found"
    assert not (data_dir / STAGING_DIRNAME).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "code"), [("..", "invalid_name"), ("a%FFb", "invalid_name")])
async def test_refuses_a_name_that_cant_be_staged(
    client: httpx.AsyncClient, data_dir: Path, name: str, code: str
) -> None:
    resp = await _stage(client, name=name)

    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == code
    assert not (data_dir / STAGING_DIRNAME).exists()


@pytest.mark.asyncio
async def test_refuses_a_body_over_the_cap(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, data_dir: Path
) -> None:
    monkeypatch.setattr(file_names, "TERMINAL_FILE_MAX_BYTES", 3)

    resp = await _stage(client, b"four")

    assert resp.status_code == 413
    assert resp.json()["error"]["code"] == "too_large"
    assert not (data_dir / STAGING_DIRNAME).exists()


@pytest.mark.asyncio
async def test_refuses_a_body_without_a_length(client: httpx.AsyncClient, data_dir: Path) -> None:
    async def chunked() -> AsyncIterator[bytes]:
        yield b"png"

    resp = await _stage(client, chunked())  # type: ignore[arg-type]

    assert resp.status_code == 411
    assert resp.json()["error"]["code"] == "length_required"
    assert not (data_dir / STAGING_DIRNAME).exists()


@pytest.mark.asyncio
async def test_refuses_on_windows(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")

    resp = await client.get(FILES.format(session="conv_abc", terminal="terminal_bash_s1"))

    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "unsupported_platform"


@pytest.mark.asyncio
async def test_a_sandboxed_terminal_with_only_its_workspace_writable_is_refused(
    client: httpx.AsyncClient, registry: TerminalRegistry, tmp_path: Path, data_dir: Path
) -> None:
    instance = registry.get("conv_abc", "bash", "s1")
    assert instance is not None
    instance.launch_cwd = str(tmp_path / "work")
    instance.sandbox_policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=None,
        write_roots=[tmp_path / "work"],
        write_files=[],
        allow_network=True,
    )
    before = instance.sandbox_policy.to_jsonable()

    asked = await client.get(FILES.format(session="conv_abc", terminal="terminal_bash_s1"))
    sent = await _stage(client)

    for resp in (asked, sent):
        assert resp.status_code == 409
        assert resp.json()["error"]["code"] == "sandbox_unsupported"
    assert instance.sandbox_policy.to_jsonable() == before
    assert not (data_dir / STAGING_DIRNAME).exists()


@pytest.mark.asyncio
async def test_a_sandboxed_terminal_stages_in_its_private_dir(
    client: httpx.AsyncClient, registry: TerminalRegistry, tmp_path: Path
) -> None:
    instance = registry.get("conv_abc", "bash", "s1")
    assert instance is not None
    instance.private_dir.mkdir(mode=0o700)
    instance.launch_cwd = str(tmp_path / "work")
    instance.sandbox_policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=None,
        write_roots=[tmp_path / "work", instance.private_dir],
        write_files=[],
        allow_network=True,
    )

    resp = await _stage(client)

    assert resp.status_code == 200
    assert Path(resp.json()["path"]).is_relative_to(instance.private_dir / STAGING_DIRNAME)


@pytest.mark.asyncio
async def test_closing_the_terminal_removes_its_staged_files(
    client: httpx.AsyncClient, data_dir: Path
) -> None:
    staged = Path((await _stage(client)).json()["path"])

    closed = await client.delete("/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1")

    assert closed.status_code == 200
    assert not staged.exists()
    assert not (data_dir / STAGING_DIRNAME / "bash-s1").exists()


@pytest.mark.asyncio
async def test_a_shell_that_exits_removes_its_staged_files(
    client: httpx.AsyncClient, registry: TerminalRegistry
) -> None:
    staged = Path((await _stage(client)).json()["path"])
    instance = registry.get("conv_abc", "bash", "s1")

    # The exit path evicts the instance through the registry, as the close route does.
    assert await registry.close("conv_abc", "bash", "s1", expected=instance)

    assert not staged.exists()


@pytest.mark.asyncio
async def test_a_transferred_terminal_keeps_its_staged_files_under_the_new_session(
    client: httpx.AsyncClient,
) -> None:
    staged = Path((await _stage(client)).json()["path"])

    moved = await client.post(
        "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/transfer",
        json={"target_session_id": "conv_new"},
    )

    assert moved.status_code == 200
    assert staged.read_bytes() == b"png"
    assert (await _stage(client, session="conv_abc")).status_code == 404
    second = await _stage(client, session="conv_new")
    assert second.status_code == 200
    assert Path(second.json()["path"]).parent.parent == staged.parent.parent


@pytest.mark.asyncio
async def test_the_sweep_keeps_live_terminals_and_removes_the_rest(
    client: httpx.AsyncClient, registry: TerminalRegistry, data_dir: Path
) -> None:
    staged = Path((await _stage(client)).json()["path"])
    dead = data_dir / STAGING_DIRNAME / "omnigent-terminal-gone" / ("0" * 32)
    dead.mkdir(mode=0o700, parents=True)
    (dead / "a.png").write_bytes(b"x")

    file_staging.terminal_file_staging().sweep(live_staging_areas(registry), data_dir)

    assert staged.read_bytes() == b"png"
    assert not dead.parent.exists()


async def _stage_while(
    client: httpx.AsyncClient, during_body: object, *, length: int = 3
) -> httpx.Response:
    """Stage a file whose body pauses after its first byte, running *during_body* meanwhile."""

    async def body() -> AsyncIterator[bytes]:
        yield b"p"
        await during_body()  # type: ignore[operator]
        yield b"ng"

    return await client.post(
        FILES.format(session="conv_abc", terminal="terminal_bash_s1"),
        content=body(),
        headers={
            "Content-Type": "application/octet-stream",
            "X-Omnigent-Filename": "shot.png",
            "Content-Length": str(length),
        },
    )


@pytest.mark.asyncio
async def test_a_terminal_closed_while_its_file_arrives_gets_no_file(
    client: httpx.AsyncClient, registry: TerminalRegistry, data_dir: Path
) -> None:
    instance = registry.get("conv_abc", "bash", "s1")

    async def close() -> None:
        assert await registry.close("conv_abc", "bash", "s1", expected=instance)

    resp = await _stage_while(client, close)

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "not_found"
    assert not (data_dir / STAGING_DIRNAME / "bash-s1").exists()


@pytest.mark.asyncio
async def test_a_terminal_moved_to_another_session_while_its_file_arrives_gets_no_file(
    client: httpx.AsyncClient, registry: TerminalRegistry, data_dir: Path
) -> None:
    async def move() -> None:
        assert registry.transfer("conv_abc", "conv_new", "bash", "s1")

    resp = await _stage_while(client, move)

    assert resp.status_code == 404
    assert not (data_dir / STAGING_DIRNAME / "bash-s1").exists()


@pytest.mark.asyncio
async def test_a_terminal_moved_during_the_write_loses_only_that_file(
    client: httpx.AsyncClient,
    registry: TerminalRegistry,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    earlier = Path((await _stage(client)).json()["path"])

    def checkpoint(step: str) -> None:
        if step == "written":
            assert registry.transfer("conv_abc", "conv_new", "bash", "s1")

    monkeypatch.setattr(file_staging, "_checkpoint", checkpoint)
    resp = await _stage(client)

    assert resp.status_code == 404
    # The file kept across the move stays; only the one written during it went.
    assert earlier.read_bytes() == b"png"
    assert [drop.name for drop in earlier.parent.parent.iterdir()] == [earlier.parent.name]


# Windows has none of these; a module that reads one at import breaks every runner there.
_POSIX_ONLY = ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK", "geteuid", "fchmod")

_WINDOWS_RUNNER = """
import asyncio, os, sys, tempfile
from pathlib import Path
for name in {posix_only!r}:
    if hasattr(os, name):
        delattr(os, name)

import httpx
import omnigent.runner._entry  # noqa: F401 - the runner's startup imports
from omnigent.runner.app import create_runner_app
from omnigent.terminals import TerminalRegistry
from omnigent.terminals.file_staging import run_terminal_file_sweeper, staging_supported
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

assert not staging_supported()
work = Path(tempfile.mkdtemp())
registry = TerminalRegistry()
instance = make_test_terminal_instance("bash", "s1", work)
registry._by_conversation["conv_abc"] = {{("bash", "s1"): instance}}

async def main():
    # The task runner start launches returns at once instead of failing.
    await asyncio.wait_for(run_terminal_file_sweeper(registry, data_dir=work), 5)
    app = create_runner_app(terminal_registry=registry, server_client=NullServerClient())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        path = "/v1/sessions/conv_abc/resources/terminals/terminal_bash_s1/files"
        probe = await client.get(path)
        sent = await client.post(
            path,
            content=b"png",
            headers={{"Content-Type": "application/octet-stream", "X-Omnigent-Filename": "a.png"}},
        )
    instance._remove_staged_files()
    print(probe.status_code, probe.json()["error"]["code"], sent.status_code)

asyncio.run(main())
"""


def test_a_runner_without_posix_file_primitives_starts_and_says_files_are_unavailable(
    tmp_path: Path,
) -> None:
    import os
    import subprocess

    repo = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "-c", _WINDOWS_RUNNER.format(posix_only=_POSIX_ONLY)],
        cwd=repo,
        env={**os.environ, "OMNIGENT_DATA_DIR": str(tmp_path), "PYTHONPATH": str(repo)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.split()[-3:] == ["409", "unsupported_platform", "409"]


def test_a_failing_staging_cleanup_still_lets_the_close_remove_the_private_dir(
    tmp_path: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    instance = make_test_terminal_instance("bash", "s9", tmp_path)
    instance.private_dir.mkdir()

    def broken() -> None:
        raise RuntimeError("staging unavailable")

    monkeypatch.setattr(file_staging, "terminal_file_staging", broken)
    instance._close_resources()

    assert not instance.private_dir.exists()
