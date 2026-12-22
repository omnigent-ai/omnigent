"""OSC 9 / OSC 777 notifications: parsing, the relay's spool, and forwarding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from omnigent.terminals.program_notifications import (
    NotificationSource,
    ProgramNotificationForwarder,
    drain_notifications,
)
from omnigent.terminals.program_status import (
    _STRING_LIMIT,
    SPOOL_LIMIT_BYTES,
    ProgramNotification,
    ProgramStatusParser,
    append_notification,
    parse_notification,
)


def _parser(events: list[object], *, query: bool = False) -> ProgramStatusParser:
    return ProgramStatusParser(
        on_report=events.append,
        on_query=(lambda: events.append("query")) if query else None,
        on_reset=lambda _full: None,
        on_notification=events.append,
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"9;Build finished", ProgramNotification("Build finished")),
        (
            b"777;notify;Build;All 12 tests passed",
            ProgramNotification("All 12 tests passed", "Build"),
        ),
        (b"777;notify;Pick;a; b; c", ProgramNotification("a; b; c", "Pick")),
        (b"777;notify;Only a title", ProgramNotification("", "Only a title")),
        (b"9;line\x01one\nline two", ProgramNotification("lineone line two")),
        (b"9;4;1;50", None),
        (b"9;9;/home/user", None),
        (b"9;", None),
        (b"777;notify;;", None),
        (b"777;preexec;x", None),
        (b"99;i=1;hello", None),
    ],
    ids=[
        "osc-9",
        "osc-777",
        "osc-777-body-with-semicolons",
        "osc-777-title-only",
        "control-characters-dropped",
        "conemu-progress",
        "conemu-cwd",
        "empty-osc-9",
        "empty-osc-777",
        "other-osc-777-command",
        "osc-99-unsupported",
    ],
)
def test_parse_notification(body: bytes, expected: ProgramNotification | None) -> None:
    assert parse_notification(body) == expected


def test_notification_text_is_bounded() -> None:
    parsed = parse_notification(b"777;notify;" + b"t" * 500 + b";" + b"b" * 5000)
    assert parsed is not None
    assert (len(parsed.title or ""), len(parsed.body)) == (200, 2000)


@pytest.mark.parametrize("chunk_size", [1, 5, 65536])
def test_notifications_are_reported_and_passed_through(chunk_size: int) -> None:
    events: list[object] = []
    parser = _parser(events)
    stream = (
        b"out\x1b]9;first\x07mid\x1b]777;notify;Title;second\x1b\\"
        b"\x1b]9;4;1;50\x07"
        # tmux passthrough: the wrapped sequence's ESCs are doubled, ST included.
        b"\x1bPtmux;\x1b\x1b]9;wrapped\x07\x1b\\"
        b"\x1bPtmux;\x1b\x1b]777;notify;T;wrapped st\x1b\x1b\\\x1b\\"
        b"end"
    )
    chunks = [stream[i : i + chunk_size] for i in range(0, len(stream), chunk_size)]

    output = b"".join(parser.feed(chunk) for chunk in chunks)

    assert output == stream
    assert events == [
        ProgramNotification("first"),
        ProgramNotification("second", "Title"),
        ProgramNotification("wrapped"),
        ProgramNotification("wrapped st", "T"),
    ]


def test_wrapped_status_and_queries_stay_ignored() -> None:
    events: list[object] = []
    parser = _parser(events, query=True)
    stream = (
        b"\x1bPtmux;\x1b\x1b]7501;state=error\x07\x1b\\"
        b"\x1bPtmux;\x1b\x1b]7501;?\x07\x1b\\"
        # Only tmux's passthrough is unwrapped.
        b"\x1bPother\x1b]9;not a notification\x07\x1b\\"
    )

    assert parser.feed(stream) == stream
    assert events == []


def test_oversized_strings_are_not_reported() -> None:
    events: list[object] = []
    parser = _parser(events)
    huge = b"x" * (_STRING_LIMIT + 10)
    stream = b"\x1b]9;" + huge + b"\x07" + b"\x1bPtmux;\x1b\x1b]9;" + huge + b"\x07\x1b\\"

    assert parser.feed(stream) == stream
    assert events == []
    # Parsing resumes after an oversized string.
    assert parser.feed(b"\x1b]9;after\x07") == b"\x1b]9;after\x07"
    assert events == [ProgramNotification("after")]


def test_queries_pass_through_without_a_status_app() -> None:
    events: list[object] = []
    parser = _parser(events)

    assert parser.feed(b"\x1b]7501;?\x07") == b"\x1b]7501;?\x07"
    assert events == []


def test_spool_round_trip_and_limit(tmp_path: Path) -> None:
    spool = tmp_path / "spool.jsonl"
    assert append_notification(spool, ProgramNotification("one"))
    assert append_notification(spool, ProgramNotification("two", "T"))

    assert drain_notifications(spool) == [
        ProgramNotification("one"),
        ProgramNotification("two", "T"),
    ]
    assert not spool.exists()
    assert drain_notifications(spool) == []

    big = ProgramNotification("b" * 1900)
    while append_notification(spool, big):
        pass
    assert spool.stat().st_size <= SPOOL_LIMIT_BYTES


def test_drain_skips_malformed_lines_and_symlinks(tmp_path: Path) -> None:
    spool = tmp_path / "spool.jsonl"
    spool.write_text(
        "not json\n"
        + json.dumps([1])
        + "\n"
        + json.dumps({"body": 3})
        + "\n"
        + json.dumps({"title": "T", "body": "ok\u0007"})
        + "\n"
    )
    assert drain_notifications(spool) == [ProgramNotification("ok", "T")]

    secret = tmp_path / "secret"
    secret.write_text(json.dumps({"body": "do not read"}) + "\n")
    spool.symlink_to(secret)
    assert drain_notifications(spool) == []
    assert secret.read_text() == json.dumps({"body": "do not read"}) + "\n"
    assert list(tmp_path.iterdir()) == [secret]

    spool.symlink_to(secret)
    assert not append_notification(spool, ProgramNotification("x"))
    assert secret.read_text() == json.dumps({"body": "do not read"}) + "\n"


def test_relay_spools_notifications_without_a_status_app(tmp_path: Path) -> None:
    state_file = tmp_path / "status.json"
    spool = tmp_path / "spool.jsonl"
    master, slave = os.openpty()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                "from omnigent.terminals.program_status import main; main()",
                "--state-file",
                str(state_file),
                "--notify-file",
                str(spool),
                "--",
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('\\x1b]777;notify;Round;Pick a variant\\x07"
                "\\x1b]7501;?\\x07'); sys.stdout.flush()",
            ],
            stdin=slave,
            capture_output=True,
            timeout=10,
            check=False,
        )
    finally:
        os.close(master)
        os.close(slave)

    assert result.returncode == 0, result.stdout + result.stderr
    # Bytes pass through, and without --app the query is not answered or consumed.
    assert b"\x1b]777;notify;Round;Pick a variant\x07" in result.stdout
    assert b"\x1b]7501;?\x07" in result.stdout
    assert drain_notifications(spool) == [ProgramNotification("Pick a variant", "Round")]


def test_relay_requires_a_status_app_or_a_spool(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from omnigent.terminals.program_status import main; main()",
            "--state-file",
            str(tmp_path / "status.json"),
            "--",
            "true",
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 2
    assert b"--app or --notify-file is required" in result.stderr


def test_forwarder_publishes_newest_per_pass_and_stops_when_idle(tmp_path: Path) -> None:
    published: list[tuple[NotificationSource, ProgramNotification]] = []
    done = threading.Event()

    def publish(source: NotificationSource, notification: ProgramNotification) -> None:
        published.append((source, notification))
        done.set()

    forwarder = ProgramNotificationForwarder(publish, interval_s=0.01)
    source = NotificationSource("conv", "bash", "s1")
    spool = tmp_path / "spool.jsonl"
    append_notification(spool, ProgramNotification("older"))
    append_notification(spool, ProgramNotification("newer"))

    forwarder.watch(source, spool)
    assert done.wait(5)
    assert published == [(source, ProgramNotification("newer"))]

    # Unwatching drains what is left, and the thread exits with nothing watched.
    append_notification(spool, ProgramNotification("last"))
    thread = forwarder._thread
    forwarder.unwatch(source)
    assert published[-1] == (source, ProgramNotification("last"))
    assert thread is not None
    thread.join(5)
    assert not thread.is_alive()
    assert forwarder._thread is None


def test_forwarder_survives_a_failing_publisher(tmp_path: Path) -> None:
    calls: list[str] = []

    def publish(_source: NotificationSource, notification: ProgramNotification) -> None:
        calls.append(notification.body)
        raise RuntimeError("server down")

    forwarder = ProgramNotificationForwarder(publish, interval_s=60)
    spool = tmp_path / "spool.jsonl"
    forwarder._watched[NotificationSource("conv", "bash", "s1")] = spool
    append_notification(spool, ProgramNotification("one"))
    forwarder.drain_once()
    append_notification(spool, ProgramNotification("two"))
    forwarder.drain_once()

    assert calls == ["one", "two"]
