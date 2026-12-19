"""
Pytest fixtures shared across ``tests/inner/`` test files.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import inspect
import json
import logging
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Iterator
from types import SimpleNamespace
from typing import TextIO

import pytest
import pytest_asyncio

from tests import _model_pools
from tests.inner.git_ssh_fixture import ssh_git_server as ssh_git_server


@pytest.fixture
def short_tmp_parent() -> Iterator[pathlib.Path]:
    """A short-pathed temp dir under ``/tmp`` for Unix-socket-binding tests.

    macOS caps an ``AF_UNIX`` path at ~103 bytes and its ``$TMPDIR`` is already
    ~48 bytes, so pytest's ``tmp_path`` (which embeds the test name) overflows
    before a socket filename is appended (issue #4279). Tests that bind a real
    Unix socket — the private tmux server, the egress proxy — must place it
    under a short parent. Production sockets already live under a short
    ``$TMPDIR/omnigent-...`` path, so this is a test-path artifact only.
    """
    parent = pathlib.Path(tempfile.mkdtemp(prefix="omni-inner-", dir="/tmp"))
    try:
        yield parent
    finally:
        shutil.rmtree(parent, ignore_errors=True)


@pytest.fixture(autouse=True)
def _stub_executor_catalog_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep executor unit tests deterministic without catalog auth or network access."""

    from omnigent.models.model_catalog import ModelListing

    def _resolve(provider_name: str, *, family: str, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(model_id=f"catalog-{provider_name}-{family}-default")

    def _listing(_provider: object) -> ModelListing:
        return ModelListing(
            source="none",
            verified=False,
            models=(),
            note="stubbed for executor unit tests",
        )

    monkeypatch.setattr("omnigent.models.model_catalog.resolve_catalog_model", _resolve)
    monkeypatch.setattr("omnigent.models.model_catalog.listing_for_provider", _listing)


# Diagnostic: dump every thread's stack every 90s. The dispatcher's
# stderr lands in the workflow log directly, but xdist workers route
# their stderr through execnet -- writing to sys.stderr in a worker
# silently disappears. Route worker dumps to a file in
# PYTEST_PROGRESS_LOG_DIR (uploaded as an artifact by integration.yml)
# so each gw{N}'s stack frames are recoverable post-mortem.
_worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
_log_dir_env = os.environ.get("PYTEST_PROGRESS_LOG_DIR")
_stack_dump_file: TextIO
if _log_dir_env:
    _log_dir = pathlib.Path(_log_dir_env)
    _log_dir.mkdir(parents=True, exist_ok=True)
    _stack_dump_file = open(  # noqa: SIM115  -- kept open for the process lifetime
        _log_dir / f"thread-stacks-{_worker}.log", "w", buffering=1
    )
else:
    _stack_dump_file = sys.stderr


def _dump_thread_stacks_forever(interval: float, out: TextIO) -> None:
    """Write every thread's Python stack to *out* every *interval* seconds.

    Not ``faulthandler.dump_traceback_later``: its watchdog thread walks
    other threads' frames without the GIL and can segfault the worker.
    """
    while True:
        time.sleep(interval)
        try:
            names = {thread.ident: thread.name for thread in threading.enumerate()}
            lines = [f"\n--- thread stacks at {time.time():.3f} ---\n"]
            for ident, frame in sys._current_frames().items():
                lines.append(f"\nThread {ident:#x} ({names.get(ident, '?')}):\n")
                lines.extend(traceback.format_stack(frame))
            out.write("".join(lines))
            out.flush()
        except Exception:
            continue


threading.Thread(
    target=_dump_thread_stacks_forever,
    args=(90.0, _stack_dump_file),
    name="omnigent-test-stack-dump",
    daemon=True,
).start()


# Diagnostic: dump asyncio.all_tasks() every 60s during async tests.
# The thread-stack dump shows live threads, but async coroutines
# that have yielded sit in the loop's task list without any C frame --
# the main thread's stack just shows ``select()``. To see which awaits
# are stuck, schedule a periodic ``loop.call_later`` from inside an
# autouse fixture and dump every Task's stack.
if _log_dir_env:
    _asyncio_tasks_path: pathlib.Path | None = (
        pathlib.Path(_log_dir_env) / f"asyncio-tasks-{_worker}.log"
    )
else:
    _asyncio_tasks_path = None


def _coro_chain(coro: object) -> list[tuple[str, str, int]]:
    """Walk ``cr_await`` to list the full await chain for a coroutine.

    ``Task.print_stack`` only shows the outermost coroutine's frame --
    nested ``await`` calls aren't traversed. Walk the chain manually so
    we can see ``test -> session.call -> run_single_turn -> ...`` all
    the way to the actual blocking await.
    """
    frames: list[tuple[str, str, int]] = []
    seen: set[int] = set()
    cur: object | None = coro
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        # coroutine: cr_frame / cr_await
        # async generator: ag_frame / ag_await
        # generator-based coro: gi_frame / gi_yieldfrom
        frame = (
            getattr(cur, "cr_frame", None)
            or getattr(cur, "ag_frame", None)
            or getattr(cur, "gi_frame", None)
        )
        name = getattr(cur, "__qualname__", type(cur).__name__)
        if frame is not None:
            frames.append((name, frame.f_code.co_filename, frame.f_lineno))
        nxt = (
            getattr(cur, "cr_await", None)
            or getattr(cur, "ag_await", None)
            or getattr(cur, "gi_yieldfrom", None)
        )
        # async-generator __anext__ exposes its inner coroutine via
        # ``ag_await`` after the first send; before that, the iterator
        # protocol may surface a ``_GeneratorWrapper``-like object that
        # wraps the next coroutine via the same ``cr_await`` chain.
        cur = nxt
    return frames


def _dump_asyncio_tasks() -> None:
    if _asyncio_tasks_path is None:
        return
    try:
        with open(_asyncio_tasks_path, "a") as f:
            f.write(f"\n--- asyncio.all_tasks() at {time.time():.3f} ---\n")
            for task in asyncio.all_tasks():
                f.write(f"\nTask {task!r}\n")
                for name, filename, lineno in _coro_chain(task.get_coro()):
                    f.write(f"  {name} ({filename}:{lineno})\n")
            # ``cr_await`` doesn't traverse through ``async for`` --
            # the awaited ``async_generator_asend`` hides the wrapped
            # generator. Sweep gc for every live async generator and
            # walk its own await chain so suspended frames inside
            # ``stream_turn``, ``executor.run_turn``, etc. are visible.
            f.write("\n--- live async generators ---\n")
            for obj in gc.get_objects():
                if not inspect.isasyncgen(obj):
                    continue
                if obj.ag_frame is None:
                    continue
                f.write(f"\nAsyncGen {obj!r}\n")
                for name, filename, lineno in _coro_chain(obj):
                    f.write(f"  {name} ({filename}:{lineno})\n")
    except Exception as exc:  # pragma: no cover - diagnostic, never fail
        sys.stderr.write(f"_dump_asyncio_tasks failed: {exc!r}\n")


@pytest_asyncio.fixture(autouse=True)
async def _hang_diagnostic_task_dumper() -> asyncio.AsyncGenerator[None, None]:
    """Schedule a periodic asyncio task-stack dump while a test runs."""
    if _asyncio_tasks_path is None:
        yield
        return
    loop = asyncio.get_running_loop()
    handle: asyncio.TimerHandle | None = None

    def _tick() -> None:
        nonlocal handle
        _dump_asyncio_tasks()
        handle = loop.call_later(60.0, _tick)

    handle = loop.call_later(60.0, _tick)
    try:
        yield
    finally:
        if handle is not None:
            handle.cancel()


_PROCESS_TREE_SCRIPT = """
import pathlib, subprocess, sys, threading
out = pathlib.Path(sys.argv[1])
pids = []
def spawn_from_worker_thread():
    pids.append(subprocess.Popen(["sleep", "60"]).pid)
    threading.Event().wait()
worker = threading.Thread(target=spawn_from_worker_thread, daemon=True)
worker.start()
shell = subprocess.Popen(["sh", "-c", 'sleep 60 & echo $! > "$1"; wait', "sh", sys.argv[2]])
pids.append(shell.pid)
grandchild = pathlib.Path(sys.argv[2])
while len(pids) < 2 or not grandchild.exists() or not grandchild.read_text().strip():
    threading.Event().wait(0.01)
pids.append(int(grandchild.read_text()))
out.with_suffix(".tmp").write_text(" ".join(map(str, pids)))
out.with_suffix(".tmp").replace(out)
threading.Event().wait()
"""


@pytest.fixture
def process_tree(tmp_path: pathlib.Path) -> Iterator[tuple[subprocess.Popen[bytes], set[int]]]:
    """A live tree: one child forked by a worker thread, one by the main thread
    with a grandchild below it. Yields the root and its descendant PIDs."""
    import psutil

    pids_path = tmp_path / "tree.pids"
    root = subprocess.Popen(
        [sys.executable, "-c", _PROCESS_TREE_SCRIPT, str(pids_path), str(tmp_path / "gc.pid")]
    )
    try:
        deadline = time.monotonic() + 10
        while not pids_path.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        yield root, {int(pid) for pid in pids_path.read_text().split()}
    finally:
        descendants: list[psutil.Process] = []
        with contextlib.suppress(psutil.Error):
            descendants = psutil.Process(root.pid).children(recursive=True)
        for process in descendants:
            with contextlib.suppress(psutil.Error):
                process.kill()
        root.kill()
        root.wait(timeout=5)


class ProcfsFaults:
    """Faults for exact procfs paths, applied at ``open``/``os.listdir``/``os.path.exists``.

    ``errors`` maps a path to the exception reading it raises, ``contents`` maps a
    file to the bytes it returns, and ``missing`` lists paths that don't exist.
    """

    def __init__(self) -> None:
        self.errors: dict[str, OSError] = {}
        self.contents: dict[str, bytes] = {}
        self.missing: set[str] = set()

    def break_children_lists(self, kind: str, root: int, descendants: set[int]) -> None:
        """Make the walk unusable: ``kernel`` (no children files), ``root`` or ``descendant``."""
        if kind == "kernel":
            own = os.getpid()
            self.missing.add(f"/proc/{own}/task/{own}/children")
        elif kind == "root":
            self.errors[f"/proc/{root}/task"] = PermissionError("injected")
        else:
            for pid in descendants:
                self.errors[f"/proc/{pid}/task"] = PermissionError("injected")


@pytest.fixture
def procfs_faults(monkeypatch: pytest.MonkeyPatch) -> Iterator[ProcfsFaults]:
    """Inject procfs read faults; every other path reads the real filesystem."""
    import builtins
    import io

    from omnigent.inner import _proc

    faults = ProcfsFaults()
    real_open, real_listdir, real_exists = builtins.open, os.listdir, os.path.exists

    def fake_open(file: object, *args: object, **kwargs: object) -> object:
        path = os.fspath(file) if isinstance(file, (str, os.PathLike)) else None
        if path in faults.errors:
            raise faults.errors[path]
        if path in faults.contents:
            return io.BytesIO(faults.contents[path])
        return real_open(file, *args, **kwargs)  # type: ignore[call-overload]

    def fake_listdir(path: str = ".") -> list[str]:
        if os.fspath(path) in faults.errors:
            raise faults.errors[os.fspath(path)]
        return real_listdir(path)

    def fake_exists(path: str) -> bool:
        return os.fspath(path) not in faults.missing and real_exists(path)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(os, "listdir", fake_listdir)
    monkeypatch.setattr(os.path, "exists", fake_exists)
    _proc._proc_children_root.cache_clear()
    yield faults
    _proc._proc_children_root.cache_clear()


def advertise_router(
    router_dir: pathlib.Path,
    *,
    session_id: str | None = "conv_abc",
    **extra: object,
) -> pathlib.Path:
    """Write a subagent-router advertisement into *router_dir*.

    Shared by the claude and codex router-hook suites. The filename comes
    from the hook script's own ``ADVERTISEMENT_FILE`` constant, so renaming
    it fails these tests instead of quietly making every advertisement
    invisible to the hook under test.

    :param router_dir: Bridge/router directory the hook is pointed at.
    :param session_id: Baked-in session id; ``None`` omits the key so the
        hook has to fall back to its env/bridge-config sources.
    :param extra: Extra advertisement keys to merge in.
    :returns: *router_dir*, for use as the hook's ``--bridge-dir``.
    """
    from omnigent.inner.hook_scripts import subagent_router

    # A live ``pid`` by default: the hook rejects an advertisement without
    # one, since the runner always writes it.
    payload: dict[str, object] = {
        "url": "http://127.0.0.1:1/",
        "token": "t0k",
        "pid": os.getpid(),
        **extra,
    }
    if session_id is not None:
        payload["session_id"] = session_id
    (router_dir / subagent_router.ADVERTISEMENT_FILE).write_text(json.dumps(payload))
    return router_dir


def advertise_relay_tools(bridge_dir: pathlib.Path, *tool_names: str) -> pathlib.Path:
    """Write a ``tool_relay.json`` advertising *tool_names* into *bridge_dir*.

    The hook reads this to decide whether a deny reason may name
    ``sys_session_create``. The filename comes from the hook script's own
    constant so a rename fails these tests instead of silently reading nothing.

    :param bridge_dir: Bridge directory the hook is pointed at.
    :param tool_names: Omnigent tool names to advertise; none writes an empty
        list, which is how "the session holds no spawn tool" is expressed.
    :returns: *bridge_dir*, for use as the hook's ``--bridge-dir``.
    """
    from omnigent.inner.hook_scripts import subagent_router

    payload = {
        "url": "http://127.0.0.1:2/",
        "token": "relay-t0k",
        "pid": os.getpid(),
        "tools": [{"name": name, "input_schema": {"type": "object"}} for name in tool_names],
    }
    (bridge_dir / subagent_router._TOOL_RELAY_FILE).write_text(json.dumps(payload))
    return bridge_dir


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    if "model_name" not in metafunc.fixturenames:
        return
    marker = metafunc.definition.get_closest_marker("model")
    if marker and len(marker.args) > 1:
        metafunc.parametrize("model_name", marker.args, indirect=True)


@pytest.fixture
def model_name(request: pytest.FixtureRequest) -> str:
    """Resolve the model for this test: param > ``model`` marker > ``--model``.

    Explicit choices skip :mod:`tests._model_pools` spreading but still
    rotate on ``llm_flaky`` reruns; the ``--model`` default is also
    spread when ``OMNIGENT_TEST_MODEL_SPREAD`` is on.

    :param request: Pytest fixture request for the consuming test.
    :returns: The model name to use, e.g. ``"databricks-claude-sonnet-4-6"``.
    """
    if hasattr(request, "param") and request.param is not None:
        return _model_pools.resolve_model(request.param, spread=False)
    marker = request.node.get_closest_marker("model")
    if marker and marker.args:
        return _model_pools.resolve_model(marker.args[0], spread=False)
    return _model_pools.resolve_model(request.config.getoption("--model"))


# Harnesses whose model traffic flows through OpenAI's cyber_policy
# content classifier: gpt-5-4-mini (openai-agents) and gpt-5-5
# (codex). claude-sdk routes through Anthropic and is unaffected.
_OPENAI_CYBER_POLICY_HARNESSES = frozenset({"openai-agents", "codex"})


@pytest.fixture(autouse=True)
def _capture_codex_executor_diag(caplog: pytest.LogCaptureFixture) -> None:
    """Lower threshold so codex executor diag logs appear in junit failure reports."""
    caplog.set_level(logging.INFO, logger="omnigent.inner.codex_executor")


@pytest.fixture(autouse=True)
def _skip_openai_cyber_policy_blocked(request: pytest.FixtureRequest) -> None:
    """
    Skip tests marked ``openai_cyber_policy_blocked`` on harnesses
    that route through OpenAI's content classifier.
    """
    if request.node.get_closest_marker("openai_cyber_policy_blocked") is None:
        return
    if request.config.getoption("--harness") not in _OPENAI_CYBER_POLICY_HARNESSES:
        return
    pytest.skip("OpenAI cyber_policy classifier blocks this prompt")


def pytest_configure(config: pytest.Config) -> None:
    """Register the inner-suite's custom pytest markers.

    :param config: Pytest config object.
    """
    config.addinivalue_line(
        "markers",
        "openai_cyber_policy_blocked: skip on harnesses routed through OpenAI's "
        "content classifier (openai-agents, codex)",
    )
    config.addinivalue_line(
        "markers",
        "codex_async_handoff_flaky: marks a two-turn async-handoff test that "
        "intermittently flakes on codex; reruns up to 2x when --harness=codex.",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """
    Attach a ``flaky(reruns=2)`` marker to every test bearing the
    ``codex_async_handoff_flaky`` marker, but only when the suite is
    running on the codex harness. claude-sdk and openai-agents have
    never reproduced this flake, so a failure there should fail loud
    on the first attempt rather than retry and potentially mask a real
    regression.

    :param config: Pytest config object.
    :param items: The collected test items pytest is about to run.
    """
    if config.getoption("--harness") != "codex":
        return
    for item in items:
        if item.get_closest_marker("codex_async_handoff_flaky") is None:
            continue
        item.add_marker(pytest.mark.flaky(reruns=2, reruns_delay=1))
