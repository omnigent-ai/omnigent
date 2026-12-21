"""Staging files sent to a terminal on its host: no links followed, nothing outside the anchor."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from omnigent.terminals import file_staging
from omnigent.terminals.file_staging import (
    STAGING_DIRNAME,
    STALE_AFTER_S,
    StagingArea,
    StagingRefused,
    TerminalFileStaging,
    check_staging_anchor,
    staging_area_for,
)
from tests._helpers.polling import poll_until_async
from tests.budgets import budget

KEY = "omnigent-terminal-ab12cd"
_BWRAP = pytest.mark.skipif(shutil.which("bwrap") is None, reason="bwrap not installed")
_NOT_ROOT = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores directory permissions"
)


@pytest.fixture
def anchor(tmp_path: Path) -> Path:
    directory = tmp_path / "anchor"
    directory.mkdir(mode=0o700)
    return directory


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    """A directory a swapped link points at; nothing may ever appear in it."""
    directory = tmp_path / "outside"
    directory.mkdir()
    (directory / "sentinel").write_text("keep")
    return directory


@pytest.fixture(autouse=True)
def _no_rmtree(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("staging must never remove with rmtree")

    monkeypatch.setattr(shutil, "rmtree", refuse)


def _race(monkeypatch: pytest.MonkeyPatch, step: str, action: Callable[[], None]) -> list[str]:
    """Run *action* once when staging reaches *step*; returns the steps seen."""
    seen: list[str] = []

    def checkpoint(name: str) -> None:
        seen.append(name)
        if name == step and seen.count(step) == 1:
            action()

    monkeypatch.setattr(file_staging, "_checkpoint", checkpoint)
    return seen


def _files_below(root: Path) -> list[Path]:
    return sorted(path for path in root.rglob("*") if path.is_file() or path.is_symlink())


def _staging(
    *, terminal_quota: int = 1 << 30, runner_quota: int = 1 << 31, max_file_bytes: int = 1 << 20
) -> TerminalFileStaging:
    return TerminalFileStaging(
        terminal_quota=terminal_quota, runner_quota=runner_quota, max_file_bytes=max_file_bytes
    )


def _area(anchor: Path, key: str = KEY) -> StagingArea:
    return StagingArea(anchor=anchor, key=key)


def test_stages_a_private_file_in_a_fresh_drop_dir(anchor: Path) -> None:
    path = _staging().stage(_area(anchor), "shot one.png", b"png")

    assert path.read_bytes() == b"png"
    assert path.name == "shot one.png"
    assert path.parent.parent == anchor / STAGING_DIRNAME / KEY
    assert len(path.parent.name) == 32
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700


def test_case_fold_twins_land_in_their_own_drops(anchor: Path) -> None:
    staging = _staging()
    upper = staging.stage(_area(anchor), "A.png", b"upper")
    lower = staging.stage(_area(anchor), "a.png", b"lower")

    assert upper.parent != lower.parent
    assert (upper.read_bytes(), lower.read_bytes()) == (b"upper", b"lower")


def test_the_same_name_twice_is_never_reused(anchor: Path) -> None:
    staging = _staging()
    first = staging.stage(_area(anchor), "a.png", b"1")
    second = staging.stage(_area(anchor), "a.png", b"2")

    assert first != second
    assert (first.read_bytes(), second.read_bytes()) == (b"1", b"2")


def test_replaces_refused_characters_in_the_name(anchor: Path) -> None:
    path = _staging().stage(_area(anchor), "a‮b\x1b.png", b"x")

    assert path.name == "a_b_.png"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a\0b", "a" * 300])
def test_refuses_a_name_that_cant_be_one_file(anchor: Path, name: str) -> None:
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), name, b"x")

    assert refused.value.code == "invalid_name"
    assert not (anchor / STAGING_DIRNAME).exists()


def test_refuses_a_file_over_the_cap(anchor: Path) -> None:
    with pytest.raises(StagingRefused) as refused:
        _staging(max_file_bytes=3).stage(_area(anchor), "a.png", b"four")

    assert refused.value.code == "too_large"


def test_refuses_past_the_terminal_quota_rather_than_evicting(anchor: Path) -> None:
    staging = _staging(terminal_quota=10)
    kept = staging.stage(_area(anchor), "a.png", b"x" * 8)

    with pytest.raises(StagingRefused) as refused:
        staging.stage(_area(anchor), "b.png", b"x" * 3)

    assert refused.value.code == "terminal_quota"
    assert kept.read_bytes() == b"x" * 8
    assert staging.stage(_area(anchor, "other-terminal"), "b.png", b"x" * 3).exists()


def test_refuses_past_the_runner_quota_across_terminals(anchor: Path, tmp_path: Path) -> None:
    other_anchor = tmp_path / "other"
    other_anchor.mkdir(mode=0o700)
    staging = _staging(runner_quota=10)
    staging.stage(_area(anchor), "a.png", b"x" * 6)
    staging.stage(_area(other_anchor, "terminal-two"), "a.png", b"x" * 4)

    with pytest.raises(StagingRefused) as refused:
        staging.stage(_area(anchor, "terminal-three"), "a.png", b"x")

    assert refused.value.code == "runner_quota"


def test_removes_a_partial_file_when_the_write_fails(
    anchor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes = 0
    real_write = os.write

    def failing_write(fd: int, data: bytes | memoryview) -> int:
        nonlocal writes
        writes += 1
        if writes > 1:
            raise OSError(28, "No space left on device")
        return real_write(fd, bytes(data[:2]))

    monkeypatch.setattr(os, "write", failing_write)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"abcdef")

    assert refused.value.code == "failed"
    assert _files_below(anchor) == []


def test_refuses_on_windows(anchor: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsupported_platform"


# Without O_NONBLOCK a FIFO planted at the name would block the open; without O_CLOEXEC a
# shell the runner starts meanwhile would inherit the descriptor.
@pytest.mark.parametrize("primitive", file_staging._POSIX_PRIMITIVES)
def test_refuses_where_any_posix_primitive_is_missing(
    anchor: Path, monkeypatch: pytest.MonkeyPatch, primitive: str
) -> None:
    monkeypatch.delattr(os, primitive)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsupported_platform"
    assert _files_below(anchor) == []


# --- The anchor and the levels below it ---


def test_refuses_a_symlinked_anchor(tmp_path: Path, outside: Path) -> None:
    link = tmp_path / "link"
    link.symlink_to(outside)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(link), "a.png", b"x")

    assert refused.value.code == "unsafe_anchor"
    assert _files_below(outside) == [outside / "sentinel"]


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777])
def test_refuses_a_shared_writable_anchor(anchor: Path, mode: int) -> None:
    anchor.chmod(mode)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsafe_anchor"


def test_refuses_an_anchor_owned_by_someone_else(
    anchor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(anchor).st_uid + 1)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsafe_anchor"


def test_the_anchor_check_refuses_what_staging_would_and_creates_nothing(
    tmp_path: Path, anchor: Path, outside: Path
) -> None:
    link = tmp_path / "link"
    link.symlink_to(outside)

    check_staging_anchor(_area(anchor))
    assert _files_below(anchor) == []
    with pytest.raises(StagingRefused) as refused:
        check_staging_anchor(_area(link))
    assert refused.value.code == "unsafe_anchor"
    anchor.chmod(0o777)
    with pytest.raises(StagingRefused) as refused:
        check_staging_anchor(_area(anchor))
    assert refused.value.code == "unsafe_anchor"


@pytest.mark.parametrize("level", ["staging", "key"])
def test_refuses_a_symlinked_lower_level(anchor: Path, outside: Path, level: str) -> None:
    if level == "staging":
        (anchor / STAGING_DIRNAME).symlink_to(outside)
    else:
        (anchor / STAGING_DIRNAME).mkdir(mode=0o700)
        (anchor / STAGING_DIRNAME / KEY).symlink_to(outside)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsafe_anchor"
    assert _files_below(outside) == [outside / "sentinel"]


def test_refuses_a_lower_level_others_can_read(anchor: Path) -> None:
    (anchor / STAGING_DIRNAME).mkdir(mode=0o755)
    (anchor / STAGING_DIRNAME).chmod(0o755)

    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "unsafe_anchor"


# --- Swaps while staging ---


def _drop_dirs(anchor: Path) -> list[Path]:
    return list((anchor / STAGING_DIRNAME / KEY).iterdir())


@pytest.mark.parametrize("planted", ["symlink", "fifo"])
def test_refuses_when_the_name_appears_before_the_create(
    anchor: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    def plant() -> None:
        target = _drop_dirs(anchor)[0] / "a.png"
        if planted == "symlink":
            target.symlink_to(outside / "sentinel")
        else:
            os.mkfifo(target)

    _race(monkeypatch, "before-create", plant)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "changed"
    assert (outside / "sentinel").read_text() == "keep"
    assert _files_below(outside) == [outside / "sentinel"]


@pytest.mark.parametrize("swapped", ["drop", "key", "staging"])
def test_a_level_swapped_for_a_link_before_the_create_writes_nothing_outside(
    anchor: Path, outside: Path, monkeypatch: pytest.MonkeyPatch, swapped: str
) -> None:
    def swap() -> None:
        drop = _drop_dirs(anchor)[0]
        level = {"drop": drop, "key": drop.parent, "staging": drop.parent.parent}[swapped]
        level.rename(level.with_name(level.name + ".moved"))
        level.symlink_to(outside)

    _race(monkeypatch, "before-create", swap)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    # Written through the original descriptors, then found not to be at the typed path.
    assert refused.value.code == "changed"
    assert _files_below(outside) == [outside / "sentinel"]
    assert [path for path in _files_below(anchor) if not path.is_symlink()] == []


def test_an_anchor_swapped_after_its_check_refuses_and_leaves_nothing(
    anchor: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = anchor.with_name("anchor.moved")

    def swap() -> None:
        anchor.rename(moved)
        anchor.symlink_to(outside)

    _race(monkeypatch, "anchor-opened", swap)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "changed"
    assert _files_below(outside) == [outside / "sentinel"]
    assert _files_below(moved) == []


# --- Removal ---


def test_remove_clears_the_terminal_and_keeps_others(anchor: Path) -> None:
    staging = _staging()
    staging.stage(_area(anchor), "a.png", b"x")
    other = staging.stage(_area(anchor, "other-terminal"), "b.png", b"y")

    staging.remove(_area(anchor))

    assert not (anchor / STAGING_DIRNAME / KEY).exists()
    assert other.read_bytes() == b"y"
    staging.remove(_area(anchor, "other-terminal"))
    assert not (anchor / STAGING_DIRNAME).exists()


def test_removal_unlinks_a_swapped_in_link_and_never_follows_it(
    anchor: Path, outside: Path
) -> None:
    staging = _staging()
    staged = staging.stage(_area(anchor), "a.png", b"x")
    staged.unlink()
    staged.symlink_to(outside / "sentinel")
    (staged.parent / "dir-link").symlink_to(outside)

    staging.remove(_area(anchor))

    assert not (anchor / STAGING_DIRNAME).exists()
    assert (outside / "sentinel").read_text() == "keep"


def test_removal_of_a_drop_dir_swapped_for_a_link_leaves_its_target(
    anchor: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    staging = _staging()
    drop = staging.stage(_area(anchor), "a.png", b"x").parent
    moved = drop.with_name("moved")

    def swap() -> None:
        if drop.is_dir() and not drop.is_symlink():
            drop.rename(moved)
            drop.symlink_to(outside)

    # Fires before the first descent into the key dir's entries: swap the drop dir there.
    seen: list[str] = []

    def checkpoint(name: str) -> None:
        seen.append(name)
        if name == "before-descend" and seen.count(name) == 2:
            swap()

    monkeypatch.setattr(file_staging, "_checkpoint", checkpoint)
    staging.remove(_area(anchor))

    assert not drop.is_symlink() and not drop.exists()
    assert sorted(os.listdir(outside)) == ["sentinel"]
    assert (outside / "sentinel").read_text() == "keep"


def test_removal_leaves_anything_deeper_than_the_layout(anchor: Path) -> None:
    staging = _staging()
    drop = staging.stage(_area(anchor), "a.png", b"x").parent
    (drop / "nested").mkdir()
    (drop / "nested" / "deep.txt").write_text("deep")

    staging.remove(_area(anchor))

    assert (drop / "nested" / "deep.txt").read_text() == "deep"
    assert not (drop / "a.png").exists()


def test_quota_counts_only_the_layout(anchor: Path) -> None:
    staging = _staging(terminal_quota=4)
    drop = staging.stage(_area(anchor), "a.png", b"xx").parent
    (drop / "nested").mkdir()
    (drop / "nested" / "deep.bin").write_bytes(b"x" * 100)

    assert staging.stage(_area(anchor), "b.png", b"xx").exists()


# --- Sweep ---


def test_sweep_removes_dead_terminals_and_stale_staging(anchor: Path, tmp_path: Path) -> None:
    now = 10 * STALE_AFTER_S
    staging = TerminalFileStaging(clock=lambda: now)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    dead = staging.stage(_area(anchor, "dead"), "a.png", b"x")
    fresh = staging.stage(_area(anchor, "fresh"), "a.png", b"x")
    stale = staging.stage(_area(private, "stale"), "a.png", b"x")
    os.utime(stale.parent.parent, (now - STALE_AFTER_S - 1,) * 2)
    os.utime(fresh.parent.parent, (now - 60,) * 2)

    staging.sweep({"fresh": _area(anchor, "fresh"), "stale": _area(private, "stale")}, anchor)

    assert not dead.exists()
    assert fresh.read_bytes() == b"x"
    assert not stale.exists()


def test_sweep_ignores_names_that_arent_keys(anchor: Path) -> None:
    (anchor / STAGING_DIRNAME).mkdir(mode=0o700)
    (anchor / STAGING_DIRNAME / ".hidden").mkdir()

    _staging().sweep({}, anchor)

    assert (anchor / STAGING_DIRNAME / ".hidden").is_dir()


# --- Where a terminal's files go ---


def _area_for(tmp_path: Path, **overrides: object) -> StagingArea:
    private = tmp_path / "private"
    private.mkdir(exist_ok=True)
    options: dict[str, object] = {
        "key": KEY,
        "sandboxed": True,
        "write_roots": [tmp_path / "work", private],
        "copy_on_write_roots": None,
        "workspace": tmp_path / "work",
        "private_dir": private,
        "data_dir": tmp_path / "data",
    }
    options.update(overrides)
    return staging_area_for(**options)  # type: ignore[arg-type]


def test_an_unsandboxed_terminal_stages_in_the_data_dir(tmp_path: Path) -> None:
    area = _area_for(tmp_path, sandboxed=False)

    assert area == StagingArea(anchor=tmp_path / "data", key=KEY)


def test_a_sandboxed_terminal_stages_in_its_private_write_root(tmp_path: Path) -> None:
    assert _area_for(tmp_path).anchor == tmp_path / "private"


@pytest.mark.parametrize(
    ("label", "overrides"),
    [
        ("a cwd-only policy", {"write_roots": "cwd"}),
        ("a private dir inside the workspace", {"workspace": "tmp"}),
        ("a copy-on-write root over it", {"copy_on_write_roots": "tmp"}),
        ("a copy-on-write root under it", {"copy_on_write_roots": "private-child"}),
    ],
)
def test_a_sandboxed_terminal_without_a_safe_root_is_refused(
    tmp_path: Path, label: str, overrides: dict[str, str]
) -> None:
    resolved = {
        "cwd": [tmp_path / "work"],
        "tmp": tmp_path,
        "private-child": tmp_path / "private" / "root",
    }
    options: dict[str, object] = {}
    for name, value in overrides.items():
        target = resolved[value]
        options[name] = (
            target if name == "workspace" else (target if isinstance(target, list) else [target])
        )
    with pytest.raises(StagingRefused) as refused:
        _area_for(tmp_path, **options)

    assert refused.value.code == "sandbox_unsupported", label


@pytest.mark.parametrize("key", ["", ".", "..", "a/b", "x" * 129])
def test_a_bad_key_is_refused(tmp_path: Path, key: str) -> None:
    with pytest.raises(StagingRefused):
        _area_for(tmp_path, key=key)


# --- Inside a real bwrap sandbox ---


@pytest.fixture
def sandboxed_run(tmp_path: Path) -> Iterator[Callable[[str], subprocess.CompletedProcess[str]]]:
    """Run Python source in bwrap, with only the workspace and the private dir writable."""
    from omnigent.inner.sandbox import SandboxPolicy, _project_root, create_exec_launcher

    workspace = tmp_path / "work"
    workspace.mkdir()
    private = tmp_path / "private"
    private.mkdir(mode=0o700, exist_ok=True)
    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[_project_root(), Path(sys.prefix), Path(sys.base_prefix)],
        write_roots=[workspace, private],
        write_files=[],
        allow_network=False,
        cwd_allow_hidden=["*"],
    )
    launcher = create_exec_launcher(os.path.realpath(sys.executable), policy)
    before = policy.to_jsonable()

    def run(source: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [launcher, "-c", source],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    try:
        yield run
    finally:
        os.unlink(launcher)
        assert policy.to_jsonable() == before


@_BWRAP
def test_a_file_staged_in_the_private_dir_is_readable_in_the_sandbox(
    tmp_path: Path, sandboxed_run: Callable[[str], subprocess.CompletedProcess[str]]
) -> None:
    area = _area_for(tmp_path)
    path = _staging().stage(area, "shot one.png", b"inside")

    result = sandboxed_run(f"print(open({str(path)!r}, 'rb').read().decode())")

    assert result.returncode == 0, result.stderr[-400:]
    assert result.stdout.strip() == "inside"


@_BWRAP
def test_a_swap_from_inside_the_sandbox_writes_nothing_outside(
    tmp_path: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandboxed_run: Callable[[str], subprocess.CompletedProcess[str]],
) -> None:
    area = _area_for(tmp_path)
    # The sandbox can't see ``outside``; it links the drop dir at the host path anyway.
    outcome: list[subprocess.CompletedProcess[str]] = []

    def swap() -> None:
        drop = _drop_dirs(area.anchor)[0]
        outcome.append(
            sandboxed_run(
                "import os\n"
                f"os.rename({str(drop)!r}, {str(drop) + '.moved'!r})\n"
                f"os.symlink({str(outside)!r}, {str(drop)!r})\n"
            )
        )

    _race(monkeypatch, "before-create", swap)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(area, "a.png", b"x")

    assert outcome[0].returncode == 0, outcome[0].stderr[-400:]
    assert refused.value.code == "changed"
    assert _files_below(outside) == [outside / "sentinel"]


@_BWRAP
def test_a_swap_from_inside_the_sandbox_during_removal_leaves_the_target(
    tmp_path: Path,
    outside: Path,
    sandboxed_run: Callable[[str], subprocess.CompletedProcess[str]],
) -> None:
    area = _area_for(tmp_path)
    staging = _staging()
    staged = staging.stage(area, "a.png", b"x")
    result = sandboxed_run(
        "import os\n"
        f"os.unlink({str(staged)!r})\n"
        f"os.symlink({str(outside / 'sentinel')!r}, {str(staged)!r})\n"
        f"os.symlink({str(outside)!r}, {str(staged.parent / 'dir-link')!r})\n"
    )
    assert result.returncode == 0, result.stderr[-400:]

    staging.remove(area)

    assert not (area.anchor / STAGING_DIRNAME).exists()
    assert sorted(os.listdir(outside)) == ["sentinel"]
    assert (outside / "sentinel").read_text() == "keep"


def test_sweep_keeps_a_terminal_another_runner_still_runs_until_stale(anchor: Path) -> None:
    now = 10 * STALE_AFTER_S
    staging = TerminalFileStaging(clock=lambda: now)
    elsewhere = staging.stage(_area(anchor, "elsewhere"), "a.png", b"x")
    stale_elsewhere = staging.stage(_area(anchor, "stale-elsewhere"), "a.png", b"x")
    os.utime(elsewhere.parent.parent, (now - 60,) * 2)
    os.utime(stale_elsewhere.parent.parent, (now - STALE_AFTER_S - 1,) * 2)

    staging.sweep({}, anchor, is_live_elsewhere=lambda key: key.endswith("elsewhere"))

    assert elsewhere.read_bytes() == b"x"
    assert not stale_elsewhere.exists()


async def test_the_sweeper_sweeps_at_start_and_keeps_going(
    anchor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from omnigent.terminals import TerminalRegistry

    monkeypatch.setattr(file_staging, "_process_staging", None)
    dead = file_staging.terminal_file_staging().stage(_area(anchor, "dead"), "a.png", b"x")
    sweeps: list[None] = []
    real_sweep = TerminalFileStaging.sweep

    def counting_sweep(self: TerminalFileStaging, *args: object, **kwargs: object) -> None:
        sweeps.append(None)
        real_sweep(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(TerminalFileStaging, "sweep", counting_sweep)
    task = asyncio.create_task(
        file_staging.run_terminal_file_sweeper(
            TerminalRegistry(), data_dir=anchor, interval_s=0.01
        )
    )
    try:
        await poll_until_async(lambda: len(sweeps) >= 2, timeout_s=budget(5), interval_s=0.01)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not dead.exists()


def test_a_terminals_own_writes_count_toward_its_quota_but_never_the_runners(
    anchor: Path, tmp_path: Path
) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    staging = _staging(terminal_quota=10, runner_quota=10)
    sandboxed = _area(private, "sandboxed")
    drop = staging.stage(sandboxed, "a.png", b"x").parent
    # The sandboxed terminal can write in its own staging; that fills only its own quota.
    (drop / "filler.bin").write_bytes(b"x" * 1000)

    with pytest.raises(StagingRefused) as refused:
        staging.stage(sandboxed, "b.png", b"x")

    assert refused.value.code == "terminal_quota"
    assert staging.stage(_area(anchor, "other-terminal"), "a.png", b"x" * 9).exists()


def test_the_runner_quota_frees_what_a_removed_terminal_staged(anchor: Path) -> None:
    staging = _staging(runner_quota=10)
    staging.stage(_area(anchor, "first"), "a.png", b"x" * 10)
    staging.remove(_area(anchor, "first"))

    assert staging.stage(_area(anchor, "second"), "a.png", b"x" * 10).exists()


@_NOT_ROOT
def test_removal_a_terminal_blocks_leaves_entries_and_logs_no_name(
    anchor: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    staging = _staging()
    staged = staging.stage(_area(anchor), "secret-name.png", b"x")
    # A sandboxed terminal can make its own drop dir read-only.
    staged.parent.chmod(0o500)
    caplog.set_level(logging.DEBUG)
    try:
        staging.remove(_area(anchor))
    finally:
        staged.parent.chmod(0o700)

    assert staged.exists()
    assert "secret-name" not in caplog.text
    assert "left" in caplog.text


def test_discard_removes_one_drop_and_frees_its_quota(anchor: Path) -> None:
    staging = _staging(runner_quota=10)
    kept = staging.stage(_area(anchor), "a.png", b"x" * 5)
    dropped = staging.stage(_area(anchor), "b.png", b"x" * 5)

    staging.discard(_area(anchor), dropped)

    assert not dropped.parent.exists()
    assert kept.read_bytes() == b"x" * 5
    assert staging.stage(_area(anchor, "other"), "c.png", b"x" * 5).exists()


def test_discard_ignores_a_path_outside_the_terminals_staging(anchor: Path, outside: Path) -> None:
    staging = _staging()
    kept = staging.stage(_area(anchor), "a.png", b"x")

    staging.discard(_area(anchor), outside / "0123456789abcdef0123456789abcdef" / "sentinel")
    staging.discard(_area(anchor, "other"), kept)

    assert kept.exists()
    assert (outside / "sentinel").read_text() == "keep"


@_NOT_ROOT
def test_a_staging_dir_the_terminal_made_read_only_refuses_rather_than_raising(
    anchor: Path,
) -> None:
    # A sandboxed terminal can chmod its own staging dir; 0500 still passes the mode check.
    (anchor / STAGING_DIRNAME).mkdir(mode=0o700)
    (anchor / STAGING_DIRNAME).chmod(0o500)
    try:
        with pytest.raises(StagingRefused) as refused:
            _staging().stage(_area(anchor), "a.png", b"x")
    finally:
        (anchor / STAGING_DIRNAME).chmod(0o700)

    assert refused.value.code == "failed"


def test_a_full_disk_while_making_a_level_refuses(
    anchor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno

    def full(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "mkdir", full)
    with pytest.raises(StagingRefused) as refused:
        _staging().stage(_area(anchor), "a.png", b"x")

    assert refused.value.code == "failed"
