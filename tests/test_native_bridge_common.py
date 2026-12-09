"""Native bridge cleanup preserves session ownership and private attachment state."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from omnigent.inner.native_attachments import (
    attachment_cache_dir,
    materialize_attachment,
)
from omnigent.native import native_bridge_common, owner_claim
from tests._helpers.native_bridge import isolate_native_bridge_roots, write_dead_owner_marker


def test_write_owner_pid_marker_records_current_pid(tmp_path: Path) -> None:
    """The marker names the process that prepared the dir (owner-pid invariant)."""
    native_bridge_common.write_owner_pid_marker(tmp_path)
    marker = tmp_path / native_bridge_common.OWNER_PID_FILENAME
    assert marker.read_text(encoding="utf-8").splitlines()[0] == str(os.getpid())
    claim = owner_claim.read_owner_claim(tmp_path)
    assert claim is not None
    assert claim.pid == os.getpid()
    assert claim.pid_ns == owner_claim.current_pid_namespace()
    assert claim.boot_id == owner_claim.current_boot_id()


def test_write_owner_pid_marker_swallows_missing_dir(tmp_path: Path) -> None:
    """A best-effort write into a missing dir never raises (crash-time safety)."""
    # No exception even though the target dir does not exist.
    native_bridge_common.write_owner_pid_marker(tmp_path / "does-not-exist")


def test_prune_removes_dead_keeps_live_and_unmarked(tmp_path: Path) -> None:
    """Only provably-dead-owner dirs are pruned; live + unmarked survive."""
    root = tmp_path / "bridge-root"
    root.mkdir()

    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    write_dead_owner_marker(dead_dir / "owner.pid")

    live_dir = root / "liveowner"
    live_dir.mkdir()
    (live_dir / native_bridge_common.OWNER_PID_FILENAME).write_text(
        str(os.getpid()), encoding="utf-8"
    )

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    attachment = {
        "type": "input_file",
        "filename": "bundle.zip",
        "file_data": "data:application/zip;base64,UEsDBA==",
    }
    for bridge_dir in (dead_dir, live_dir, unmarked_dir):
        assert materialize_attachment(attachment, bridge_dir) is not None

    pruned = native_bridge_common.prune_orphaned_dirs(root)

    assert pruned == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()
    assert not attachment_cache_dir(dead_dir).exists()
    assert attachment_cache_dir(live_dir).exists()
    assert attachment_cache_dir(unmarked_dir).exists()


@pytest.mark.parametrize(
    "raw", [pytest.param("not-an-int", id="invalid"), pytest.param("9" * 10000, id="oversized")]
)
def test_prune_ignores_non_dir_entries_and_bad_markers(tmp_path: Path, raw: str) -> None:
    """A stray file and an unparseable marker are left untouched (conservative)."""
    root = tmp_path / "bridge-root"
    root.mkdir()
    (root / "stray-file").write_text("not a dir", encoding="utf-8")
    bad = root / "badmarker"
    bad.mkdir()
    (bad / native_bridge_common.OWNER_PID_FILENAME).write_text(raw, encoding="utf-8")

    eligible = root / "eligible"
    eligible.mkdir()
    write_dead_owner_marker(eligible / "owner.pid")
    assert native_bridge_common.prune_orphaned_dirs(root) == 1
    assert not eligible.exists()
    assert (root / "stray-file").exists()
    assert bad.exists()


def test_prune_missing_root_returns_zero(tmp_path: Path) -> None:
    """A never-created bridge root is a no-op, not an error."""
    assert native_bridge_common.prune_orphaned_dirs(tmp_path / "never-created") == 0


def test_prune_retains_entry_when_eligibility_check_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing retention check keeps that dir and does not stop the sweep."""
    root = tmp_path / "bridge-root"
    failing_dir = root / "failing"
    eligible_dir = root / "eligible"
    for bridge_dir in (failing_dir, eligible_dir):
        bridge_dir.mkdir(parents=True)
        write_dead_owner_marker(bridge_dir / "owner.pid")
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    def _should_prune(bridge_dir: Path) -> bool:
        if bridge_dir == failing_dir:
            raise OSError("unreadable activity timestamp")
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_should_prune) == 1
    assert failing_dir.exists()
    assert not eligible_dir.exists()


