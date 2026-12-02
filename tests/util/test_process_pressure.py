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
