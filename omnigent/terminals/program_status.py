"""Bounded OSC 7501 and notification parsing, and a browser-independent PTY relay."""

from __future__ import annotations

import base64
import binascii
import contextlib
import errno
import json
import os
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_STATES = {"idle", "working", "done", "blocked", "error", "clear"}
_KINDS = {"permission", "question", "auth"}
_VALUE = re.compile(r"[A-Za-z0-9_.,+/=-]*")
_SEGMENT = re.compile(r"[A-Za-z0-9_.+-]{1,32}")
_REPLY = b"\x1b]7501;?:states=idle,working,done,blocked,error:kinds=permission,question,auth\x1b\\"
# A child that stops reading its input cannot queue query replies without bound.
_UNSENT_INPUT_LIMIT = 1 << 20
# Longest control string the parser holds, and the prefix of tmux's passthrough DCS.
_STRING_LIMIT = 4096
_TMUX_PASSTHROUGH = b"tmux;"

# Notifications (OSC 9 and OSC 777) the relay appends to a runner-drained spool.
SPOOL_FILE_NAME = "program-notifications.jsonl"
# Longest title and body kept from one notification, in characters.
MAX_TITLE_CHARS = 200
MAX_BODY_CHARS = 2000
# A spool that grows past this is not being drained; later notifications are dropped.
SPOOL_LIMIT_BYTES = 64 * 1024
# ConEmu reuses OSC 9 for numbered commands, such as ``9;4;1;50`` for progress.
_CONEMU_COMMAND = re.compile(rb"^9;\d+(;|$)")


@dataclass(frozen=True)
class ProgramNotification:
    """One notification a program raised; ``title`` is ``None`` for OSC 9."""

    body: str
    title: str | None = None


def clean_notification_text(raw: bytes | str, limit: int) -> str:
    """Decode *raw*, drop control and format characters, and cut it to *limit* characters."""
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
    kept = "".join(
        " " if ch in "\t\n\r" else ch
        for ch in text
        if ch in "\t\n\r" or unicodedata.category(ch) not in {"Cc", "Cf"}
    )
    return kept.strip()[:limit]


def parse_notification(body: bytes) -> ProgramNotification | None:
    """Parse an OSC body into a notification, or ``None`` if it is not one.

    :param body: The bytes between ``ESC ]`` and the terminator, e.g.
        ``b"9;Build finished"`` or ``b"777;notify;Build;All tests passed"``.
    """
    if body.startswith(b"9;"):
        if _CONEMU_COMMAND.match(body):
            return None
        text = clean_notification_text(body[2:], MAX_BODY_CHARS)
        return ProgramNotification(body=text) if text else None
    if body.startswith(b"777;notify;"):
        title, _, text = body[len(b"777;notify;") :].partition(b";")
        clean_title = clean_notification_text(title, MAX_TITLE_CHARS) or None
        clean_body = clean_notification_text(text, MAX_BODY_CHARS)
        if not clean_body and clean_title is None:
            return None
        return ProgramNotification(body=clean_body, title=clean_title)
    return None


def append_notification(path: Path, notification: ProgramNotification) -> bool:
    """Append *notification* to the spool at *path*; never raises.

    :returns: Whether it was written. A full or unwritable spool drops it.
    """
    line = (
        json.dumps(
            {"title": notification.title, "body": notification.body, "ts": int(time.time())},
            ensure_ascii=False,
        )
        + "\n"
    ).encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError:
        return False
    try:
        if os.fstat(fd).st_size + len(line) > SPOOL_LIMIT_BYTES:
            return False
        os.write(fd, line)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


@dataclass(frozen=True)
class ProgramStatus:
    """One validated record; ids are local to a single terminal."""

    state: str
    app: str | None = None
    id: str | None = None
    kind: str | None = None
    message: str | None = None