def test_prune_retains_entry_reclaimed_during_eligibility_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement runner refreshing owner.pid wins over an in-flight sweep."""
    root = tmp_path / "bridge-root"
    bridge_dir = root / "reclaimed"
    bridge_dir.mkdir(parents=True)
    marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    write_dead_owner_marker(marker)
    monkeypatch.setattr("omnigent.inner.terminal._process_alive", lambda _pid: False)

    def _reclaim(_bridge_dir: Path) -> bool:
        marker.write_text(str(os.getpid()), encoding="utf-8")
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_reclaim) == 0
    assert bridge_dir.exists()


def test_prune_unmarked_dirs_follow_the_retention_policy(tmp_path: Path) -> None:
    """Without a marker the retention policy alone decides; bad markers stay put."""
    root = tmp_path / "bridge-root"
    accepted = root / "accepted"
    rejected = root / "rejected"
    bad = root / "badmarker"
    for bridge_dir in (accepted, rejected, bad):
        bridge_dir.mkdir(parents=True)
    (bad / native_bridge_common.OWNER_PID_FILENAME).write_text("not-an-int", encoding="utf-8")
    seen: list[str] = []

    def _should_prune(bridge_dir: Path) -> bool:
        seen.append(bridge_dir.name)
        return bridge_dir == accepted

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_should_prune) == 1
    assert sorted(seen) == ["accepted", "rejected"]
    assert not accepted.exists()
    assert rejected.exists()
    assert bad.exists()


def test_prune_retains_unmarked_entry_adopted_during_eligibility_check(tmp_path: Path) -> None:
    """A runner writing owner.pid while the retention check runs keeps the dir."""
    root = tmp_path / "bridge-root"
    bridge_dir = root / "adopted"
    bridge_dir.mkdir(parents=True)

    def _adopt(_bridge_dir: Path) -> bool:
        native_bridge_common.write_owner_pid_marker(bridge_dir)
        return True

    assert native_bridge_common.prune_orphaned_dirs(root, should_prune=_adopt) == 0
    assert bridge_dir.exists()
    assert (bridge_dir / native_bridge_common.OWNER_PID_FILENAME).exists()


def test_reap_invokes_prune_for_every_native_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """The dynamic sweep calls each native agent's module-level prune once."""
    agents = (
        SimpleNamespace(key="claude"),
        SimpleNamespace(key="codex"),
        SimpleNamespace(key="antigravity"),
        SimpleNamespace(key="opencode"),
    )
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    called: list[str] = []

    def _recorder(key: str, count: int):
        def _prune() -> int:
            called.append(key)
            return count

        return _prune

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("claude", 1),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.bridge.prune_orphaned_bridge_dirs", _recorder("codex", 2)
    )
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("antigravity", 3),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.opencode_native.bridge.prune_orphaned_bridge_dirs",
        _recorder("opencode", 4),
    )

    total = native_bridge_common.reap_orphaned_native_bridge_dirs()

    assert set(called) == {"claude", "codex", "antigravity", "opencode"}
    assert total == 1 + 2 + 3 + 4


