"""The reads ``/health`` keeps for a couple of seconds behind its session liveness check."""

from __future__ import annotations

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.server.health_liveness_cache import (
    DEFAULT_HEALTH_LIVENESS_TTL_S,
    HealthLivenessReads,
    health_liveness_ttl_s,
)
from omnigent.stores.conversation_store import SessionConnectivity


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _row(runner_id: str) -> SessionConnectivity:
    return SessionConnectivity(
        runner_id=runner_id,
        host_id=None,
        needs_workspace=False,
        imported=False,
        runner_last_seen=None,
    )


class _Rows:
    """A batch read over fixed rows that records what it was asked for."""

    def __init__(self, rows: dict[str, SessionConnectivity]) -> None:
        self.rows = rows
        self.asked: list[list[str]] = []

    def __call__(self, ids: list[str]) -> dict[str, SessionConnectivity]:
        self.asked.append(ids)
        return {sid: self.rows[sid] for sid in ids if sid in self.rows}


def test_rows_are_kept_for_the_ttl_and_only_missing_ids_are_read() -> None:
    clock = _Clock()
    reads = HealthLivenessReads(2.0, clock=clock)
    rows = _Rows({"a": _row("r1"), "b": _row("r2")})

    assert reads.connectivity(["a", "gone"], rows) == {"a": rows.rows["a"]}
    clock.now += 1.9
    rows.rows["a"] = _row("r9")
    # "a" and the id without a row are kept; only "b" is read.
    assert reads.connectivity(["a", "b", "gone", "a"], rows) == {
        "a": _row("r1"),
        "b": _row("r2"),
    }
    assert rows.asked == [["a", "gone"], ["b"]]
    clock.now += 0.1  # "a" was read 2.0 s ago: read again
    assert reads.connectivity(["a"], rows) == {"a": _row("r9")}
    assert rows.asked[-1] == ["a"]


def test_a_zero_ttl_reads_every_time_and_a_failed_read_keeps_nothing() -> None:
    rows = _Rows({"a": _row("r1")})
    through = HealthLivenessReads(0, clock=_Clock())
    through.connectivity(["a"], rows)
    through.connectivity(["a"], rows)
    assert rows.asked == [["a"], ["a"]]

    reads = HealthLivenessReads(2.0, clock=_Clock())

    def failing(ids: list[str]) -> dict[str, SessionConnectivity]:
        raise RuntimeError("database unavailable")

    with pytest.raises(RuntimeError):
        reads.connectivity(["a"], failing)
    assert reads.connectivity(["a"], rows) == {"a": _row("r1")}
    assert rows.asked[-1] == ["a"]


def test_host_answers_are_kept_per_host() -> None:
    clock = _Clock()
    reads = HealthLivenessReads(2.0, clock=clock)
    asked: list[list[str]] = []
    online = {"h1"}

    def read(host_ids: list[str]) -> set[str]:
        asked.append(host_ids)
        return {host for host in host_ids if host in online}

    assert reads.hosts_online({"h1", "h2"}, read) == {"h1"}
    online.clear()
    assert reads.hosts_online(["h1", "h2", "h3"], read) == {"h1"}
    assert asked[-1] == ["h3"]
    clock.now += 2.0
    assert reads.hosts_online(["h1"], read) == set()


def test_rows_kept_in_one_workspace_are_not_seen_from_another() -> None:
    reads = HealthLivenessReads(2.0, clock=_Clock())
    rows = _Rows({"a": _row("r1")})
    reads.connectivity(["a"], rows)
    with workspace_scope(7):
        rows.rows["a"] = _row("r7")
        assert reads.connectivity(["a"], rows) == {"a": _row("r7")}
    assert reads.connectivity(["a"], rows) == {"a": _row("r1")}
    assert len(rows.asked) == 2


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("", DEFAULT_HEALTH_LIVENESS_TTL_S), ("0", 0.0), ("1.5", 1.5), ("x", 2.0), ("-1", 2.0)],
)
def test_the_ttl_comes_from_the_environment(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: float
) -> None:
    monkeypatch.setenv("OMNIGENT_HEALTH_LIVENESS_TTL_S", raw)
    assert health_liveness_ttl_s() == expected
