"""Shared process logging setup for Omnigent entrypoints."""

from __future__ import annotations

import atexit
import contextlib
import io
import logging
import logging.handlers
import os
import queue
import re
import sys
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO, TextIO, TypedDict, cast

from omnigent._platform import IS_POSIX

DATA_DIR_ENV_VAR = "OMNIGENT_DATA_DIR"
LOG_LEVEL_ENV_VAR = "OMNIGENT_LOG_LEVEL"
LOG_TO_STDERR_ENV_VAR = "OMNIGENT_LOG_TO_STDERR"
LOG_FORCE_COLOR_ENV_VAR = "OMNIGENT_LOG_FORCE_COLOR"
PROCESS_LOG_FILE_ENV_VAR = "OMNIGENT_PROCESS_LOG_FILE"
LOG_TTY_FD_ENV_VAR = "OMNIGENT_LOG_TTY_FD"
HARNESS_STDERR_ENABLED_ENV_VAR = "OMNIGENT_HARNESS_STDERR_ENABLED"


class ChildLoggingPopenKwargs(TypedDict, total=False):
    """Keyword arguments forwarded to :class:`subprocess.Popen`."""

    pass_fds: tuple[int, ...]


_log_once_seen: set[str] = set()
_log_once_lock = threading.Lock()


def _mark_once(formatted: str) -> bool:
    """Return ``True`` the first time *formatted* is seen this process, then remember it."""
    with _log_once_lock:
        if formatted in _log_once_seen:
            return False
        _log_once_seen.add(formatted)
        return True


def log_once(
    logger: logging.Logger,
    level: int,
    msg: str,
    *args: object,
    exc_info: bool = False,
) -> None:
    """Log *msg* at *level* the first time this exact line is seen in the process.

    For near-static diagnostics a hot path recomputes and would otherwise re-log
    on every call -- a harness routing decision resolved on every turn, or a
    best-effort probe that fails identically on every catalog fetch. The
    formatted message is the dedup key, so a *changed* line logs again while
    identical repeats are dropped. Per-process and thread-safe (these callers run
    under ``asyncio.to_thread``). ``stacklevel=2`` attributes the record to the
    caller (correct ``func_name`` in the debug-logs table); ``exc_info`` is
    forwarded so the first occurrence of a failure keeps its traceback.
    """
    formatted = msg % args if args else msg
    if _mark_once(formatted):
        logger.log(level, formatted, exc_info=exc_info, stacklevel=2)


def log_info_once(logger: logging.Logger, msg: str, *args: object) -> None:
    """INFO convenience wrapper around :func:`log_once`; see it for semantics."""
    formatted = msg % args if args else msg
    if _mark_once(formatted):
        logger.info(formatted, stacklevel=2)


class _ProcessLogStreamHandler(logging.StreamHandler[TextIO]):
    _omnigent_process_log_stderr: bool


class _ProcessLogFileHandler(logging.FileHandler):
    _omnigent_process_log_path: str


DEFAULT_LOG_SOURCE_WIDTH = 32
DEFAULT_LOG_FUNC_WIDTH = 18
DEFAULT_LOG_PREFIX_FORMAT = (
    "%(levelname)s %(asctime)s.%(msecs)03d %(source_name)s %(func_name)s | "
)
DEFAULT_LOG_FORMAT = f"{DEFAULT_LOG_PREFIX_FORMAT}%(message)s"
DEFAULT_LOG_DATEFMT = "%m-%d %H:%M:%S"
_LEVEL_WIDTH = 5
_ANSI_RESET = "\x1b[0m"
_SOURCE_COLOR = "\x1b[34m"
_FUNCTION_COLOR = "\x1b[35m"
_LEVEL_NAMES = {
    logging.WARNING: "WARN",
    logging.CRITICAL: "CRIT",
}
_LEVEL_COLORS = {
    logging.DEBUG: "\x1b[36m",
    logging.INFO: "\x1b[32m",
    logging.WARNING: "\x1b[33m",
    logging.ERROR: "\x1b[31m",
    logging.CRITICAL: "\x1b[91m",
}
_REDACTED = "[REDACTED]"
_QUOTED_OR_NONSPACE_VALUE = r'(?:"[^"\r\n]*"|\'[^\'\r\n]*\'|\S+)'
_AUTHORIZATION_VALUE = r'(?:(?:"[^"\r\n]*"|\'[^\'\r\n]*\')|(?:bearer\s+)?\S+)'
_AUTHORIZATION_PATTERN = re.compile(
    rf"(?i)(\bauthorization\b[\"']?\s*[:=]\s*)({_AUTHORIZATION_VALUE})"
)
_NAMED_SECRET_PATTERN = re.compile(
    # Start once per possible key, avoiding retries within long dotted/hyphenated values.
    rf"(?i)((?<![\w.-])[\w.-]*(?:token|api(?:[_-]|[ \t]+)?key|secret|password|credential)"
    rf"\b[\"']?\s*[:=]\s*)({_AUTHORIZATION_VALUE})"
)
_WHITESPACE_SECRET_PATTERN = re.compile(
    # Scan prefixes only from each key's start, as for assignment keys above.
    # Generic token/secret/credential labels require a prefix to distinguish them from prose.
    r"(?i)((?<![\w.-])(?:[\w.-]*(?:password|passwd|api(?:[_-]|[ \t]+)?key"
    r"|(?:access|refresh|auth)(?:[_-]|[ \t]+)token|client(?:[_-]|[ \t]+)secret)"
    r"|[\w.-]+(?:token|secret|credential))"
    r"\b[\"']?[ \t]+)"
    # Preserve clear diagnostic phrases, but still redact quoted or ambiguous single values.
    r"(?!(?:(?:is|was)[ \t]+(?:missing|invalid|required|expired|not[ \t]+(?:set|found|configured))"
    r"|has[ \t]+expired|(?:authentication|validation|refresh)[ \t]+failed)\b)"
    rf"(?![:=])({_AUTHORIZATION_VALUE})"
)
#: Secret shapes found without a label, each with the rule name a scan reports.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Keep the broad standalone-bearer behavior: short or punctuation-heavy
    # credentials are still secrets.
    ("bearer_token", re.compile(r"(?i)(\bbearer\s+)\S+")),
    # URL userinfo (``scheme://user:pass@host``): keep the "@" and the host.
    ("url_userinfo", re.compile(r"(://)[^\s/?#@]+(?=@)")),
    # Common provider-specific token shapes.
    ("sk_api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{10,}\b")),
    ("databricks_token", re.compile(r"\bdapi[A-Za-z0-9]{10,}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b")),
    # JWTs and long mixed-case opaque values are token-like even without a
    # nearby label. Requiring lower, upper, and numeric characters avoids
    # treating UUIDs, hashes, and normal lower-case identifiers as secrets.
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")),
    (
        "long_mixed_string",
        re.compile(
            r"(?<![A-Za-z0-9_])"
            r"(?=[A-Za-z0-9_]{32,}(?![A-Za-z0-9_]))"
            r"(?=[A-Za-z0-9_]*[a-z])"
            r"(?=[A-Za-z0-9_]*[A-Z])"
            r"(?=[A-Za-z0-9_]*[0-9])"
            r"[A-Za-z0-9_]{32,}"
            r"(?![A-Za-z0-9_])"
        ),
    ),
)