def test_reap_skips_agents_without_a_prune_and_bad_modules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agents whose module lacks a prune (or does not import) are skipped."""
    agents = (
        SimpleNamespace(key="pi"),  # module exists, no prune_orphaned_bridge_dirs
        SimpleNamespace(key="not_a_real_harness"),  # import fails
        SimpleNamespace(key="claude"),  # the one real pruner
    )
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    called: list[str] = []

    def _claude_prune() -> int:
        called.append("claude")
        return 5

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _claude_prune
    )

    total = native_bridge_common.reap_orphaned_native_bridge_dirs()

    assert called == ["claude"]
    assert total == 5


def test_reap_isolates_a_failing_pruner(monkeypatch: pytest.MonkeyPatch) -> None:
    """One harness's prune raising must not abort the sweep of the others."""
    agents = (SimpleNamespace(key="codex"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    def _boom() -> int:
        raise RuntimeError("boom")

    def _ok() -> int:
        return 7

    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge.prune_orphaned_bridge_dirs", _boom)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _ok)

    # codex raises but is swallowed; claude still runs and its count is returned.
    assert native_bridge_common.reap_orphaned_native_bridge_dirs() == 7


def test_reap_isolates_a_module_that_raises_on_import(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bridge module raising a non-ImportError at import time is skipped,
    never propagated — a broken transitive import must not crash startup."""
    agents = (SimpleNamespace(key="broken"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.broken_native_bridge":
            raise RuntimeError("boom at import time")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)

    called: list[str] = []

    def _claude_prune() -> int:
        called.append("claude")
        return 3

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", _claude_prune
    )

    # The broken module's import RuntimeError is swallowed; claude still runs.
    assert native_bridge_common.reap_orphaned_native_bridge_dirs() == 3
    assert called == ["claude"]


def test_reap_logs_an_unavailable_harness_below_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A harness whose bridge cannot import is unavailable, not a session error.

    Several bridges import ``sqlite3`` at module scope, so an interpreter built
    without ``_sqlite3`` cannot import them at all. Skipping them is the sweep's
    documented behaviour, and reporting a documented skip at ERROR made
    maintenance housekeeping read as a mid-session failure.
    """
    agents = (SimpleNamespace(key="unavailable"), SimpleNamespace(key="claude"))
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.harnesses.unavailable_native.bridge":
            raise ModuleNotFoundError("No module named '_sqlite3'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.prune_orphaned_bridge_dirs", lambda: 3
    )

    with caplog.at_level(logging.DEBUG, logger=native_bridge_common.__name__):
        assert native_bridge_common.reap_orphaned_native_bridge_dirs() == 3

    records = [r for r in caplog.records if "unavailable_native" in r.getMessage()]
    assert records, "the skipped harness must still be reported"
    assert [r.levelno for r in records] == [logging.WARNING]


def test_reap_still_errors_on_a_module_that_raises_on_import(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A bridge that imports and then raises is a defect, and keeps its ERROR."""
    agents = (SimpleNamespace(key="broken"),)
    monkeypatch.setattr("omnigent.harness_plugins.native_agents", lambda: agents)

    real_import = native_bridge_common.importlib.import_module

    def _fake_import(name: str, *args: object, **kwargs: object):
        if name == "omnigent.harnesses.broken_native.bridge":
            raise RuntimeError("boom at import time")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(native_bridge_common.importlib, "import_module", _fake_import)

    with caplog.at_level(logging.DEBUG, logger=native_bridge_common.__name__):
        assert native_bridge_common.reap_orphaned_native_bridge_dirs() == 0

    records = [r for r in caplog.records if "broken_native" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.ERROR]


_NATIVE_BRIDGE_HARNESSES = pytest.mark.parametrize(
    ("harness", "dirname"),
    [
        ("antigravity_native", "antigravity-native"),
        ("codex_native", "codex-native"),
        ("opencode_native", "opencode-native"),
        ("pi_native", "pi-native"),
    ],
)


def _run_python(
    code: str, *, cwd: Path | None, data_dir: str | None, home: Path | None = None
) -> str:
    """Run *code* in a fresh interpreter with *cwd* and ``OMNIGENT_DATA_DIR``.

    :param code: Python source passed to ``-c``.
    :param cwd: Working directory of the child, or ``None`` to inherit it.
    :param data_dir: ``OMNIGENT_DATA_DIR`` for the child, or ``None`` to unset it.
    :param home: Home directory for the child, or ``None`` to inherit it.
    :returns: The child's stripped stdout.
    """
    repo_root = Path(__file__).resolve().parents[1]
    pythonpath = os.pathsep.join(filter(None, [str(repo_root), os.environ.get("PYTHONPATH")]))
    env = {**os.environ, "PYTHONPATH": pythonpath}
    env.pop("OMNIGENT_DATA_DIR", None)
    if data_dir is not None:
        env["OMNIGENT_DATA_DIR"] = data_dir
    if home is not None:
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def _bridge_root_code(harness: str) -> str:
    """Return child code that prints *harness*'s import-time bridge root."""
    return f"from omnigent.harnesses.{harness} import bridge; print(bridge._BRIDGE_ROOT)"


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_follows_the_configured_data_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """Two instances with their own data dir never share, or sweep, one bridge root."""
    root = _run_python(_bridge_root_code(harness), cwd=None, data_dir=str(tmp_path))

    assert Path(root).is_absolute()
    assert Path(root) == tmp_path / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_defaults_to_the_home_omnigent_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """With no data dir override, a single instance keeps ``~/.omnigent/<harness>-native``."""
    home = tmp_path / "home"
    home.mkdir()

    root = _run_python(_bridge_root_code(harness), cwd=None, data_dir=None, home=home)

    assert Path(root) == home / ".omnigent" / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_bridge_root_anchors_a_relative_data_dir_in_the_launch_directory(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """A relative data dir becomes absolute against the host's working directory."""
    launch_dir = tmp_path / "launch"
    launch_dir.mkdir()

    root = _run_python(_bridge_root_code(harness), cwd=launch_dir, data_dir="state")

    # The child's cwd is the real path, so compare against the resolved launch dir.
    assert Path(root).is_absolute()
    assert Path(root) == launch_dir.resolve() / "state" / dirname


@_NATIVE_BRIDGE_HARNESSES
def test_relay_in_another_workspace_accepts_the_runner_bridge_dir(
    tmp_path: Path, harness: str, dirname: str
) -> None:
    """The pinned data dir lets a relay started in the workspace find the runner's bridge."""
    launch_dir = tmp_path / "launch"
    workspace = tmp_path / "workspace"
    launch_dir.mkdir()
    workspace.mkdir()

    runner_root, pinned_data_dir = _run_python(
        f"from omnigent.harnesses.{harness} import bridge\n"
        "from omnigent.native import native_bridge_common\n"
        "print(bridge._BRIDGE_ROOT)\n"
        "print(native_bridge_common.native_bridge_data_dir())",
        cwd=launch_dir,
        data_dir="state",
    ).splitlines()
    assert Path(pinned_data_dir) == launch_dir.resolve() / "state"

    # The relay runs in the session's workspace with only the pinned data dir.
    relay_root = _run_python(
        f"from pathlib import Path\n"
        f"from omnigent.harnesses.{harness} import bridge\n"
        "from omnigent.harnesses.claude_native import bridge as relay\n"
        f"relay._trusted_parent_for_bridge_dir(Path({str(Path(runner_root) / 'sess')!r}))\n"
        "print(bridge._BRIDGE_ROOT)",
        cwd=workspace,
        data_dir=pinned_data_dir,
    )

    assert Path(relay_root) == Path(runner_root) == launch_dir.resolve() / "state" / dirname


def test_sweep_qualified_and_legacy_ownership_grid(tmp_path: Path) -> None:
    # Real process claims expose namespace and reboot ambiguities that PID-only checks miss.
    root = tmp_path / "sweep"
    root.mkdir()
    oversized = root / "oversized"
    oversized.mkdir()
    # Invalid ownership must not abort the sweep before an independent dead owner.
    (oversized / "owner.pid").write_text("9" * 10000)
    dead = root / "dead"
    dead.mkdir()
    raw = write_dead_owner_marker(dead / "owner.pid")
    native_bridge_common.write_owner_pid_marker(root)
    for name, marker in {
        "live": (root / "owner.pid").read_text(),
        "foreign_namespace": "\n".join(
            "pid_ns=pid:[foreign]" if line.startswith("pid_ns=") else line
            for line in raw.splitlines()
        )
        + "\n",
        "foreign_boot": raw + "boot=another-boot\n",
        "legacy_live": str(os.getpid()),
        "unknown": "unknown owner",
    }.items():
        directory = root / name
        directory.mkdir()
        (directory / "owner.pid").write_text(marker)
    # Retention accepts all candidates but cannot override live or uncertain owners.
    pruned = native_bridge_common.prune_orphaned_dirs(root, should_prune=lambda path: True)
    expected = {
        "live",
        "foreign_namespace",
        "foreign_boot",
        "legacy_live",
        "unknown",
        "oversized",
    }
    assert pruned == 7 - len(expected)
    assert {p.name for p in root.iterdir() if p.is_dir() and p.name != ".locks"} == expected


@pytest.mark.parametrize("harness", ["claude", "codex", "antigravity", "opencode"])
@pytest.mark.parametrize(
    ("record_owner", "rotated", "bridge_missing", "cache_claim", "removed"),
    [
        ("own", True, False, True, True),
        ("other", True, False, True, False),
        ("other", False, False, True, False),
        (None, True, False, True, False),
        (None, False, False, True, True),
        ("unreadable", False, False, True, False),
        ("own", True, True, True, True),
        ("other", True, True, True, False),
        ("other", False, True, True, False),
        ("own", True, True, False, False),
        ("successor-race", True, True, True, False),
    ],
)
async def test_session_cleanup_ownership_grid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    record_owner: str | None,
    rotated: bool,
    bridge_missing: bool,
    cache_claim: bool,
    removed: bool,
) -> None:
    # Shared bridge IDs after clear/fork make cross-session deletion easy to miss.
    from omnigent.runner.native.orchestration import _delete_native_bridge_dirs

    isolate_native_bridge_roots(tmp_path, monkeypatch)
    module = importlib.import_module(f"omnigent.harnesses.{harness}_native.bridge")
    directory = module.bridge_dir_for_bridge_id("rotated" if rotated else "own")
    directory.mkdir(parents=True)
    record = "bridge.json" if harness == "claude" else "state.json"
    if harness != "claude":
        (directory / "bridge.json").write_text(json.dumps({"token": "secret"}))
    if record_owner is not None:
        initial_owner = "own" if record_owner == "successor-race" else record_owner
        payload = (
            {"active_session_id": initial_owner, "conversation_id": "own"}
            if harness == "claude"
            else {"session_id": initial_owner}
        )
        (directory / record).write_text(
            "broken" if record_owner == "unreadable" else json.dumps(payload)
        )
    native_bridge_common.write_owner_pid_marker(directory)
    cache = attachment_cache_dir(directory)
    cache_owner = cache.with_name(f"{cache.name}.owner.json")
    assert (
        materialize_attachment(
            {"type": "input_file", "filename": "attachment", "file_data": "data:;base64,eA=="},
            directory,
        )
        is not None
    )
    if not cache_claim:
        cache_owner.unlink(missing_ok=True)
    if bridge_missing:
        # Persistent ownership must survive loss of the volatile bridge record.
        shutil.rmtree(directory)
    label = "omnigent." + harness + "_native.bridge_id"
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"labels": {label: "rotated"}})
    )
    if record_owner == "successor-race":
        # Pause at the cache lock or legacy deletion so both paths expose successor publication.
        lock_path = cache.parent / ".locks" / f"{cache.name}.lock"
        selected = threading.Event()
        successor_ready = threading.Event()
        cleanup_thread: list[int] = []
        real_open = os.open

        def gate_cache_lock(path, flags, *args, **kwargs):
            if (
                Path(path) in (lock_path, cache)
                and not selected.is_set()
                and cleanup_thread
                and threading.get_ident() == cleanup_thread[0]
            ):
                selected.set()
                assert successor_ready.wait(15), "successor never released cache cleanup"
            return real_open(path, flags, *args, **kwargs)

        async def clean():
            async with httpx.AsyncClient(
                transport=transport, base_url="http://server.test"
            ) as client:
                await _delete_native_bridge_dirs(server_client=client, session_id="own")

        def run_cleanup():
            cleanup_thread.append(threading.get_ident())
            asyncio.run(clean())

        with monkeypatch.context() as gate:
            gate.setattr(os, "open", gate_cache_lock)
            cleanup = asyncio.create_task(asyncio.to_thread(run_cleanup))
            try:
                assert await asyncio.to_thread(selected.wait, 15), (
                    "cleanup did not reach cache lock"
                )
                directory.mkdir(parents=True, exist_ok=True)
                (directory / record).write_text(
                    json.dumps(
                        {
                            "active_session_id": "successor",
                            "conversation_id": "successor",
                            "session_id": "successor",
                        }
                    )
                )
                successor_file = materialize_attachment(
                    {
                        "type": "input_file",
                        "filename": "successor",
                        "file_data": "data:;base64,eQ==",
                    },
                    directory,
                )
                assert successor_file is not None
                assert successor_file.read_bytes() == b"y"
            finally:
                successor_ready.set()
                await cleanup
        assert successor_file.read_bytes() == b"y", "predecessor deleted successor cache bytes"
        assert json.loads(cache_owner.read_text())["session_id"] == "successor"
        return
    async with httpx.AsyncClient(transport=transport, base_url="http://server.test") as client:
        await _delete_native_bridge_dirs(server_client=client, session_id="own")
    assert directory.exists() is (not removed and not bridge_missing)
    assert cache.exists() is not removed
    if cache_claim and record_owner in ("own", "other"):
        assert cache_owner.exists() is not removed


@pytest.mark.posix_only
@pytest.mark.parametrize("entry_path", ["materialize", "cleanup"])
@pytest.mark.parametrize("existing", [False, True], ids=["new-root", "existing-0755"])
async def test_attachment_root_is_private_before_cache_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry_path: str, existing: bool
) -> None:
    # Intermediate mkdir permissions can expose every session's attachment names.
    import stat

    from omnigent.runner.native.orchestration import _delete_native_bridge_dirs

    isolate_native_bridge_roots(tmp_path / "bridges", monkeypatch)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    directory = tmp_path / "bridge"
    directory.mkdir()
    root = attachment_cache_dir(directory).parent
    if existing:
        root.mkdir(parents=True)
        root.chmod(0o755)
    original_open = os.open

    def check_private_at_lock(path, flags, *args, **kwargs):
        if Path(path).parent == root / ".locks":
            assert stat.S_IMODE(root.stat().st_mode) == 0o700
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", check_private_at_lock)
    previous_umask = os.umask(0o022)
    try:
        if entry_path == "materialize":
            assert (
                materialize_attachment(
                    {"type": "input_file", "filename": "file", "file_data": "data:;base64,eA=="},
                    directory,
                )
                is not None
            )
        else:
            await _delete_native_bridge_dirs(server_client=None, session_id="own")
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
    finally:
        os.umask(previous_umask)