def parse_report(body: bytes) -> ProgramStatus | None:
    """Parse an OSC body, validating all fields before applying any of it."""
    text = body.decode("ascii", errors="replace")
    pairs: dict[str, str] = {}
    decoded: dict[str, str] = {}
    for pair in text.split(":"):
        key, sep, value = pair.partition("=")
        key, value = key.strip(), value.strip()
        if len(key) > 16:
            return None
        if (
            sep
            and key == "id"
            and (
                len(value) > 128
                or len(value.split("/")) > 8
                or any(not _SEGMENT.fullmatch(part) for part in value.split("/"))
            )
        ):
            return None
        if sep and key == "app" and len(value) > 32:
            return None
        if not (sep and re.fullmatch("[a-z]+", key) and _VALUE.fullmatch(value)):
            continue
        if key in {"msg", "title"}:
            encoded_limit, decoded_limit = (2732, 2048) if key == "msg" else (256, 192)
            if len(value) > encoded_limit:
                return None
            try:
                raw = base64.b64decode(value + "=" * (-len(value) % 4), validate=True)
                decoded[key] = raw.decode("utf-8")
            except (ValueError, binascii.Error):
                return None
            if len(raw) > decoded_limit or any(
                ord(c) < 32 or 127 <= ord(c) <= 159 for c in decoded[key]
            ):
                return None
        pairs[key] = value
    state = pairs.get("state")
    if state is None or state not in _STATES:
        return None
    record_id = pairs.get("id")
    app = pairs.get("app")
    if app is not None and not _SEGMENT.fullmatch(app):
        app = None
    kind = pairs.get("kind") if state == "blocked" else None
    return ProgramStatus(
        state=state,
        app=app,
        id=record_id,
        kind=kind if kind in _KINDS else None,
        message=decoded.get("msg"),
    )


class ProgramStatusParser:
    """Parse bounded control strings and consume capability queries before tmux.

    Other bytes pass through unchanged. Oversized strings stop being buffered;
    parsing resumes after their terminator, without interpreting their contents.
    With *on_notification*, OSC 9 and OSC 777 notifications are reported too,
    including ones a program wrapped in tmux's passthrough DCS; they still pass
    through. Without *on_query*, capability queries pass through unanswered.
    """

    def __init__(
        self,
        *,
        on_report: Callable[[ProgramStatus], None],
        on_query: Callable[[], None] | None,
        on_reset: Callable[[bool], None],
        on_notification: Callable[[ProgramNotification], None] | None = None,
        notifications_only: bool = False,
    ) -> None:
        self._report = on_report
        self._query = on_query
        self._reset = on_reset
        self._notify = on_notification
        self._notifications_only = notifications_only
        self._state = "ground"
        self._osc = False
        self._held = bytearray()
        self._overflow = False
        # A DCS body, kept only to find notifications in tmux passthrough.
        self._dcs: bytearray | None = None

    def feed(self, data: bytes) -> bytes:
        """Return pass-through output, withholding only OSC 7501 queries."""
        output = bytearray()
        for byte in data:
            if self._state == "ground":
                if byte == 27:
                    self._state = "escape"
                    self._held.append(byte)
                else:
                    output.append(byte)
            elif self._state == "escape":
                self._state = "ground"
                if byte in (ord("]"), ord("P"), ord("_"), ord("^"), ord("X")):
                    self._osc = byte == ord("]")
                    self._overflow = False
                    self._dcs = bytearray() if byte == ord("P") and self._notify else None
                    self._state = "string"
                    self._held.append(byte)
                    if not self._osc:
                        output.extend(self._held)
                        self._held.clear()
                else:
                    if byte == ord("c"):
                        self._reset(True)
                    output.extend(self._held)
                    self._held.clear()
                    if byte == 27:
                        self._state = "escape"
                        self._held.append(byte)
                    else:
                        output.append(byte)
            else:
                if self._osc and not self._overflow:
                    self._held.append(byte)
                    if len(self._held) > _STRING_LIMIT:
                        output.extend(self._held)
                        self._held.clear()
                        self._overflow = True
                else:
                    output.append(byte)
                    if self._dcs is not None:
                        self._dcs.append(byte)
                        if len(self._dcs) > _STRING_LIMIT:
                            self._dcs = None
                cancelled = byte in (24, 26)
                terminated = (self._state == "string_escape" and byte == 92) or (
                    self._osc and byte == 7
                )
                if terminated or cancelled:
                    consumed = False
                    if terminated and self._osc and not self._overflow:
                        end = -1 if byte == 7 else -2
                        consumed = self._finish(bytes(self._held[2:end]))
                    if terminated and self._dcs is not None:
                        self._finish_passthrough(bytes(self._dcs[:-2]))
                    if not consumed:
                        output.extend(self._held)
                    self._held.clear()
                    self._dcs = None
                    self._state = "ground"
                elif self._state == "string_escape" and byte == 27 and self._in_passthrough():
                    # tmux passthrough doubles each ESC of the wrapped sequence.
                    self._state = "string"
                else:
                    self._state = "string_escape" if byte == 27 else "string"
        return bytes(output)

    def _in_passthrough(self) -> bool:
        return self._dcs is not None and self._dcs.startswith(_TMUX_PASSTHROUGH)

    def _finish_passthrough(self, body: bytes) -> None:
        """Report notifications from the sequence a tmux passthrough DCS wraps."""
        if self._notify is None or not body.startswith(_TMUX_PASSTHROUGH):
            return
        inner = ProgramStatusParser(
            on_report=lambda _report: None,
            on_query=None,
            on_reset=lambda _full: None,
            on_notification=self._notify,
            # A wrapped status report or query is ignored; only notifications count.
            notifications_only=True,
        )
        inner.feed(body[len(_TMUX_PASSTHROUGH) :].replace(b"\x1b\x1b", b"\x1b"))

    def finish(self) -> bytes:
        """Flush an incomplete escape sequence on process exit."""
        pending = bytes(self._held)
        self._held.clear()
        self._state = "ground"
        return pending

    def _finish(self, body: bytes) -> bool:
        if self._notify is not None and (notification := parse_notification(body)):
            self._notify(notification)
            return False
        if self._notifications_only:
            return False
        if body == b"7501;?":
            if self._query is None:
                return False
            self._query()
            return True
        if body.startswith(b"7501;"):
            report = parse_report(body[5:])
            if report is not None:
                self._report(report)
        elif body == b"133;A" or body.startswith(b"133;A;"):
            self._reset(False)
        return False


