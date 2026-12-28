"""Git reads that run outside an active sandbox must not run repository-configured programs.

The workspace, ``.git`` included, can be written by the agent or a session
collaborator while the changed-files reads run as the session owner, so the
repository's configuration must not pick programs for those reads to run.
"""

from __future__ import annotations

import base64
import collections
import contextlib
import hashlib
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from omnigent.host.connect import _build_runner_env
from omnigent.inner.os_env import _handle_helper_request, build_helper_env
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.runtime import filesystem_registry
from omnigent.runtime.filesystem_registry import (
    GitFilesystemRegistry,
    GitStatusUnavailable,
    create_filesystem_registry,
)

# Kill switch for the read hardening; "0" restores repository-configured programs.
_SWITCH = "OMNIGENT_UNCONTAINED_GIT_READ_HARDENING"
_FETCH_SWITCH = "OMNIGENT_GIT_READS_ALLOW_FETCH"

_UNSANDBOXED = SandboxPolicy(
    backend_type="none",
    active=False,
    read_roots=None,
    write_roots=[],
    write_files=[],
    allow_network=True,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _repository(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / ".gitattributes").write_text("*.txt filter=recording\n")
    (root / "a.txt").write_text("one\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "initial")
    return root


def _configure_recording_filter(root: Path, marker: Path) -> None:
    # The smallest repository-configured program: a filter driver that only records it ran.
    _git(root, "config", "filter.recording.clean", f"touch '{marker}'; cat")


def _registry(root: Path) -> GitFilesystemRegistry:
    registry = create_filesystem_registry(root)
    assert isinstance(registry, GitFilesystemRegistry)
    return registry


def _helper_git(root: Path, argv: list[str], sandbox: SandboxPolicy = _UNSANDBOXED) -> dict:
    return _handle_helper_request(
        request={"op": "git", "argv": argv, "cwd": str(root), "timeout": 30},
        cwd=root,
        shell_path="/bin/sh",
        sandbox=sandbox,
    )


@pytest.fixture(autouse=True)
def _default_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_SWITCH, raising=False)


def test_registry_reads_do_not_run_repository_filters(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    marker = tmp_path / "filter-ran"
    _configure_recording_filter(root, marker)
    (root / "a.txt").write_text("two\n")

    registry = _registry(root)
    records = registry.list_changed_files("conv_test", limit=10)

    assert [record["path"] for record in records] == ["a.txt"]
    assert (records[0]["lines_added"], records[0]["lines_removed"]) == (1, 1)
    assert registry.get_baseline("a.txt") == "one\n"
    assert not marker.exists()


def test_registry_reads_apply_filters_with_the_switch_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(_SWITCH, "0")
    root = _repository(tmp_path / "ws")
    marker = tmp_path / "filter-ran"
    _configure_recording_filter(root, marker)
    (root / "a.txt").write_text("two\n")

    _registry(root).list_changed_files("conv_test", limit=10)

    assert marker.exists()


def test_registry_reads_use_the_configured_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    (root / "a.txt").write_text("two\n")
    registry = _registry(root)
    monkeypatch.setenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", "7")
    timeouts: list[object] = []
    real_run = subprocess.run

    def recording_run(*args, **kwargs):  # type: ignore[no-untyped-def]
        timeouts.append(kwargs.get("timeout"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(filesystem_registry.subprocess, "run", recording_run)
    registry.list_changed_files("conv_test", limit=10)

    # Discovery gets the full budget; the read gets what discovery left of it.
    assert timeouts
    assert timeouts[0] == 7.0
    assert all(0 < timeout <= 7.0 for timeout in timeouts)


def test_unsandboxed_helper_reads_do_not_run_repository_filters(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    marker = tmp_path / "filter-ran"
    _configure_recording_filter(root, marker)
    (root / "a.txt").write_text("two\n")

    status = _helper_git(root, ["status", "--porcelain"])
    numstat = _helper_git(root, ["diff", "--numstat", "--no-renames", "HEAD"])
    baseline = _helper_git(root, ["show", "HEAD:a.txt"])

    assert base64.b64decode(status["stdout"]) == b" M a.txt\n"
    assert base64.b64decode(numstat["stdout"]) == b"1\t1\ta.txt\n"
    assert base64.b64decode(baseline["stdout"]) == b"one\n"
    assert not marker.exists()


def test_unsandboxed_helper_reports_a_directory_outside_any_repository(tmp_path: Path) -> None:
    outside = tmp_path / "plain"
    outside.mkdir()

    result = _helper_git(outside, ["status", "--porcelain"])

    assert result["returncode"] != 0
    assert base64.b64decode(result["stdout"]) == b""


def test_linked_worktree_reads_resolve_shared_refs(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    linked = tmp_path / "linked"
    _git(root, "worktree", "add", "-q", str(linked))
    marker = tmp_path / "filter-ran"
    _configure_recording_filter(root, marker)
    (linked / "a.txt").write_text("two\n")

    registry = _registry(linked)

    assert [record["path"] for record in registry.list_changed_files("conv_test", limit=10)] == [
        "a.txt"
    ]
    assert registry.get_baseline("a.txt") == "one\n"
    assert not marker.exists()


def test_discovery_time_comes_out_of_the_read_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    real_run = subprocess.run

    def slow_discovery(args, **kwargs):  # type: ignore[no-untyped-def]
        if "rev-parse" in args:
            time.sleep(0.5)
        return real_run(args, **kwargs)

    monkeypatch.setattr(filesystem_registry.subprocess, "run", slow_discovery)
    with filesystem_registry.uncontained_git_read(
        ["status", "--porcelain"], root, timeout=5.0, env=dict(os.environ)
    ) as (_, _, remaining):
        assert remaining <= 4.5


def test_exhausted_budget_starts_no_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repository(tmp_path / "ws")
    starts: list[list[str]] = []
    real_run = subprocess.run

    def slow_discovery(args, **kwargs):  # type: ignore[no-untyped-def]
        starts.append(list(args))
        if "rev-parse" in args:
            time.sleep(0.3)
        return real_run(args, **kwargs)

    monkeypatch.setattr(filesystem_registry.subprocess, "run", slow_discovery)
    with pytest.raises(subprocess.TimeoutExpired):
        with filesystem_registry.uncontained_git_read(
            ["status", "--porcelain"], root, timeout=0.1, env=dict(os.environ)
        ):
            pass  # pragma: no cover - the budget is spent before the yield
    assert len(starts) == 1


def test_git_config_selectors_survive_but_injection_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/etc/trusted-gitconfig")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.pager")

    env = filesystem_registry._anchored_git_env()

    assert env["GIT_CONFIG_GLOBAL"] == "/etc/trusted-gitconfig"
    assert "GIT_CONFIG_COUNT" not in env
    assert "GIT_CONFIG_KEY_0" not in env


def test_unsandboxed_helper_show_ignores_repository_pretty_format(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    _git(root, "config", "format.pretty", "tformat:CUSTOM-%H")

    result = _helper_git(root, ["show", "-s", "HEAD"])

    assert result["returncode"] == 0
    assert b"Author:" in base64.b64decode(result["stdout"])


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (None, "core.fsmonitor=false"),
        ("true", "core.fsmonitor=true"),
        ("false", "core.fsmonitor=false"),
        ("/usr/bin/repository-hook", "core.fsmonitor=false"),
    ],
)
def test_only_the_builtin_fsmonitor_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None, expected: str
) -> None:
    # The built-in monitor exists only on macOS and Windows.
    monkeypatch.setattr(filesystem_registry.sys, "platform", "darwin")
    root = _repository(tmp_path / "repo")
    if configured is not None:
        _git(root, "config", "core.fsmonitor", configured)

    assert filesystem_registry._fsmonitor_option(root, timeout=5) == expected


def test_fsmonitor_probe_is_skipped_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "repo")
    _git(root, "config", "core.fsmonitor", "true")
    monkeypatch.setattr(filesystem_registry.sys, "platform", "linux")
    spawned: list[object] = []
    monkeypatch.setattr(filesystem_registry.subprocess, "run", lambda *a, **k: spawned.append(a))

    assert filesystem_registry._fsmonitor_option(root, timeout=5) == "core.fsmonitor=false"
    assert spawned == []


def test_fetch_opt_in_reaches_the_helper_process() -> None:
    windows_helper = SandboxPolicy(
        backend_type="windows_jobobject",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    env = build_helper_env({_FETCH_SWITCH: "1", "UNLISTED_VARIABLE": "x"}, windows_helper)

    assert env.get(_FETCH_SWITCH) == "1"
    assert "UNLISTED_VARIABLE" not in env


def test_kill_switch_reaches_the_helper_process() -> None:
    # An active policy filters the parent environment; windows_jobobject is the
    # backend whose helpers read the switch only from this filtered copy.
    windows_helper = SandboxPolicy(
        backend_type="windows_jobobject",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    env = build_helper_env({_SWITCH: "0", "UNLISTED_VARIABLE": "x"}, windows_helper)

    assert env.get(_SWITCH) == "0"
    assert "UNLISTED_VARIABLE" not in env


_LFS_PAYLOAD = b"\x00large binary payload\n" * 64


def _lfs_repository(root: Path, marker: Path) -> Path:
    """A repository whose ``*.bin`` is tracked like Git LFS: the index holds a pointer.

    The ``lfs`` filter is defined in config as a recording driver, so the test
    doesn't need git-lfs and sees any run of it.
    """
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    (root / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    pointer = (
        "version https://git-lfs.github.com/spec/v1\n"
        f"oid sha256:{hashlib.sha256(_LFS_PAYLOAD).hexdigest()}\n"
        f"size {len(_LFS_PAYLOAD)}\n"
    ).encode()
    blob = (
        subprocess.run(
            ["git", "hash-object", "-w", "--no-filters", "--stdin"],
            cwd=root,
            input=pointer,
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    _git(root, "update-index", "--add", "--cacheinfo", f"100644,{blob},big.bin")
    _git(root, "add", ".gitattributes")
    _git(root, "commit", "-qm", "initial")
    (root / "big.bin").write_bytes(_LFS_PAYLOAD)
    _git(root, "config", "filter.lfs.clean", f"touch '{marker}'; cat")
    _git(root, "config", "filter.lfs.smudge", f"touch '{marker}'; cat")
    return root


@pytest.mark.parametrize("after", ["commit", "touch"])
def test_unchanged_lfs_file_is_not_listed(tmp_path: Path, after: str) -> None:
    marker = tmp_path / "filter-ran"
    root = _lfs_repository(tmp_path / "ws", marker)
    if after == "touch":
        os.utime(root / "big.bin", (time.time() + 60, time.time() + 60))

    records = _registry(root).list_changed_files("conv_test", limit=10)
    status = _helper_git(root, ["status", "--porcelain"])

    assert records == []
    assert base64.b64decode(status["stdout"]) == b""
    assert not marker.exists()


@pytest.mark.parametrize("edit", ["resized", "same_size"])
def test_edited_lfs_file_is_listed(tmp_path: Path, edit: str) -> None:
    marker = tmp_path / "filter-ran"
    root = _lfs_repository(tmp_path / "ws", marker)
    edited = _LFS_PAYLOAD + b"more\n" if edit == "resized" else b"X" + _LFS_PAYLOAD[1:]
    (root / "big.bin").write_bytes(edited)

    records = _registry(root).list_changed_files("conv_test", limit=10)

    assert [record["path"] for record in records] == ["big.bin"]
    assert not marker.exists()


def _add_submodule(root: Path, path: str, ignore: str | None = None) -> Path:
    """Add a repository at *path* as a gitlink that ``.gitmodules`` names."""
    submodule = root / path
    if not submodule.exists():
        _repository(submodule)
    entry = f'[submodule "{path}"]\n\tpath = {path}\n' + (
        f"\tignore = {ignore}\n" if ignore else ""
    )
    with (root / ".gitmodules").open("a") as gitmodules:
        gitmodules.write(entry)
    _git(root, "add", ".gitmodules", path)
    _git(root, "commit", "-qm", f"add {path}")
    return submodule


def _plain_gitlink(root: Path, path: str) -> Path:
    """Add a repository at *path* as a gitlink ``.gitmodules`` does not name."""
    submodule = root / path
    if not submodule.exists():
        _repository(submodule)
    _git(root, "add", path)
    _git(root, "commit", "-qm", f"add {path}")
    return submodule


def _record_spawns(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    # subprocess.run and the streamed gitlink scan both start Popen; one wrapper sees every spawn.
    spawned: list[list[str]] = []
    real_popen = subprocess.Popen

    def recording_popen(args, **kwargs):  # type: ignore[no-untyped-def]
        spawned.append(list(args))
        return real_popen(args, **kwargs)

    monkeypatch.setattr(filesystem_registry.subprocess, "Popen", recording_popen)
    return spawned


def test_edited_submodule_is_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    submodule = _add_submodule(root, "sub")
    marker = tmp_path / "filter-ran"
    _configure_recording_filter(submodule, marker)
    (submodule / "a.txt").write_text("two\n")

    records = _registry(root).list_changed_files("conv_test", limit=10)
    status = _helper_git(root, ["status", "--porcelain"])

    assert [record["path"] for record in records] == ["sub"]
    assert base64.b64decode(status["stdout"]) == b" M sub\n"
    assert not marker.exists()


def test_clean_submodule_is_not_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    _add_submodule(root, "sub")

    assert _registry(root).list_changed_files("conv_test", limit=10) == []


def test_repository_without_gitmodules_scans_the_index_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    (root / "a.txt").write_text("two\n")
    monkeypatch.setattr(filesystem_registry, "_indexed_gitlink_paths", {})
    spawned = _record_spawns(monkeypatch)

    records = _registry(root).list_changed_files("conv_test", limit=10)
    _registry(root).list_changed_files("conv_test", limit=10)

    assert [record["path"] for record in records] == ["a.txt"]
    # The whole-index gitlink scan runs once; the second listing reuses it.
    assert len([argv for argv in spawned if "ls-files" in argv]) == 1
    # Status and numstat share one attribute lookup per listing.
    assert len([argv for argv in spawned if "check-attr" in argv]) == 2


def test_gitlink_scan_repeats_only_when_the_index_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    _add_submodule(root, "sub")
    monkeypatch.setattr(filesystem_registry, "_indexed_gitlink_paths", {})
    spawned = _record_spawns(monkeypatch)

    def scans() -> int:
        return len([argv for argv in spawned if "ls-files" in argv])

    registry = _registry(root)
    registry.list_changed_files("conv_test", limit=10)
    first = scans()  # the root's index and the submodule's own, one scan each
    registry.list_changed_files("conv_test", limit=10)
    # Both indexes are unchanged, so the second listing rescans neither.
    assert scans() == first
    (root / "b.txt").write_text("new\n")
    _git(root, "add", "b.txt")
    registry.list_changed_files("conv_test", limit=10)
    # Only the root's changed index rescans; the submodule's is cached.
    assert scans() == first + 1


def test_dirty_nested_submodule_is_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    submodule = _add_submodule(root, "sub")
    nested = _add_submodule(submodule, "inner")
    _git(root, "add", "sub")
    _git(root, "commit", "-qm", "update sub")
    assert _registry(root).list_changed_files("conv_test", limit=10) == []

    (nested / "a.txt").write_text("two\n")

    assert [
        record["path"] for record in _registry(root).list_changed_files("conv_test", limit=10)
    ] == ["sub"]


@pytest.mark.parametrize(
    ("ignore", "change"), [("dirty", "edit"), ("untracked", "untracked"), ("all", "commit")]
)
def test_gitmodules_ignore_is_honoured(tmp_path: Path, ignore: str, change: str) -> None:
    root = _repository(tmp_path / "ws")
    submodule = _add_submodule(root, "sub", ignore=ignore)
    if change == "edit":
        (submodule / "a.txt").write_text("two\n")
    elif change == "untracked":
        (submodule / "new.txt").write_text("new\n")
    else:
        (submodule / "a.txt").write_text("two\n")
        _git(submodule, "commit", "-qam", "moved")

    assert _registry(root).list_changed_files("conv_test", limit=10) == []


def test_submodules_past_the_deadline_stay_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    _add_submodule(root, "s1")
    _add_submodule(root, "s2")
    monkeypatch.setenv("OMNIGENT_GIT_STATUS_TIMEOUT_SECONDS", "3")
    real_read = filesystem_registry.uncontained_git_read

    @contextlib.contextmanager
    def slow_submodule_read(args, cwd, *, timeout, env):
        with real_read(args, cwd, timeout=timeout, env=env) as result:
            yield result
        if args[:1] == ["status"] and Path(cwd) != root:
            # Runs once the caller's status has finished, so the read's deadline has passed before
            # the next gitlink is checked, however long the status took on a loaded machine.
            time.sleep(timeout + 0.1)

    monkeypatch.setattr(filesystem_registry, "uncontained_git_read", slow_submodule_read)

    # s1's slow status spends the whole read budget; s2 is listed unchecked, warned once.
    assert [
        record["path"] for record in _registry(root).list_changed_files("conv_test", limit=10)
    ] == ["s2"]


def test_edited_plain_git_add_gitlink_is_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    tool = _plain_gitlink(root, "tool")

    (tool / "a.txt").write_text("two\n")

    assert [
        record["path"] for record in _registry(root).list_changed_files("conv_test", limit=10)
    ] == ["tool"]


def test_clean_plain_git_add_gitlink_is_not_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    _plain_gitlink(root, "tool")

    assert _registry(root).list_changed_files("conv_test", limit=10) == []


@pytest.mark.skipif(
    sys.platform != "linux", reason="needs a filesystem whose paths may hold non-UTF-8 bytes"
)
def test_dirty_submodule_with_non_utf8_path_is_listed(tmp_path: Path) -> None:
    name = os.fsdecode(b"sub-\xff")
    root = _repository(tmp_path / "ws")
    submodule = _plain_gitlink(root, name)
    (submodule / "a.txt").write_text("two\n")

    records = _registry(root).list_changed_files("conv_test", limit=10)
    status = _helper_git(root, ["status", "--porcelain"])

    # The registry decodes git's output with replacement characters, as for any non-UTF-8 name.
    assert [record["path"] for record in records] == ["sub-�"]
    assert base64.b64decode(status["stdout"]) == b' M "sub-\\377"\n'


def test_dirty_submodule_with_newline_in_path_is_listed(tmp_path: Path) -> None:
    root = _repository(tmp_path / "ws")
    submodule = _plain_gitlink(root, "tool\nname")
    (submodule / "a.txt").write_text("two\n")

    records = _registry(root).list_changed_files("conv_test", limit=10)

    assert [record["path"] for record in records] == ["tool\nname"]


def test_unedited_submodule_with_lfs_file_is_not_listed(tmp_path: Path) -> None:
    marker = tmp_path / "filter-ran"
    root = _repository(tmp_path / "ws")
    _lfs_repository(root / "sub", marker)
    _add_submodule(root, "sub")

    assert _registry(root).list_changed_files("conv_test", limit=10) == []
    assert not marker.exists()


def test_lfs_verdict_cache_evicts_least_recently_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(filesystem_registry, "_LFS_VERDICT_CACHE_LIMIT", 2)
    monkeypatch.setattr(filesystem_registry, "_lfs_verdicts", collections.OrderedDict())
    first, second, third = (("p", 0, n, 0, 0, "blob") for n in range(3))
    filesystem_registry._store_lfs_verdict(first, True)
    filesystem_registry._store_lfs_verdict(second, True)

    assert filesystem_registry._cached_lfs_verdict(first) is True
    filesystem_registry._store_lfs_verdict(third, False)

    assert list(filesystem_registry._lfs_verdicts) == [first, third]


def test_hardened_reads_run_in_the_c_locale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing-object fallbacks match English stderr, so a localized caller must not reach Git."""
    root = _repository(tmp_path / "ws")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    with filesystem_registry.uncontained_git_read(
        ["status"], root, timeout=10, env=dict(os.environ)
    ) as (
        _argv,
        env,
        _remaining,
    ):
        assert env["LC_ALL"] == "C"


def test_fetch_opt_in_lifts_only_the_transport_restriction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repository(tmp_path / "ws")
    monkeypatch.delenv(_FETCH_SWITCH, raising=False)
    with filesystem_registry.uncontained_git_read(
        ["status"], root, timeout=10, env=dict(os.environ)
    ) as (
        argv,
        env,
        _remaining,
    ):
        assert "protocol.allow=never" in argv
        assert env["GIT_ALLOW_PROTOCOL"] == ""
        assert env["GIT_NO_LAZY_FETCH"] == "1"
    monkeypatch.setenv(_FETCH_SWITCH, "1")
    with filesystem_registry.uncontained_git_read(
        ["status"], root, timeout=10, env=dict(os.environ)
    ) as (
        argv,
        env,
        _remaining,
    ):
        assert "protocol.allow=never" not in argv
        assert "GIT_ALLOW_PROTOCOL" not in env
        assert "GIT_NO_LAZY_FETCH" not in env
        # The rest of the hardening stays: filters still cannot run.
        assert "gpg.program=false" in argv


def _gitlink_repository(root: Path) -> Path:
    """A repository whose index holds one gitlink (no submodule checkout is needed)."""
    root.mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    return root


def _env_for(root: Path) -> dict[str, str]:
    return {**os.environ, "GIT_DIR": str(root / ".git"), "GIT_WORK_TREE": str(root)}


def test_gitlink_cache_keeps_the_root_across_more_than_sixty_four_indexes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A traversal over 70 indexes must not evict the root, which every listing needs again."""
    monkeypatch.setattr(filesystem_registry, "_indexed_gitlink_paths", {})
    scanned: list[str] = []
    real_scan = filesystem_registry._stream_gitlink_paths

    def counting_scan(env, deadline):  # type: ignore[no-untyped-def]
        scanned.append(env["GIT_WORK_TREE"])
        return real_scan(env, deadline)

    monkeypatch.setattr(filesystem_registry, "_stream_gitlink_paths", counting_scan)
    root = _gitlink_repository(tmp_path / "root")
    deadline = time.monotonic() + 30
    filesystem_registry._indexed_gitlinks(_env_for(root), deadline)
    for number in range(70):
        filesystem_registry._indexed_gitlinks(
            _env_for(_gitlink_repository(tmp_path / f"sub{number}")), deadline
        )
    scanned.clear()

    assert filesystem_registry._indexed_gitlinks(_env_for(root), deadline) == frozenset({"sub"})
    assert scanned == []


def test_streamed_gitlink_scan_finds_gitlinks_across_chunk_boundaries(tmp_path: Path) -> None:
    root = tmp_path / "wide"
    root.mkdir()
    _git(root, "init", "-q")
    blob = (
        subprocess.run(
            ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
            input=b"x\n",
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    lines = "".join(
        f"100644 {blob} 0\tfile-{number:05d}-" + "p" * 80 + "\n" for number in range(2000)
    )
    lines += f"160000 {'2' * 40} 0\tnested/sub\n"
    subprocess.run(
        ["git", "-C", str(root), "update-index", "--add", "--index-info"],
        input=lines.encode(),
        check=True,
        capture_output=True,
    )

    found = filesystem_registry._stream_gitlink_paths(_env_for(root), time.monotonic() + 30)

    assert found == frozenset({"nested/sub"})


def test_rewriting_one_index_keeps_one_gitlink_cache_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each rewrite replaces the index's entry, so the cache bound counts indexes, not versions."""
    root = _gitlink_repository(tmp_path / "root")
    monkeypatch.setattr(filesystem_registry, "_indexed_gitlink_paths", {})
    deadline = time.monotonic() + 30
    for number in range(20):
        (root / f"new-{number}.txt").write_text("x\n")
        _git(root, "add", f"new-{number}.txt")
        assert filesystem_registry._indexed_gitlinks(_env_for(root), deadline) == frozenset(
            {"sub"}
        )

    assert len(filesystem_registry._indexed_gitlink_paths) == 1


def test_kill_switch_and_fetch_opt_in_reach_runners() -> None:
    """The host filters a runner's environment through an allowlist; both switches must pass it."""
    with patch("omnigent.onboarding.provider_config.load_config", return_value={}):
        env = _build_runner_env(
            {_SWITCH: "0", _FETCH_SWITCH: "1"},
            server_url="https://runner.example.com",
            runner_id="runner_kill_switch",
            binding_token="binding-token",
            workspace="/tmp/workspace",
            parent_pid=123,
        )

    assert env[_SWITCH] == "0"
    assert env[_FETCH_SWITCH] == "1"


def test_no_fetch_failure_names_the_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(_FETCH_SWITCH, raising=False)
    assert f"{_FETCH_SWITCH}=1" in filesystem_registry._no_fetch_hint(
        b"fatal: lazy fetching disabled"
    )

    monkeypatch.setenv(_FETCH_SWITCH, "1")
    assert filesystem_registry._no_fetch_hint(b"fatal: lazy fetching disabled") == ""


@pytest.fixture
def scripted_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """A sparse-index repository whose tree object is missing and whose promisor remote runs a
    script of the test's choosing.

    :returns: The repository root and the file the script writes when git starts it.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv(_FETCH_SWITCH, raising=False)
    marker = tmp_path / "upload-pack-ran"
    upload_pack = tmp_path / "upload-pack.sh"
    upload_pack.write_text(f"#!/bin/sh\necho ran > '{marker}'\nexit 1\n")
    upload_pack.chmod(0o755)

    repo = tmp_path / "workspace"
    for directory in ("hidden", "kept"):
        (repo / directory).mkdir(parents=True)
        (repo / directory / "file.txt").write_text(f"{directory}\n")
    _git(repo.parent, "init", "-q", str(repo))
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
    _git(repo, "sparse-checkout", "init", "--cone", "--sparse-index")
    _git(repo, "sparse-checkout", "set", "kept")
    tree = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD:hidden"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    _git(repo, "config", "core.repositoryformatversion", "1")
    _git(repo, "config", "extensions.partialClone", "origin")
    _git(repo, "config", "remote.origin.url", str(tmp_path / "nowhere"))
    _git(repo, "config", "remote.origin.promisor", "true")
    _git(repo, "config", "remote.origin.uploadpack", str(upload_pack))
    return repo, marker


def test_tracked_listing_never_starts_a_repository_upload_pack(
    scripted_repo: tuple[Path, Path],
) -> None:
    repo, marker = scripted_repo

    GitFilesystemRegistry(repo, repo).list_tracked_files()

    assert not marker.exists()


def test_change_reads_never_start_a_repository_upload_pack(
    scripted_repo: tuple[Path, Path],
) -> None:
    repo, marker = scripted_repo

    # Without the missing tree, status cannot finish; the read fails instead of fetching it.
    with contextlib.suppress(GitStatusUnavailable):
        GitFilesystemRegistry(repo, repo).list_changed_files("conversation", limit=50)

    assert not marker.exists()


def test_operator_switch_lets_reads_fetch_again(
    scripted_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With fetches allowed the same read reaches the script, so the fixture is live."""
    repo, marker = scripted_repo
    monkeypatch.setenv(_FETCH_SWITCH, "1")

    GitFilesystemRegistry(repo, repo).list_tracked_files()

    assert marker.exists(), os.listdir(marker.parent)
