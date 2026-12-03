"""Failure-triggered numeric kernel context, without spawning diagnostic work."""

from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from omnigent.util import process_pressure


@pytest.fixture
def pressure_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    proc = tmp_path / "proc/self"
    proc.mkdir(parents=True)
    (proc / "status").write_text("Name:\tprivate-name\nThreads:\t7\n")
    (proc / "cgroup").write_text("0::/user/test\n")
    cgroup = tmp_path / "cgroup/user/test"
    cgroup.mkdir(parents=True)
    monkeypatch.setattr(process_pressure, "_PROC_ROOT", proc.parent)
    monkeypatch.setattr(process_pressure, "_CGROUP_ROOT", tmp_path / "cgroup")
    monkeypatch.setattr(process_pressure, "_last_snapshot_at", float("-inf"))
    monkeypatch.setattr(process_pressure.sys, "platform", "linux")
    return cgroup


def test_failure_records_only_numeric_observer_context(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import resource

    for name, value in {
        "pids.current": "120\n",
        "pids.max": "128\n",
        "pids.events": "max 4\nprivate-name 99\n",
        "memory.current": "4096\n",
        "memory.max": "max\n",
        "memory.events": "oom 2\noom_kill 1\nprivate-name 99\n",
    }.items():
        (pressure_files / name).write_text(value)
    monkeypatch.setattr(resource, "getrlimit", lambda limit: (200, 400))

    def no_worker(*args: object, **kwargs: object) -> None:
        raise AssertionError("diagnostic attempted to start a worker")

    monkeypatch.setattr(process_pressure.threading.Thread, "start", no_worker)
    monkeypatch.setattr(os, "fork", no_worker)
    attrs = process_pressure.resource_pressure_attributes(
        BlockingIOError(errno.EAGAIN, "private failure text"), observer="host"
    )

    assert attrs["pressure_observer_pid"] == os.getpid()
    assert attrs["pressure_scope"] == "observer_process"
    assert attrs["pressure_observer_threads"] == 7
    assert attrs["pressure_nproc_soft"] == 200
    assert attrs["pressure_nproc_hard"] == 400
    assert attrs["pressure_cgroup_pids_current"] == 120
    assert attrs["pressure_cgroup_pids_max"] == 128
    assert attrs["pressure_cgroup_pids_events_max"] == 4
    assert attrs["pressure_cgroup_memory_current"] == 4096
    assert attrs["pressure_cgroup_memory_max"] == -1
    assert attrs["pressure_cgroup_memory_events_oom_kill"] == 1
    assert "private" not in str(attrs)


def test_repeated_failures_are_throttled_and_other_errors_do_not_consume_budget(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(process_pressure.time, "monotonic", lambda: now[0])
    assert (
        process_pressure.resource_pressure_attributes(ValueError("unrelated"), observer="host")
        == {}
    )
    assert process_pressure.resource_pressure_attributes("Cannot fork", observer="runner")
    assert process_pressure.resource_pressure_attributes("EAGAIN", observer="runner") == {}
    now[0] += 300
    assert process_pressure.resource_pressure_attributes(
        RuntimeError("can't start new thread"), observer="host"
    )


@pytest.mark.parametrize(
    "failure",
    [
        "runtime/cgo: pthread_create failed: Resource temporarily unavailable",
        RuntimeError("thread constructor failed: Resource temporarily unavailable"),
    ],
)
def test_native_thread_refusals_get_context(
    pressure_files: Path, failure: str | RuntimeError
) -> None:
    assert process_pressure.resource_pressure_attributes(failure, observer="runner")


@pytest.mark.parametrize("text", ["inspect pthread_create", "resource temporarily unavailable"])
def test_resource_discussion_without_a_refusal_does_not_trigger_snapshot(
    pressure_files: Path, text: str
) -> None:
    assert process_pressure.resource_pressure_attributes(text, observer="runner") == {}


@pytest.mark.parametrize("contents", ["bad", "9" * 4097])
def test_missing_malformed_and_oversized_counters_are_omitted(
    pressure_files: Path, contents: str
) -> None:
    (pressure_files / "pids.current").write_text(contents)
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")
    assert "pressure_cgroup_pids_current" not in attrs
    assert "pressure_cgroup_memory_current" not in attrs


def test_cgroup_path_cannot_escape_root(pressure_files: Path) -> None:
    proc = pressure_files.parents[2] / "proc/self/cgroup"
    proc.write_text("0::/../private\n")
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")
    assert "pressure_cgroup_version" not in attrs


def test_other_platforms_do_not_read_procfs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(process_pressure.sys, "platform", "darwin")
    assert process_pressure.resource_pressure_attributes("EAGAIN", observer="runner") == {}


def test_unlimited_leaf_retains_a_saturated_parent_limit(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (pressure_files / "pids.current").write_text("7\n")
    (pressure_files / "pids.max").write_text("max\n")
    (pressure_files.parent / "pids.current").write_text("128\n")
    (pressure_files.parent / "pids.max").write_text("128\n")
    (pressure_files.parent / "pids.events").write_text("max 4\nprivate-name 99\n")

    def no_worker_or_scan(*args: object, **kwargs: object) -> None:
        raise AssertionError("diagnostic attempted to start or enumerate processes")

    monkeypatch.setattr(process_pressure.threading.Thread, "start", no_worker_or_scan)
    monkeypatch.setattr(os, "fork", no_worker_or_scan)
    monkeypatch.setattr(os, "scandir", no_worker_or_scan)
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")

    assert attrs["pressure_cgroup_pids_max"] == -1
    assert attrs["pressure_cgroup_ancestor_1_pids_max"] == 128
    assert attrs["pressure_cgroup_ancestor_1_pids_current"] == 128
    assert attrs["pressure_cgroup_ancestor_1_pids_events_max"] == 4
    assert attrs["pressure_cgroup_ancestry_scope"] == "mount_visible"
    assert attrs["pressure_cgroup_mount_root_reached"] == 1
    assert attrs["pressure_cgroup_sampled_levels"] == 3
    assert not any(value in str(attrs) for value in (str(pressure_files), "private-name"))


@pytest.mark.parametrize("contents", ["bad", "-2", str(2**64), "9" * 4097])
def test_bad_parent_counter_does_not_hide_other_levels(
    pressure_files: Path, contents: str
) -> None:
    (pressure_files / "pids.max").write_text("64\n")
    (pressure_files.parent / "pids.max").write_text(contents)
    (pressure_files.parents[1] / "pids.max").write_text("256\n")
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")

    assert attrs["pressure_cgroup_pids_max"] == 64
    assert "pressure_cgroup_ancestor_1_pids_max" not in attrs
    assert attrs["pressure_cgroup_ancestor_2_pids_max"] == 256


def test_unreadable_parent_counter_is_not_reported_as_unlimited(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (pressure_files / "pids.max").write_text("64\n")
    denied = pressure_files.parent / "pids.max"
    open_path = Path.open

    def guarded_open(path: Path, *args: object, **kwargs: object):
        if path == denied:
            raise PermissionError("parent counter denied")
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")

    assert attrs["pressure_cgroup_pids_max"] == 64
    assert "pressure_cgroup_ancestor_1_pids_max" not in attrs
    assert attrs["pressure_cgroup_mount_root_reached"] == 1


def test_namespace_root_stops_at_visible_mount(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = pressure_files.parents[2] / "proc/self/cgroup"
    proc.write_text("0::/\n")
    root = pressure_files.parents[1]
    (root / "pids.max").write_text("max\n")
    reads: list[Path] = []
    read_text = process_pressure._read_text

    def bounded_read(path: Path) -> str | None:
        reads.append(path)
        return read_text(path)

    monkeypatch.setattr(process_pressure, "_read_text", bounded_read)
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")

    assert attrs["pressure_cgroup_sampled_levels"] == 1
    assert attrs["pressure_cgroup_mount_root_reached"] == 1
    assert not any("ancestor_" in key for key in attrs)
    assert all(path.is_relative_to(root) for path in reads if "self" not in path.parts)


def test_deep_ancestry_reports_its_bound(
    pressure_files: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relative = Path("private/a/b/c/d")
    leaf = pressure_files / relative
    leaf.mkdir(parents=True)
    proc = pressure_files.parents[2] / "proc/self/cgroup"
    proc.write_text(f"0::/user/test/{relative}\n")
    monkeypatch.setattr(process_pressure, "_CGROUP_MAX_LEVELS", 3)
    reads: list[Path] = []
    read_text = process_pressure._read_text

    def bounded_read(path: Path) -> str | None:
        reads.append(path)
        return read_text(path)

    monkeypatch.setattr(process_pressure, "_read_text", bounded_read)
    attrs = process_pressure.resource_pressure_attributes("EAGAIN", observer="runner")

    assert attrs["pressure_cgroup_sampled_levels"] == 3
    assert attrs["pressure_cgroup_max_levels"] == 3
    assert attrs["pressure_cgroup_mount_root_reached"] == 0
    assert len(reads) <= 14
    assert not any(value in str(attrs) for value in ("private", "/user/test"))