class ProgramStatusReader:
    """Read the runner-owned root snapshot written by a terminal's PTY relay."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, Any]:
        try:
            record = json.loads(self.path.read_text())
            if not isinstance(record, dict) or not isinstance(record.get("relay_pid"), int):
                return {}
            os.kill(record["relay_pid"], 0)
            return record
        except (OSError, ValueError):
            return {}

    @property
    def child_pid(self) -> int | None:
        """The inner pane process, used to resolve legacy Claude status files."""
        pid = self._read().get("pid")
        return pid if isinstance(pid, int) else None

    @property
    def status(self) -> ProgramStatus | None:
        """Current root state, or None before discovery / after relay exit."""
        report = self._read().get("status")
        if not isinstance(report, dict):
            return None
        try:
            return ProgramStatus(**report)
        except TypeError:
            return None


def blocked_reason(report: ProgramStatus) -> str | None:
    """Map a blocked report to safe single-line display text."""
    if report.state != "blocked":
        return None
    text = report.message or {
        "permission": "permission prompt",
        "question": "input needed",
        "auth": "authentication",
    }.get(report.kind or "", "input needed")
    return "".join(c for c in text if unicodedata.category(c) != "Cf") or "input needed"


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


def relay(
    path: Path, app: str | None, command: list[str], *, notify_path: Path | None = None
) -> int:
    """Run a command in an inner PTY, answering queries before tmux can answer DA.

    The relay stays outside the command's existing sandbox wrapper. It owns no
    credentials or policy decisions; it preserves input, output and window size.
    Without *app* it records no status and answers no query. With *notify_path*
    it appends the command's OSC 9 and OSC 777 notifications to that spool.
    """
    import fcntl
    import pty
    import select
    import signal
    import termios
    import tty

    original = termios.tcgetattr(0)
    size = fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8)
    pid, master = pty.fork()
    if pid == 0:
        exit_code = 126
        try:
            fcntl.ioctl(0, termios.TIOCSWINSZ, size)
            os.execvp(command[0], command)
        except OSError as exc:
            exit_code = 127 if exc.errno == errno.ENOENT else 126
            with contextlib.suppress(OSError):
                _write_all(2, f"relay: cannot exec {command[0]}: {exc}\n".encode())
        finally:
            os._exit(exit_code)
    status: ProgramStatus | None = None
    stopping_at: float | None = None
    exit_status: int | None = None
    stdin_open = True
    unsent_input = bytearray()

    def save() -> None:
        temporary = path.with_suffix(".tmp")
        try:
            temporary.write_text(
                json.dumps(
                    {
                        "pid": pid,
                        "relay_pid": os.getpid(),
                        "status": asdict(status) if status else None,
                    }
                )
            )
            temporary.replace(path)
        except OSError:
            # Observation failure must not terminate the interactive command.
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

    def record(report: ProgramStatus) -> None:
        nonlocal status
        if app is None or report.id is not None:
            return
        if report.state == "clear":
            if report.app is not None and report.app != app:
                return
            status = None
        elif report.app == app:
            if status == report:
                return
            status = report
        else:
            return
        save()

    def reset(full: bool) -> None:
        nonlocal status
        if full or (status and status.state in {"working", "blocked", "idle"}):
            status = None
            save()

    def reply() -> None:
        if len(unsent_input) < _UNSENT_INPUT_LIMIT:
            unsent_input.extend(_REPLY)

    def resize(_signum: int, _frame: object) -> None:
        with contextlib.suppress(OSError):
            fcntl.ioctl(master, termios.TIOCSWINSZ, fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))

    def stop(signum: int, _frame: object) -> None:
        nonlocal stopping_at
        if stopping_at is None:
            stopping_at = time.monotonic()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signum)

    def notify(notification: ProgramNotification) -> None:
        if notify_path is not None:
            append_notification(notify_path, notification)

    parser = ProgramStatusParser(
        on_report=record,
        on_query=reply if app is not None else None,
        on_reset=reset,
        on_notification=notify if notify_path is not None else None,
    )
    try:
        os.set_blocking(master, False)
        tty.setraw(0)
        signal.signal(signal.SIGWINCH, resize)
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(sig, stop)
        save()
        while True:
            if stopping_at is not None and time.monotonic() - stopping_at > 2:
                break
            # Queue input the child has not read instead of blocking on it.
            readers = [0, master] if stdin_open and not unsent_input else [master]
            readable, _, _ = select.select(readers, [master] if unsent_input else [], [], 0.2)
            if master in readable:
                try:
                    data = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not data:
                    break
                _write_all(1, parser.feed(data))
            if 0 in readable:
                try:
                    data = os.read(0, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    stdin_open = False
                    stop(signal.SIGHUP, None)
                else:
                    unsent_input.extend(data)
            if unsent_input:
                with contextlib.suppress(BlockingIOError):
                    del unsent_input[: os.write(master, unsent_input)]
            if exit_status is None:
                child, result = os.waitpid(pid, os.WNOHANG)
                if child:
                    exit_status = result
                    # Drain buffered output, bounding descendants holding the slave open.
                    stopping_at = time.monotonic()
        _write_all(1, parser.finish())
    finally:
        # PTY EOF can precede waitpid readiness; allow the child's real exit to arrive.
        deadline = (stopping_at if stopping_at is not None else time.monotonic()) + 2
        while exit_status is None and time.monotonic() < deadline:
            child, result = os.waitpid(pid, os.WNOHANG)
            if child:
                exit_status = result
            else:
                time.sleep(0.01)
        if exit_status is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(pid, signal.SIGKILL)
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
            _, exit_status = os.waitpid(pid, 0)
        os.close(master)
        with contextlib.suppress(OSError, termios.error):
            termios.tcsetattr(0, termios.TCSANOW, original)
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
    return os.waitstatus_to_exitcode(exit_status)


def main() -> None:
    """Private terminal relay entry point."""
    import argparse
    import signal

    parser = argparse.ArgumentParser()
    parser.add_argument("--state-file", type=Path, required=True)
    parser.add_argument("--app")
    parser.add_argument("--notify-file", type=Path)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("a command is required")
    if args.app is None and args.notify_file is None:
        parser.error("--app or --notify-file is required")
    code = relay(args.state_file, args.app, command, notify_path=args.notify_file)
    if code < 0:
        if -code != signal.SIGKILL:
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    raise SystemExit(code)


if __name__ == "__main__":
    main()
