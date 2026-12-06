"""Native runtime ownership must be meaningful in the sweeping process's namespace."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from omnigent.native import owner_claim


def test_owner_claim_round_trip(tmp_path: Path) -> None:
    owner_claim.write_owner_claim(tmp_path)
    claim = owner_claim.read_owner_claim(tmp_path)
    assert claim is not None
    assert claim.pid == os.getpid()
    assert claim.pid_ns == owner_claim.current_pid_namespace()
    assert claim.boot_id == owner_claim.current_boot_id()
    with pytest.raises(ValueError):
        int((tmp_path / "owner.pid").read_text())


@pytest.mark.parametrize("raw", [b"", b"123", b"\xff", b"0\npid_ns=none", b"123\npid_ns="])
def test_invalid_or_legacy_claim_is_unknown(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "owner.pid").write_bytes(raw)
    assert owner_claim.read_owner_claim(tmp_path) is None


@pytest.mark.parametrize(
    ("current_ns", "recorded_ns", "recorded_boot", "alive", "gone", "probe"),
    [
        ("pid:[1]", "pid:[1]", "boot-now", False, True, True),
        ("pid:[1]", "pid:[1]", "boot-now", True, False, True),
        ("pid:[1]", "pid:[2]", "boot-now", False, False, False),
        (None, "none", "boot-now", False, False, False),
        ("pid:[1]", "pid:[2]", "boot-before", True, False, False),
        ("pid:[1]", "pid:[1]", "boot-before", False, False, False),
        ("pid:[1]", "pid:[1]", None, False, False, False),
        ("none", "none", None, False, True, True),
    ],
)
def test_owner_death_requires_resolvable_identity(
    monkeypatch: pytest.MonkeyPatch,
    current_ns: str | None,
    recorded_ns: str,
    recorded_boot: str | None,
    alive: bool,
    gone: bool,
    probe: bool,
) -> None:
    monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: current_ns)
    monkeypatch.setattr(owner_claim, "IS_LINUX", current_ns != "none")
    monkeypatch.setattr(
        owner_claim, "current_boot_id", lambda: None if current_ns == "none" else "boot-now"
    )
    probes: list[int] = []

    def process_alive(pid: int) -> bool:
        probes.append(pid)
        return alive

    claim = owner_claim.OwnerClaim(123, recorded_ns, recorded_boot)
    assert owner_claim.owner_is_gone(claim, process_alive=process_alive) is gone
    assert probes == ([123] if probe else [])


def test_unreadable_linux_namespace_remains_unknown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(owner_claim, "IS_LINUX", True)

    def unreadable(_path: str) -> str:
        raise PermissionError("namespace masked")

    monkeypatch.setattr(owner_claim.os, "readlink", unreadable)
    assert owner_claim.current_pid_namespace() is None
    owner_claim.write_owner_claim(tmp_path)
    assert owner_claim.read_owner_claim(tmp_path) is None


@pytest.mark.parametrize(
    ("raw", "pid"),
    [
        ("2370083", 2370083),
        ("57\n", 57),
        ("", None),
        ("0", None),
        ("-5", None),
        ("12a", None),
        ("57\npid_ns=pid:[1]", None),
        ("\u0661\u0662", None),
    ],
)
def test_only_a_bare_pid_reads_as_an_old_format_marker(
    tmp_path: Path, raw: str, pid: int | None
) -> None:
    (tmp_path / "owner.pid").write_text(raw, encoding="utf-8")
    assert owner_claim.read_legacy_owner_pid(tmp_path) == pid


def test_nested_namespace_pids_are_read_below_this_namespace(tmp_path: Path) -> None:
    for pid, status in {"100": "NSpid:\t100\t7\t1\n", "200": "Name:\tx\nNSpid:\t200\n"}.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "status").write_text(status, encoding="utf-8")
    assert owner_claim.nested_namespace_pids(tmp_path) == frozenset({7, 1})
    # A kernel that lists no NSpid line can't tell, rather than reporting none.
    assert owner_claim.nested_namespace_pids(tmp_path / "missing") is None


@pytest.mark.parametrize(
    ("sweeper_ns", "alive", "nested", "gone"),
    [
        # The host's own namespace: a bare PID means what it says.
        (owner_claim.INITIAL_PID_NAMESPACE, False, frozenset(), True),
        (owner_claim.INITIAL_PID_NAMESPACE, True, frozenset(), False),
        # A sandboxed runner may still hold that number below the host.
        (owner_claim.INITIAL_PID_NAMESPACE, False, frozenset({57}), False),
        (owner_claim.INITIAL_PID_NAMESPACE, False, None, False),
        # From a sandbox every host process looks gone.
        ("pid:[4026533350]", False, frozenset(), False),
        (None, False, frozenset(), False),
        ("none", False, None, True),
        ("none", True, None, False),
    ],
)
def test_an_old_format_owner_is_gone_only_as_seen_from_the_host_namespace(
    monkeypatch: pytest.MonkeyPatch,
    sweeper_ns: str | None,
    alive: bool,
    nested: frozenset[int] | None,
    gone: bool,
) -> None:
    monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: sweeper_ns)
    assert (
        owner_claim.legacy_owner_is_gone(
            57, process_alive=lambda _pid: alive, nested_pids=lambda: nested
        )
        is gone
    )