def _replace_named_secret(match: re.Match[str]) -> str:
    value = match.group(2)
    if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
        replacement = f"{value[0]}{_REDACTED}{value[0]}"
    else:
        replacement = _REDACTED
    return match.group(1) + replacement


def _replace_secret(match: re.Match[str]) -> str:
    return match.group(1) + _REDACTED if match.lastindex else _REDACTED


def redact_log_text(text: str, *, include_whitespace_credentials: bool = False) -> str:
    """Redact secrets, optionally including ambiguous whitespace labels in diagnostics."""
    return redact_log_text_with_hits(
        text, include_whitespace_credentials=include_whitespace_credentials
    )[0]


def _redact_with_provenance(
    text: str,
    provenance: list[int],
    pattern: re.Pattern[str],
    replacement: Callable[[re.Match[str]], str],
    rule_bit: int,
) -> tuple[str, list[int]]:
    """Carry rule attribution through replacements so later shifts preserve prefix hits."""
    parts: list[str] = []
    attributed: list[int] = []
    cursor = 0
    for match in pattern.finditer(text):
        parts.append(text[cursor : match.start()])
        attributed.extend(provenance[cursor : match.start()])
        original, replaced = match.group(), replacement(match)
        parts.append(replaced)
        if original == replaced:
            attributed.extend(provenance[match.start() : match.end()])
        else:
            # All replacement functions preserve group 1, when present, as a prefix.
            prefix = len(match.group(1)) if match.lastindex else 0
            suffix = 0
            if replacement is _replace_named_secret:
                value = match.group(2)
                if len(value) >= 2 and value[0] in "\"'" and value[-1] == value[0]:
                    prefix += 1
                    suffix = 1
            attributed.extend(provenance[match.start() : match.start() + prefix])
            bits = rule_bit
            for previous in provenance[match.start() + prefix : match.end() - suffix]:
                bits |= previous
            attributed.extend([bits] * (len(replaced) - prefix - suffix))
            if suffix:
                attributed.extend(provenance[match.end() - suffix : match.end()])
        cursor = match.end()
    parts.append(text[cursor:])
    attributed.extend(provenance[cursor:])
    return "".join(parts), attributed


def redact_log_text_with_hits(
    text: str, *, include_whitespace_credentials: bool = False, hit_prefix_chars: int | None = None
) -> tuple[str, tuple[str, ...]]:
    """Redact secrets as :func:`redact_log_text` does, and name the rules that did it.

    :param hit_prefix_chars: When set, name only rules contributing to this many
        characters of the final redacted output. The returned text stays complete.
    :returns: The redacted text, and the names of the rules that changed it, in the
        order they ran. A rule whose matches leave the text unchanged, such as one that
        finds only an earlier redaction, isn't named.
    """
    rules: list[tuple[str, re.Pattern[str], Callable[[re.Match[str]], str]]] = [
        ("authorization_header", _AUTHORIZATION_PATTERN, _replace_named_secret),
        ("labeled_secret", _NAMED_SECRET_PATTERN, _replace_named_secret),
    ]
    if include_whitespace_credentials:
        rules.append(("spaced_labeled_secret", _WHITESPACE_SECRET_PATTERN, _replace_named_secret))
    rules += [(name, pattern, _replace_secret) for name, pattern in _SECRET_PATTERNS]
    hits: list[str] = []
    provenance = [0] * len(text) if hit_prefix_chars is not None else None
    for index, (name, pattern, replace) in enumerate(rules):
        if provenance is None:
            redacted = pattern.sub(replace, text)
        else:
            redacted, provenance = _redact_with_provenance(
                text, provenance, pattern, replace, 1 << index
            )
        if redacted != text:
            hits.append(name)
            text = redacted
    if provenance is not None:
        retained = 0
        for bits in provenance[: max(0, hit_prefix_chars or 0)]:
            retained |= bits
        hits = [name for index, (name, _, _) in enumerate(rules) if retained & (1 << index)]
    return text, tuple(hits)


def format_log_level_name(levelno: int, levelname: str, *, use_colors: bool) -> str:
    """Return the aligned display level for one log record."""
    display = _LEVEL_NAMES.get(levelno, levelname)
    display = display[:_LEVEL_WIDTH].ljust(_LEVEL_WIDTH)
    color = _LEVEL_COLORS.get(levelno) if use_colors else None
    return f"{color}{display}{_ANSI_RESET}" if color is not None else display


def _compact_field(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 3:
        return value[-width:]
    return "..." + value[-(width - 3) :]


def _color_field(value: str, color: str, *, use_colors: bool) -> str:
    return f"{color}{value}{_ANSI_RESET}" if use_colors else value


def short_logger_name(name: str) -> str:
    """Return a compact, fixed-column logger source name."""
    for prefix in ("omnigent.harnesses.", "omnigent.", "omnigent_ui_sdk."):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return _compact_field(name, DEFAULT_LOG_SOURCE_WIDTH)


def short_function_name(name: str | None) -> str:
    """Return a compact function name for log display."""
    return _compact_field(name or "-", DEFAULT_LOG_FUNC_WIDTH)


def format_log_source_name(name: str, *, use_colors: bool) -> str:
    """Return the padded, optionally colored logger source column."""
    display = short_logger_name(name).ljust(DEFAULT_LOG_SOURCE_WIDTH)
    return _color_field(display, _SOURCE_COLOR, use_colors=use_colors)


def format_log_function_name(name: str | None, *, use_colors: bool) -> str:
    """Return the padded, optionally colored function column."""
    display = short_function_name(name).ljust(DEFAULT_LOG_FUNC_WIDTH)
    return _color_field(display, _FUNCTION_COLOR, use_colors=use_colors)


@contextmanager
def log_record_display_fields(
    record: logging.LogRecord,
    *,
    use_colors: bool,
    format_level: bool = True,
) -> Iterator[None]:
    """Temporarily add Omnigent display columns to a log record."""
    original_levelname = record.levelname
    display_fields = ("source_name", "func_name")
    originals = {
        field: (field in record.__dict__, record.__dict__.get(field)) for field in display_fields
    }
    if format_level:
        record.levelname = format_log_level_name(
            record.levelno,
            original_levelname,
            use_colors=use_colors,
        )
    record.source_name = format_log_source_name(record.name, use_colors=use_colors)
    record.func_name = format_log_function_name(record.funcName, use_colors=use_colors)
    try:
        yield
    finally:
        record.levelname = original_levelname
        for field, (had_field, value) in originals.items():
            if had_field:
                setattr(record, field, value)
            else:
                record.__dict__.pop(field, None)


class TerminalLogFormatter(logging.Formatter):
    """Formatter for mirrored terminal logs with optional colored levels."""

    def __init__(
        self,
        fmt: str = DEFAULT_LOG_FORMAT,
        datefmt: str = DEFAULT_LOG_DATEFMT,
        *,
        use_colors: bool,
    ) -> None:
        super().__init__(fmt, datefmt=datefmt)
        self._use_colors = use_colors

    def format(self, record: logging.LogRecord) -> str:
        with log_record_display_fields(record, use_colors=self._use_colors):
            return super().format(record)


class RedactingLogFormatter(TerminalLogFormatter):
    """Format a complete record, then remove token-like strings from it."""

    def format(self, record: logging.LogRecord) -> str:
        return redact_log_text(super().format(record))


def data_dir() -> Path:
    """Return the runtime data directory used for DBs, artifacts, and logs."""
    value = os.environ.get(DATA_DIR_ENV_VAR)
    return Path(value).expanduser() if value else Path.home() / ".omnigent"


def logs_root() -> Path:
    """Return ``<data-dir>/logs``."""
    return data_dir() / "logs"


def process_log_dir(destination: str, *, root: str | Path | None = None) -> Path:
    """Return the directory for one process-log destination."""
    base = Path(root).expanduser() if root is not None else logs_root()
    return base / destination


def display_log_path(path: Path) -> str:
    """Format a log path for display, collapsing the home prefix to ``~``.

    :param path: Absolute path, typically under the runtime data dir, e.g.
        ``Path("/Users/alice/.omnigent/logs/runner/runner-ab12.log")``.
    :returns: ``"~/.omnigent/..."`` when *path* is under ``$HOME``,
        otherwise ``str(path)``.
    """
    try:
        return f"~/{path.relative_to(Path.home())}"
    except (ValueError, RuntimeError):
        # Not under $HOME (e.g. an OMNIGENT_DATA_DIR outside home), or no
        # resolvable home directory (container with no HOME/passwd entry).
        return str(path)


def _timestamp() -> str:
    return datetime.now(UTC).astimezone().strftime("%Y%m%d-%H%M%S-%f")


def create_process_log_path(
    destination: str,
    *,
    root: str | Path | None = None,
    prefix: str | None = None,
) -> Path:
    """Create and return a unique timestamped log path."""
    log_dir = process_log_dir(destination, root=root)
    log_dir.mkdir(parents=True, exist_ok=True)
    base = prefix or f"{destination}-"
    for counter in range(100):
        suffix = "" if counter == 0 else f"-{counter}"
        candidate = log_dir / f"{base}{_timestamp()}{suffix}.log"
        try:
            fd = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            continue
        os.close(fd)
        return candidate
    raise FileExistsError(f"could not allocate a {destination!r} log file in {log_dir}")


def open_process_log_file(
    destination: str,
    *,
    root: str | Path | None = None,
    prefix: str | None = None,
) -> tuple[Path, BinaryIO]:
    """Create and open a process log file for binary stdout/stderr capture."""
    path = create_process_log_path(destination, root=root, prefix=prefix)
    return path, open(path, "ab", buffering=0)


def env_truthy(value: str | None) -> bool:
    """Return whether an environment-style boolean value is truthy."""
    return value is not None and value.strip().lower() not in {"", "0", "false", "no", "off"}


def effective_log_level(default: str = "INFO") -> int:
    """Resolve the effective numeric logging level from ``OMNIGENT_LOG_LEVEL``."""
    name = os.environ.get(LOG_LEVEL_ENV_VAR, default).upper()
    value = getattr(logging, name, None)
    return value if isinstance(value, int) else logging.INFO


def should_log_to_stderr() -> bool:
    """Return whether process logs should also mirror to an interactive stderr."""
    return env_truthy(os.environ.get(LOG_TO_STDERR_ENV_VAR))


def harness_stderr_capture_enabled() -> bool:
    """Return whether harness diagnostics may include captured stderr text."""
    return os.environ.get(HARNESS_STDERR_ENABLED_ENV_VAR, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _process_log_file_from_env() -> Path | None:
    value = os.environ.get(PROCESS_LOG_FILE_ENV_VAR)
    return Path(value).expanduser() if value else None


# Log file this process writes to, published by configure_process_logging so
# error paths can point the user at it.
_current_process_log_path: Path | None = None


def current_process_log_path() -> Path | None:
    """Return the log file this process writes to, or ``None`` if unset.

    Set by :func:`configure_process_logging`; falls back to the path the
    spawning parent published in ``OMNIGENT_PROCESS_LOG_FILE`` so callers
    work before logging is configured.

    :returns: Absolute log path, e.g.
        ``Path("/Users/alice/.omnigent/logs/runner/runner-conv_ab12.log")``,
        or ``None`` when this process's output is not captured to a file.
    """
    return _current_process_log_path or _process_log_file_from_env()


def process_log_dir_reference(destination: str) -> str:
    """Return a user-facing pointer to a process-log *directory*.

    Resolved through :func:`process_log_dir`, so the path tracks
    ``OMNIGENT_DATA_DIR`` instead of assuming the default tree. Use this
    rather than :func:`process_log_reference` when the message is about a
    different process than the caller. The CLI naming where the host daemon
    logs must point at the host directory, not the CLI's own log file.

    :param destination: Process-log destination, e.g. ``"host"``.
    :returns: A display path with a trailing separator, e.g.
        ``"~/.omnigent/logs/host/"``.
    """
    return f"{display_log_path(process_log_dir(destination))}/"


def process_log_reference(destination: str) -> str:
    """Return a user-facing pointer to this process's log for error messages.

    Falls back to the destination's log directory when the process has no
    captured log file (stdio inherited), so an error can always tell the
    reader where to look.

    :param destination: Process-log destination used for the directory
        fallback, e.g. ``"runner"``.
    :returns: A display path, e.g.
        ``"~/.omnigent/logs/runner/runner-conv_ab12-20260806-101500.log"``,
        or ``"~/.omnigent/logs/runner/"`` when no log file is configured.
    """
    path = current_process_log_path()
    if path is not None:
        return display_log_path(path)
    return process_log_dir_reference(destination)


#: Soft limit on characters a stalled terminal may fall behind before new lines are
#: dropped; one larger write into an empty queue is still kept.
_TERMINAL_BACKLOG_CHARS = 1 << 20
#: Text without a newline is queued once it reaches this many characters.
_TERMINAL_PARTIAL_LINE_CHARS = 8192
#: Total timeout for a restore, and again for the exit-time drain.
_TERMINAL_EXIT_DRAIN_S = 1.0


class TerminalWriter:
    """Text stream that writes queued lines from a daemon thread.

    Callers never wait on a terminal that stopped reading. Past
    :data:`_TERMINAL_BACKLOG_CHARS` queued characters, new lines are dropped and
    counted. Other attributes, such as ``buffer`` and ``close``, go to the wrapped
    stream unqueued, so they stay synchronous. ``flush()`` only queues, so text
    written to the terminal by other means, or through another writer, can
    appear before queued text.
    """

    def __init__(self, stream: TextIO) -> None:
        """:param stream: Terminal stream to write to, e.g. ``sys.stderr``."""
        self._stream = stream
        self._reset()
        with _live_terminal_writers_lock:
            _live_terminal_writers.add(self)

    def _reset(self) -> None:
        self._condition = threading.Condition()
        self._chunks: deque[str] = deque()
        self._partial_line = ""
        self._queued_chars = 0
        self._writing = False
        self._dropped_lines = 0
        self._stream_failed = False
        self._gave_up = False
        self._thread: threading.Thread | None = None

    def _reopen_after_fork(self) -> None:
        """In a forked child, write to a dup of the fd; a parent writer may hold the old lock."""
        self._reset()
        try:
            reopened = os.fdopen(
                os.dup(self._stream.fileno()),
                "w",
                buffering=1,
                encoding=self._stream.encoding,
                errors=self._stream.errors,
            )
        except (AttributeError, OSError, ValueError):
            # Writing to the inherited stream could wait on that lock forever.
            self._stream_failed = True
            return
        # Freeing the old stream would flush it, which waits on that lock.
        _streams_replaced_at_fork.append(self._stream)
        self._stream = reopened

    def write(self, text: str) -> int:
        """Queue *text* for the terminal and return at once."""
        with self._condition:
            complete, newline, self._partial_line = (self._partial_line + text).rpartition("\n")
            if newline:
                self._enqueue_locked(complete + newline)
            if len(self._partial_line) >= _TERMINAL_PARTIAL_LINE_CHARS:
                self._enqueue_locked(self._partial_line)
                self._partial_line = ""
        return len(text)

    def writelines(self, lines: Iterable[str]) -> None:
        """Queue each of *lines*; see :meth:`write`."""
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        """Queue any partial line; never wait for the terminal."""
        with self._condition:
            if self._partial_line:
                self._enqueue_locked(self._partial_line)
                self._partial_line = ""

    def drain(self, timeout: float) -> bool:
        """Wait up to *timeout* seconds for queued output to be written.

        :returns: ``True`` when nothing is left to write, including the notice
            for dropped lines.
        """
        self.flush()
        with self._condition:
            # Wake the writer in case an interrupted queue skipped its notify.
            self._condition.notify_all()
            # Ignore _queued_chars, which an interrupted update can leave off.
            drained = self._condition.wait_for(
                lambda: not self._chunks and not self._writing and not self._dropped_lines,
                timeout,
            )
            # Only an actual wait shows the terminal is not reading.
            if drained or timeout > 0:
                self._gave_up = not drained
            return drained

    def _enqueue_locked(self, chunk: str) -> None:
        if self._stream_failed:
            return
        if self._queued_chars and self._queued_chars + len(chunk) > _TERMINAL_BACKLOG_CHARS:
            self._dropped_lines += max(1, chunk.count("\n"))
            return
        self._queue_dropped_notice_locked()
        self._queue_locked(chunk)
        if self._thread is None:
            thread = threading.Thread(
                target=self._write_chunks, name="omnigent-terminal-writer", daemon=True
            )
            try:
                thread.start()
            except RuntimeError:
                # E.g. interpreter shutdown refuses new threads: drop this output, not later.
                self._chunks.clear()
                self._queued_chars = 0
                self._condition.notify_all()
                return
            self._thread = thread

    def _queue_dropped_notice_locked(self) -> None:
        if self._dropped_lines:
            count = self._dropped_lines
            lines = "1 line was" if count == 1 else f"{count} lines were"
            self._queue_locked(
                f"[omnigent] {lines} not shown because this terminal stopped reading "
                "output; any log lines among them are in the log file.\n"
            )
            self._dropped_lines = 0

    def _queue_locked(self, chunk: str) -> None:
        self._chunks.append(chunk)
        self._queued_chars += len(chunk)
        self._condition.notify_all()

    def _fail_locked(self) -> None:
        self._stream_failed = True
        self._writing = False
        self._chunks.clear()
        self._queued_chars = 0
        self._dropped_lines = 0
        self._condition.notify_all()

    def _write_chunks(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: bool(self._chunks))
                chunk = self._chunks.popleft()
                self._writing = True
            try:
                self._stream.write(chunk)
                self._stream.flush()
            except Exception as exc:  # noqa: BLE001 — any write error ends the mirror, never the caller
                # The terminal hung up, the stream closed, or it can't encode the text.
                with self._condition:
                    self._fail_locked()
                # Not the repr: an encode error's repr holds the whole rejected chunk.
                detail = getattr(exc, "reason", None) or getattr(exc, "strerror", None)
                _logger.warning(
                    "terminal output stopped after a write error: %s%s",
                    type(exc).__name__,
                    f": {detail}" if detail else "",
                )
                return
            with self._condition:
                self._writing = False
                self._queued_chars = max(0, self._queued_chars - len(chunk))
                if not self._chunks:
                    # Caught up: report lines dropped since the last accepted one.
                    self._queue_dropped_notice_locked()
                    self._gave_up = False
                self._condition.notify_all()

    def writable(self) -> bool:
        """Report whether output can still reach the terminal."""
        return not self._stream_failed

    def isatty(self) -> bool:
        """Return whether the wrapped stream is a terminal."""
        return self._stream.isatty()

    def fileno(self) -> int:
        """Return the wrapped stream's file descriptor."""
        return self._stream.fileno()

    @property
    def encoding(self) -> str | None:
        """Return the wrapped stream's encoding, if it has one."""
        return self._stream.encoding

    @property
    def errors(self) -> str | None:
        """Return the wrapped stream's encoding error handler."""
        return self._stream.errors

    def __getattr__(self, name: str) -> object:
        if name == "_stream":
            raise AttributeError(name)
        return getattr(self._stream, name)


_logger = logging.getLogger(__name__)
_live_terminal_writers: weakref.WeakSet[TerminalWriter] = weakref.WeakSet()
_live_terminal_writers_lock = threading.Lock()
# One writer per stream object or mirror-fd file, so its callers share a thread and line order.
_shared_terminal_writers: dict[tuple[object, ...], TerminalWriter] = {}
_shared_terminal_writers_lock = threading.Lock()
# Kept open in a forked child, so a reader of the old fd sees EOF only when the child exits.
_streams_replaced_at_fork: list[TextIO] = []


# Active nonblocking_terminal_stdio() installs; nonzero routes mirrors through writers.
_threaded_terminal_mirrors = 0


def _terminal_stream() -> TextIO | None:
    fd_value = os.environ.get(LOG_TTY_FD_ENV_VAR)
    if fd_value and IS_POSIX:
        try:
            fd = int(fd_value)
            dup = os.dup(fd)
            return os.fdopen(dup, "w", buffering=1, encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            return None
    if sys.stderr.isatty():
        return sys.stderr
    return None


def _terminal_writer(stream: TextIO) -> TerminalWriter:
    if isinstance(stream, TerminalWriter):
        return stream
    # The cached writer keeps *stream* alive, so its id is not reused meanwhile.
    key = ("stream", id(stream))
    with _shared_terminal_writers_lock:
        writer = _shared_terminal_writers.get(key)
        if writer is None:
            writer = _shared_terminal_writers[key] = TerminalWriter(stream)
        return writer


def _mirror_fd_key(fd: int) -> tuple[object, ...]:
    status = os.fstat(fd)
    return ("fd", status.st_dev, status.st_ino)


def _terminal_mirror_writer() -> TerminalWriter | None:
    fd_value = os.environ.get(LOG_TTY_FD_ENV_VAR)
    if fd_value and IS_POSIX:
        try:
            fd = int(fd_value)
            with _shared_terminal_writers_lock:
                writer = _shared_terminal_writers.get(_mirror_fd_key(fd))
                if writer is not None:
                    return writer
                # Key by the dup, in case fd is closed and reused meanwhile.
                duplicate = os.dup(fd)
                try:
                    key = _mirror_fd_key(duplicate)
                    writer = _shared_terminal_writers.get(key)
                    stream = None
                    if writer is None:
                        stream = os.fdopen(
                            duplicate, "w", buffering=1, encoding="utf-8", errors="replace"
                        )
                except BaseException:
                    os.close(duplicate)
                    raise
                if stream is None:
                    os.close(duplicate)
                    return writer
                writer = _shared_terminal_writers[key] = TerminalWriter(stream)
                return writer
        except (OSError, ValueError):
            return None
    if sys.stderr.isatty():
        return _terminal_writer(sys.stderr)
    return None


def _existing_mirror_writer(stream: TextIO) -> TerminalWriter:
    """Return the writer for a mirror stream opened earlier, shared by its file's later mirrors."""
    try:
        key = _mirror_fd_key(stream.fileno())
    except (AttributeError, OSError, ValueError):
        return _terminal_writer(stream)
    with _shared_terminal_writers_lock:
        writer = _shared_terminal_writers.get(key)
        if writer is None:
            writer = _shared_terminal_writers[key] = TerminalWriter(stream)
        return writer


def _reset_terminal_writers_after_fork() -> None:
    global _shared_terminal_writers_lock, _live_terminal_writers_lock
    _shared_terminal_writers_lock = threading.Lock()
    _live_terminal_writers_lock = threading.Lock()
    for writer in list(_live_terminal_writers):
        writer._reopen_after_fork()


# Reset inherited writers so a forked child cannot deadlock; no host path forks this way yet.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_terminal_writers_after_fork)


def _drain_terminal_writers(writers: Iterable[TerminalWriter], timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    drained = True
    for writer in list(writers):
        drained = writer.drain(max(0.0, deadline - time.monotonic())) and drained
    return drained


def drain_terminal_output(timeout: float | None = None) -> bool:
    """Wait for every :class:`TerminalWriter` to write its queued output.

    Writers whose last drain timed out are not waited for again; their
    terminal has already shown it is not reading.

    :param timeout: Total seconds to wait; defaults to :data:`_TERMINAL_EXIT_DRAIN_S`.
    :returns: ``True`` when nothing is left to write.
    """
    wait_s = _TERMINAL_EXIT_DRAIN_S if timeout is None else timeout
    with _live_terminal_writers_lock:
        writers = list(_live_terminal_writers)
    waiting = [writer for writer in writers if not writer._gave_up]
    return _drain_terminal_writers(waiting, wait_s) and len(waiting) == len(writers)


# Runs before atexit callbacks registered earlier, so output they queue is not drained.
atexit.register(drain_terminal_output)


def _is_terminal(stream: TextIO | None) -> bool:
    try:
        return stream is not None and stream.isatty()
    except (AttributeError, OSError, ValueError):
        return False


def nonblocking_terminal_stdio() -> Callable[[], None]:
    """Route terminal stdio and terminal log handlers through :class:`TerminalWriter`.

    ``sys.stdout`` and ``sys.stderr`` are wrapped only when they are terminals.
    While installed, terminal mirrors (``OMNIGENT_LOG_TTY_FD`` too) write through
    writers, including handlers that existed before the install.

    :returns: A restore callable that waits briefly for queued output, leaves
        the writers in place while a terminal is stalled, and does nothing once
        it has restored. Nested installs must be restored latest first.
    """
    global _threaded_terminal_mirrors
    _threaded_terminal_mirrors += 1
    originals = (sys.stdout, sys.stderr)
    wrapped = tuple(
        _terminal_writer(stream) if _is_terminal(stream) else stream for stream in originals
    )
    sys.stdout, sys.stderr = cast(tuple[TextIO, TextIO], wrapped)
    writers_by_stream = {
        id(original): writer
        for original, writer in zip(originals, wrapped, strict=True)
        if isinstance(writer, TerminalWriter)
    }
    for handler in _terminal_stream_handlers():
        if isinstance(handler.stream, TerminalWriter):
            continue  # an outer install already moved it
        writer = writers_by_stream.get(id(handler.stream))
        if writer is None and getattr(handler, "_omnigent_process_log_stderr", False):
            writer = _existing_mirror_writer(handler.stream)
        if writer is not None:
            # Two mirrors of one file share a writer, so remember each one's own stream.
            handler.__dict__["_omnigent_stream_before_writer"] = handler.stream
            _swap_handler_stream(handler, cast(TextIO, writer))
    restored = False

    def restore() -> None:
        nonlocal restored
        global _threaded_terminal_mirrors
        if restored:
            return
        # Drain every writer first; one blocked mid-write holds its stream's lock.
        with _live_terminal_writers_lock:
            writers = list(_live_terminal_writers)
        if not _drain_terminal_writers(writers, _TERMINAL_EXIT_DRAIN_S):
            return
        restored = True
        _threaded_terminal_mirrors -= 1
        # A stream someone else replaced meanwhile is theirs to restore.
        if sys.stdout is wrapped[0]:
            sys.stdout = originals[0]
        if sys.stderr is wrapped[1]:
            sys.stderr = originals[1]
        if not _threaded_terminal_mirrors:
            for handler in _terminal_stream_handlers():
                if isinstance(handler.stream, TerminalWriter):
                    original = handler.__dict__.pop("_omnigent_stream_before_writer", None)
                    _swap_handler_stream(handler, original or handler.stream._stream)

    return restore


def _terminal_stream_handlers() -> list[logging.StreamHandler[TextIO]]:
    """Return every logging handler that writes to a stream other than a log file."""
    loggers = [logging.getLogger()]
    loggers += [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    return [
        handler
        for logger in loggers
        for handler in list(logger.handlers)
        if isinstance(handler, logging.StreamHandler)
        and not isinstance(handler, logging.FileHandler)
    ]


def _swap_handler_stream(handler: logging.StreamHandler[TextIO], stream: TextIO) -> None:
    # Unlike setStream(), this never flushes the old stream, which may be a stalled terminal.
    handler.acquire()
    try:
        handler.stream = stream
    finally:
        handler.release()


def terminal_supports_color() -> bool:
    """Return whether the requested terminal mirror can render ANSI colors."""
    # Omnigent-owned mirrors (omnidev panes) may force ANSI; otherwise NO_COLOR wins.
    if env_truthy(os.environ.get(LOG_FORCE_COLOR_ENV_VAR)):
        return True
    if os.environ.get("NO_COLOR") is not None:
        return False
    if env_truthy(os.environ.get("FORCE_COLOR")) or env_truthy(os.environ.get("CLICOLOR_FORCE")):
        return True
    fd_value = os.environ.get(LOG_TTY_FD_ENV_VAR)
    if fd_value and IS_POSIX:
        try:
            return os.isatty(int(fd_value))
        except (OSError, ValueError):
            return False
    return sys.stderr.isatty()


def terminal_stream_handler() -> logging.Handler:
    """Return a stream handler for the requested terminal mirror.

    While :func:`nonblocking_terminal_stdio` is installed, the handler writes
    through a :class:`TerminalWriter`, so logging never waits for a terminal
    that stopped reading. Otherwise it writes synchronously.
    """
    if _threaded_terminal_mirrors:
        stream = cast(TextIO | None, _terminal_mirror_writer())
    else:
        stream = _terminal_stream()
    if stream is None:
        return logging.NullHandler()
    handler = _ProcessLogStreamHandler(stream)
    handler._omnigent_process_log_stderr = True
    return handler


def terminal_log_formatter() -> logging.Formatter:
    """Return the formatter used by mirrored terminal process logs."""
    return RedactingLogFormatter(use_colors=terminal_supports_color())


def _unlink_if_empty(path: Path) -> None:
    """Remove *path* if it is still an empty file.

    :param path: Log file to sweep, e.g. a self-allocated host log.
    """
    # Records queued for a background writer may not have reached the file yet.
    _drain_for_exit()
    with contextlib.suppress(OSError):
        if path.stat().st_size == 0:
            path.unlink()


def ensure_stdio_survives_unencodable_output() -> None:
    """Keep stdio writes from aborting when the stream encoding is legacy.

    A non-UTF-8 stdio encoding (a Windows ANSI code page like cp1252, or a
    C/latin-1 locale) can't encode Omnigent's decorative glyphs (``✓``, ``⚠``),
    so a plain ``print`` raises ``UnicodeEncodeError`` and kills the process --
    mid-command in the CLI, or in a background daemon whose stdio is its log
    file. Relax the error handler to ``replace`` (and switch to UTF-8 on
    Windows) so the glyph degrades to a placeholder. ``PYTHONUTF8`` can't help:
    PEP 540 reads it only at interpreter startup.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("_", "-")
        if encoding in {"utf-8", "utf8"}:
            continue
        # errors="replace" is process-wide: unencodable output degrades to "?"
        # rather than raising. Detached or captured streams can't be
        # reconfigured, which is fine -- their writes keep their old behavior.
        with contextlib.suppress(ValueError, OSError):
            if sys.platform == "win32":
                reconfigure(encoding="utf-8", errors="replace")
            else:
                reconfigure(errors="replace")


#: How long closing a handler waits for its queued records to reach a stalled log disk.
_BACKGROUND_LOG_EXIT_DRAIN_S = 10.0
#: Writes an already formatted record as-is; formatting happened on the logging thread.
_PREFORMATTED = logging.Formatter("%(message)s")


class _BackgroundLogWriter:
    """One daemon thread that writes queued records to their file handlers, in order.

    Every :class:`BackgroundFileHandler` in the process shares this queue, so
    records keep the order they were logged in across handlers and files. The
    thread runs until the process exits, so a record logged at any time, such
    as from an exit callback, is written after the ones logged before it.
    """

    def __init__(self) -> None:
        self._condition = threading.Condition()
        # ``(target, record)``; a ``None`` record closes the target.
        self._items: deque[tuple[logging.Handler, logging.LogRecord | None]] = deque()
        self._writing = False
        self._gave_up = False
        self.thread = threading.Thread(target=self._run, name="omnigent-log-writer", daemon=True)
        self.thread.start()

    def put(self, target: logging.Handler, record: logging.LogRecord | None) -> None:
        with self._condition:
            self._items.append((target, record))
            self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._writing = False
                if not self._items:
                    # Caught up: the disk is taking writes again, so drains wait again.
                    self._gave_up = False
                self._condition.notify_all()
                self._condition.wait_for(lambda: bool(self._items))
                target, record = self._items.popleft()
                self._writing = True
            try:
                if record is None:
                    _close_target_stream(target)
                else:
                    target.handle(record)
            except Exception:  # noqa: BLE001 - an escape would end the writer thread
                if record is not None:
                    # Reporting can fail too, e.g. on a closed stderr.
                    with contextlib.suppress(Exception):
                        target.handleError(record)

    def drain(self, timeout_s: float) -> bool:
        """Wait up to *timeout_s* for every queued record to be written.

        After one wait times out, later calls do not wait until the writer catches
        up: the disk has shown it is stalled, and interpreter exit must not wait
        on it again per handler.

        :returns: ``True`` when nothing is left to write.
        """
        with self._condition:
            if not self._gave_up:
                self._gave_up = not self._condition.wait_for(
                    lambda: not self._items and not self._writing, timeout_s
                )
            return not self._items and not self._writing


def _close_target_stream(target: logging.Handler) -> None:
    """Flush *target* and close its file as its ``close()`` would, but without logging's lock.

    The thread closing the :class:`BackgroundFileHandler` may hold that lock
    (``logging.config.dictConfig`` does) while it waits for this.
    """
    target.acquire()
    try:
        target.flush()
        if isinstance(target, logging.FileHandler) and target.stream:
            stream, target.stream = target.stream, None  # pyrefly: ignore[bad-assignment]
            stream.close()
    finally:
        target.release()


def _forget_drain_timeout(writer: _BackgroundLogWriter) -> None:
    """Let *writer*'s drains wait again, as at exit after an earlier timeout."""
    with writer._condition:
        writer._gave_up = False


_background_writer: _BackgroundLogWriter | None = None
_background_writer_lock = threading.Lock()
# A forked child has no writer thread and may leave through ``os._exit``, so it
# writes on the logging thread, as a plain file handler would.
_write_inline = False
_live_background_handlers: weakref.WeakSet[BackgroundFileHandler] = weakref.WeakSet()


def _after_fork_in_child() -> None:
    global _background_writer, _background_writer_lock, _write_inline
    # The parent writes the records it queued; the child must not write them again.
    _background_writer = None
    _background_writer_lock = threading.Lock()
    _write_inline = True
    for handler in list(_live_background_handlers):
        _reopen_stream_after_fork(handler.target)


class _DiscardingStream(io.TextIOBase):
    """Stands in for a stream a forked child cannot reopen."""

    def write(self, text: str) -> int:
        return len(text)


def _reopen_stream_after_fork(target: logging.Handler) -> None:
    """Give *target* a dup of its fd; the parent's writer may hold the old stream's lock."""
    stream = getattr(target, "stream", None)
    if stream is None:
        return
    reopened: TextIO
    try:
        reopened = os.fdopen(
            os.dup(stream.fileno()), "w", encoding=stream.encoding, errors=stream.errors
        )
    except (AttributeError, OSError, ValueError):
        # Writing to the inherited stream could wait on that lock forever, so
        # the child's records to this target are dropped instead.
        reopened = cast(TextIO, _DiscardingStream())
    # Freeing the old stream would flush it, which waits on that lock.
    _streams_replaced_at_fork.append(stream)
    cast(logging.StreamHandler, target).stream = reopened


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)


def _running_background_writer() -> _BackgroundLogWriter:
    global _background_writer
    with _background_writer_lock:
        if _background_writer is None:
            _background_writer = _BackgroundLogWriter()
        return _background_writer


def flush_background_log_writes(timeout_s: float = _BACKGROUND_LOG_EXIT_DRAIN_S) -> bool:
    """Wait up to *timeout_s* for every queued log record to be written.

    Interpreter exit does this when :func:`logging.shutdown` closes each
    :class:`BackgroundFileHandler`; call it first on a path that leaves
    through ``os._exit``.

    :returns: ``True`` when nothing is left to write.
    """
    writer = _background_writer
    if writer is None:
        return True
    if not _exiting:
        # An explicit flush gets its own budget, even after an earlier timeout.
        _forget_drain_timeout(writer)
    return writer.drain(timeout_s)


_exiting = False
_exit_drain_deadline: float | None = None


def _note_exit_started() -> None:
    global _exiting
    _exiting = True
    # dictConfig may have dropped every wrapper from logging.shutdown's list
    # while loggers keep using them, so drain here too.
    _drain_for_exit()


# Runs before logging.shutdown, which logging registered earlier.
atexit.register(_note_exit_started)


def _drain_for_exit() -> bool:
    """Drain within :data:`_BACKGROUND_LOG_EXIT_DRAIN_S` shared by every exit-time drain."""
    global _exit_drain_deadline
    if _exit_drain_deadline is None:
        _exit_drain_deadline = time.monotonic() + _BACKGROUND_LOG_EXIT_DRAIN_S
        # A timeout before exit (e.g. dictConfig at start-up) must not skip exit's budget.
        if (writer := _background_writer) is not None:
            _forget_drain_timeout(writer)
    return flush_background_log_writes(max(0.0, _exit_drain_deadline - time.monotonic()))


def _skip_at_logging_shutdown(target: logging.Handler) -> None:
    """Leave closing *target* to its :class:`BackgroundFileHandler`.

    :func:`logging.shutdown` takes each handler's lock and flushes it with no
    timeout; a writer stuck on a stalled disk holds both for *target*.
    """
    with logging._lock:  # pyrefly: ignore[missing-attribute]
        refs = logging._handlerList  # pyrefly: ignore[missing-attribute]
        refs[:] = [ref for ref in refs if ref() is not target]


class BackgroundFileHandler(logging.handlers.QueueHandler):
    """Format a record on the logging thread; write it to *target* on a writer thread.

    A plain file handler writes and flushes on the thread that logs, which in
    ``omnigent server`` is the event loop. On a slow or saturated disk that
    write blocks the loop for the device's latency. This handler formats the
    record with the target's formatter (and applies its filters) where it was
    logged, so the bytes are the same as before, and queues the text for the
    process's one :class:`_BackgroundLogWriter`. Records wait in memory while
    the disk is stalled; none is dropped while the process runs.

    Closing this handler closes *target* once its queued records are written,
    waiting at most :data:`_BACKGROUND_LOG_EXIT_DRAIN_S`. At interpreter exit
    that budget is shared by every handler, and records the disk has not taken
    by then are abandoned, so exit does not hang on a stalled disk.
    """

    def __init__(self, target: logging.Handler) -> None:
        super().__init__(cast("queue.Queue[logging.LogRecord]", None))
        self.target = target
        self.setLevel(target.level)
        self.setFormatter(target.formatter)
        self.filters, target.filters = target.filters, []
        target.setFormatter(_PREFORMATTED)
        if hasattr(target, "_omnigent_process_log_path"):
            self._omnigent_process_log_path = target._omnigent_process_log_path
        _skip_at_logging_shutdown(target)
        _live_background_handlers.add(self)

    def emit(self, record: logging.LogRecord) -> None:
        if sys.is_finalizing():
            self._emit_while_finalizing(record)
        else:
            super().emit(record)

    def _emit_while_finalizing(self, record: logging.LogRecord) -> None:
        """Write a record logged after exit, e.g. from a ``__del__``, without the writer.

        The writer thread can no longer run, and ``prepare()`` needs
        ``copy``, which finalization dismantles. When the writer stopped
        mid-work it may hold *target*'s locks, so the record is dropped.
        """
        writer = _background_writer
        if writer is not None and (writer._writing or writer._items):
            return
        try:
            text = self.format(record)
            prepared = logging.LogRecord.__new__(logging.LogRecord)
            prepared.__dict__.update(record.__dict__)
            prepared.msg = prepared.message = text
            prepared.args = prepared.exc_info = prepared.exc_text = prepared.stack_info = None
            self.target.handle(prepared)
        except Exception:  # noqa: BLE001 - as logging does for a failed emit
            self.handleError(record)

    def enqueue(self, record: logging.LogRecord) -> None:
        if _write_inline:
            self.target.handle(record)
            return
        writer = _running_background_writer()
        writer.put(self.target, record)
        if _exiting and threading.current_thread() is not writer.thread:
            # Exit may be past logging.shutdown's drains (an exit callback
            # registered before ``import logging``), and finalization stops
            # the writer, so wait here within exit's shared budget.
            _drain_for_exit()

    def close(self) -> None:
        # dictConfig closes handlers and may keep using them, so each close
        # drains; a closed FileHandler reopens its file on the next record.
        if _write_inline:
            self.target.close()
        else:
            writer = _running_background_writer()
            writer.put(self.target, None)
            drained = _drain_for_exit() if _exiting else writer.drain(_BACKGROUND_LOG_EXIT_DRAIN_S)
            if drained:
                # The writer is idle, so this does not wait on it.
                self.target.close()
        super().close()


def background_file_handler(filename: str, encoding: str | None = None) -> BackgroundFileHandler:
    """Return a :class:`BackgroundFileHandler` appending to *filename*; a dictConfig factory."""
    return BackgroundFileHandler(logging.FileHandler(filename, encoding=encoding))


def _move_file_writes_off_thread() -> None:
    """Replace every file handler in the process with a :class:`BackgroundFileHandler`.

    This covers the process log and one set up earlier in the process, such as
    the CLI diagnostics log. One wrapper per handler, so a handler shared by
    several loggers stays shared.
    """
    loggers = [logging.getLogger()]
    loggers += [
        logger
        for logger in list(logging.Logger.manager.loggerDict.values())
        if isinstance(logger, logging.Logger)
    ]
    wrappers: dict[int, BackgroundFileHandler] = {}
    for logger in loggers:
        for handler in list(logger.handlers):
            if not isinstance(handler, logging.FileHandler):
                continue
            wrapper = wrappers.get(id(handler))
            if wrapper is None:
                wrapper = wrappers[id(handler)] = BackgroundFileHandler(handler)
            logger.removeHandler(handler)
            logger.addHandler(wrapper)


def configure_process_logging(
    destination: str,
    *,
    log_path: str | Path | None = None,
    level: int | None = None,
    log_to_stderr: bool | None = None,
    logger_names: Sequence[str] = ("omnigent",),
    root: bool = True,
    force: bool = False,
    debug_log_send: Callable[[list[dict[str, object]]], None] | None = None,
    background_writes: bool = False,
) -> Path:
    """Configure Python logging for one process destination.

    The returned file always receives logs. Stderr receives logs only when
    requested and an interactive terminal stream is available. When provided,
    ``debug_log_send`` receives prepared debug-log batches on a daemon thread;
    otherwise the environment-gated ZeroBus sender remains the default.
    ``background_writes`` moves every log file write in the process to one
    writer thread (see :class:`BackgroundFileHandler`), for a process whose
    logging thread is an event loop that must not wait on the disk.
    """
    global _current_process_log_path

    resolved_level = effective_log_level() if level is None else level
    path = Path(log_path).expanduser() if log_path is not None else _process_log_file_from_env()
    if path is None:
        path = create_process_log_path(destination)
        # A process that dies before its first record would leave this
        # freshly created file empty forever (crash-at-birth hosts littered
        # dozens a day); sweep it on exit. Self-allocated paths only — a
        # parent-published or explicit path is the caller's to manage.
        atexit.register(_unlink_if_empty, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _current_process_log_path = path

    formatter = RedactingLogFormatter(use_colors=False)
    handlers: list[logging.Handler] = []

    file_handler = _ProcessLogFileHandler(path, encoding="utf-8")
    file_handler.setLevel(resolved_level)
    file_handler.setFormatter(formatter)
    file_handler._omnigent_process_log_path = str(path)
    handlers.append(file_handler)

    mirror = should_log_to_stderr() if log_to_stderr is None else log_to_stderr
    if mirror:
        stream_handler = terminal_stream_handler()
        if not isinstance(stream_handler, logging.NullHandler):
            stream_handler.setLevel(resolved_level)
            stream_handler.setFormatter(terminal_log_formatter())
            handlers.append(stream_handler)

    if root:
        root_logger = logging.getLogger()
        root_logger.setLevel(resolved_level)
        if force:
            logging.basicConfig(
                level=resolved_level,
                format=DEFAULT_LOG_FORMAT,
                datefmt=DEFAULT_LOG_DATEFMT,
                handlers=handlers,
                force=True,
            )
            # ``basicConfig`` uses the supplied handlers as-is.
        else:
            for handler in handlers:
                _add_handler_once(root_logger, handler)

    for name in logger_names:
        logger = logging.getLogger(name)
        logger.setLevel(resolved_level)
        if not logger.propagate or not root:
            for handler in handlers:
                _add_handler_once(logger, handler)

    if background_writes:
        _move_file_writes_off_thread()

    # Mirror the file handler's reach with the optional debug-log upload sink,
    # so it captures the same records this process writes to disk.
    from omnigent.debug_logging import attach_debug_log_sink, attach_sse_file_sink

    sink_targets = _debug_sink_target_loggers(logger_names, root=root)
    attach_debug_log_sink(
        sink_targets,
        source=destination,
        level=resolved_level,
        send=debug_log_send,
    )
    # Opt-in local SSE-event file sink (OMNIGENT_SSE_LOG_TO_FILE), independent of
    # the debug-log table above; a no-op when the env var is not truthy.
    attach_sse_file_sink(source=destination, level=resolved_level)

    logging.captureWarnings(True)
    return path


def _debug_sink_target_loggers(logger_names: Sequence[str], *, root: bool) -> list[logging.Logger]:
    """Loggers the debug-log sink must attach to, mirroring the file handler.

    The sink has to sit wherever a record is actually handled. A package logger
    with ``propagate=False`` (e.g. ``omnigent`` under the CLI diagnostics setup)
    never reaches root, so a root-only sink would miss every record logged under
    it. This matches the file-handler placement in
    :func:`configure_process_logging` exactly, so the sink captures the same
    records the process writes to disk.
    """
    targets: list[logging.Logger] = []
    if root:
        targets.append(logging.getLogger())
    for name in logger_names:
        logger = logging.getLogger(name)
        if not logger.propagate or not root:
            targets.append(logger)
    return targets


def _add_handler_once(logger: logging.Logger, handler: logging.Handler) -> None:
    path = getattr(handler, "_omnigent_process_log_path", None)
    is_stderr = getattr(handler, "_omnigent_process_log_stderr", False)
    for existing in logger.handlers:
        if path is not None and getattr(existing, "_omnigent_process_log_path", None) == path:
            handler.close()
            return
        if is_stderr and getattr(existing, "_omnigent_process_log_stderr", False):
            handler.close()
            return
    logger.addHandler(handler)


@contextmanager
def child_logging_popen_kwargs(env: dict[str, str]) -> Iterator[ChildLoggingPopenKwargs]:
    """Prepare inherited terminal-fd kwargs for a child process.

    Mutates *env* only when ``--log-to-stderr`` requested a mirror and the
    current process has an interactive stderr. On POSIX the returned kwargs
    include ``pass_fds`` so a detached child can still write logs to that TTY.
    """
    owned_fd: int | None = None
    if env_truthy(env.get(LOG_TO_STDERR_ENV_VAR)) and IS_POSIX:
        fd_text = env.get(LOG_TTY_FD_ENV_VAR)
        if fd_text:
            with contextlib.suppress(OSError, ValueError):
                owned_fd = os.dup(int(fd_text))
                os.set_inheritable(owned_fd, True)
                env[LOG_TTY_FD_ENV_VAR] = str(owned_fd)
        else:
            with contextlib.suppress(OSError):
                if sys.stderr.isatty():
                    owned_fd = os.dup(sys.stderr.fileno())
                    os.set_inheritable(owned_fd, True)
                    env[LOG_TTY_FD_ENV_VAR] = str(owned_fd)
    try:
        fd_values: list[int] = []
        fd_text = env.get(LOG_TTY_FD_ENV_VAR)
        if fd_text and IS_POSIX:
            with contextlib.suppress(ValueError):
                fd_values.append(int(fd_text))
        yield {"pass_fds": tuple(fd_values)} if fd_values else {}
    finally:
        if owned_fd is not None:
            with contextlib.suppress(OSError):
                os.close(owned_fd)
