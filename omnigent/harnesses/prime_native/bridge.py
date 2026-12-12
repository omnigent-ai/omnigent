"""Bridge utilities for the prime-native terminal harness.

``omnigent prime`` / ``omnigent prime-agent`` launches the interactive
``prime-agent`` TUI in a runner-owned tmux pane. This module coordinates:

- per-session bridge directories (``tmux.json``, ``session.json``, claim locks)
- dynamic discovery of the ``prime-agent`` session file/id for this terminal
- web-UI message delivery (via ``prime-agent send [--steer]`` with tmux
  bracketed-paste fallback)
- interrupt (``Escape`` to the pane) and hard stop (``prime-agent stop`` +
  tmux ``kill-session``)
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent._platform import resolve_cli_binary, stable_user_id
from omnigent.native.input_ready import PaneSettledProbe

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_PRIME_NATIVE_BRIDGE_DIR"

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "prime-native"
_TMUX_FILE = "tmux.json"
_SESSION_FILE = "session.json"
_CLAIMS_DIR = "claims"
_TMUX_READY_TIMEOUT_S = 30.0
_TMUX_SEND_TIMEOUT_S = 10.0
_PRIME_CLI_TIMEOUT_S = 15.0
_POLL_INTERVAL_S = 0.2
_LAUNCH_SKEW_S = 5.0
_SETTLE_STABLE_POLLS = 2

_pane_settled_probe = PaneSettledProbe(_SETTLE_STABLE_POLLS)


class PrimeInputNotSent(RuntimeError):
    """Raised when a web-UI message could not be delivered to prime-agent."""


def bridge_root() -> Path:
    """Return the root directory used for native prime-agent bridge files."""
    return _BRIDGE_ROOT


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge directory for *session_id*."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict[str, object] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def build_prime_native_spawn_env(session_id: str) -> dict[str, str]:
    """Return spawn env vars for the ``prime-native`` harness executor."""
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    return {BRIDGE_DIR_ENV_VAR: str(bridge_dir)}


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path | str,
    tmux_target: str,
    workspace: str | None = None,
    launch_epoch_s: float | None = None,
) -> None:
    """Record the runner-owned tmux socket + target for *bridge_dir*."""
    payload: dict[str, object] = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
    }
    if workspace is not None:
        payload["workspace"] = workspace
    if launch_epoch_s is not None:
        payload["launch_epoch_s"] = launch_epoch_s
    _write_json_atomic(bridge_dir / _TMUX_FILE, payload)


def read_tmux_info(bridge_dir: Path) -> dict[str, str] | None:
    """Read the recorded tmux target info, or ``None`` if unavailable."""
    data = _read_json(bridge_dir / _TMUX_FILE)
    if data is None:
        return None
    socket_path = data.get("socket_path")
    tmux_target = data.get("tmux_target")
    if not isinstance(socket_path, str) or not isinstance(tmux_target, str):
        return None
    result: dict[str, str] = {
        "socket_path": socket_path,
        "tmux_target": tmux_target,
    }
    workspace = data.get("workspace")
    if isinstance(workspace, str):
        result["workspace"] = workspace
    return result


def write_prime_session_info(
    bridge_dir: Path,
    *,
    prime_session_id: str,
    session_file: str | Path,
    active_session_id: str | None = None,
) -> None:
    """Persist the discovered prime-agent session metadata in *bridge_dir*."""
    payload: dict[str, object] = {
        "prime_session_id": prime_session_id,
        "session_file": str(session_file),
    }
    if active_session_id:
        payload["active_session_id"] = active_session_id
    _write_json_atomic(bridge_dir / _SESSION_FILE, payload)


def read_prime_session_info(bridge_dir: Path) -> dict[str, str] | None:
    """Read the bound prime-agent session metadata, or ``None`` if unbound."""
    data = _read_json(bridge_dir / _SESSION_FILE)
    if data is None:
        return None
    sid = data.get("prime_session_id")
    sfile = data.get("session_file")
    if not isinstance(sid, str) or not isinstance(sfile, str):
        return None
    result: dict[str, str] = {
        "prime_session_id": sid,
        "session_file": sfile,
    }
    active = data.get("active_session_id")
    if isinstance(active, str) and active:
        result["active_session_id"] = active
    return result


def clear_prime_session_info(bridge_dir: Path) -> None:
    """Remove any stale bound session metadata before a fresh terminal launch."""
    with contextlib.suppress(OSError):
        (bridge_dir / _SESSION_FILE).unlink()


def prime_sessions_dir() -> Path:
    """Return prime-agent's default saved sessions directory."""
    override = os.environ.get("PRIME_AGENT_SESSIONS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".prime" / "agent" / "sessions"


def _parse_iso_timestamp(value: object) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.timestamp()
    except ValueError:
        return None


def _resolve_prime_binary() -> str:
    env_cmd = os.environ.get("OMNIGENT_PRIME_COMMAND", "").strip()
    if env_cmd:
        return env_cmd
    return resolve_cli_binary("prime-agent") or "prime-agent"


def _query_prime_daemon_sessions() -> list[dict[str, object]]:
    """Query ``prime-agent sessions --json`` for live sessions."""
    binary = _resolve_prime_binary()
    try:
        proc = subprocess.run(
            [binary, "sessions", "--json"],
            capture_output=True,
            text=True,
            timeout=_PRIME_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return []
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, list):
        return []
    return [row for row in sessions if isinstance(row, dict)]


def _claim_prime_session(prime_session_id: str, owner_id: str) -> bool:
    claims_dir = _BRIDGE_ROOT / _CLAIMS_DIR
    _ensure_dir(claims_dir)
    claim_path = claims_dir / f"{prime_session_id}.claim"
    try:
        fd = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            existing = claim_path.read_text(encoding="utf-8").strip()
            return existing == owner_id
        except OSError:
            return False
    except OSError:
        return False
    try:
        os.write(fd, owner_id.encode("utf-8"))
    finally:
        os.close(fd)
    return True


def _scan_jsonl_sessions(
    workspace_real: str,
    launch_epoch_s: float,
    *,
    explicit_session_id: str | None = None,
) -> list[dict[str, object]]:
    """Fallback discovery by scanning ``~/.prime/agent/sessions/*.jsonl`` headers."""
    sdir = prime_sessions_dir()
    if not sdir.is_dir():
        return []
    candidates: list[dict[str, object]] = []
    floor_s = launch_epoch_s - _LAUNCH_SKEW_S
    for path in sorted(sdir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            st = path.stat()
        except OSError:
            continue
        if explicit_session_id is None and st.st_mtime < floor_s:
            break
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as fh:
                first_line = fh.readline()
            header = json.loads(first_line)
        except (OSError, ValueError):
            continue
        if not isinstance(header, dict) or header.get("type") != "session":
            continue
        sid = header.get("id")
        if not isinstance(sid, str) or not sid:
            continue
        if explicit_session_id is not None:
            if sid == explicit_session_id or str(path) == explicit_session_id:
                candidates.append(
                    {
                        "sessionId": sid,
                        "sessionFile": str(path),
                        "cwd": header.get("cwd", ""),
                        "created": header.get("timestamp", ""),
                        "rlmDepth": header.get("rlmDepth", 0),
                    }
                )
            continue
        if header.get("rlmDepth", 0) not in (0, None):
            continue
        cwd = header.get("cwd")
        if not isinstance(cwd, str) or os.path.realpath(cwd) != workspace_real:
            continue
        created_ts = _parse_iso_timestamp(header.get("timestamp"))
        if created_ts is not None and created_ts < floor_s:
            continue
        candidates.append(
            {
                "sessionId": sid,
                "sessionFile": str(path),
                "cwd": cwd,
                "created": header.get("timestamp", ""),
                "rlmDepth": 0,
            }
        )
    return candidates


def discover_prime_session(
    *,
    workspace: str,
    launch_epoch_s: float,
    bridge_dir: Path,
    owner_id: str,
    explicit_session_id: str | None = None,
) -> dict[str, str] | None:
    """Discover and claim the prime-agent session belonging to this terminal.

    Checks ``prime-agent sessions --json`` first (to also capture
    ``activeSessionId`` for ``prime-agent send``), then falls back to scanning
    ``~/.prime/agent/sessions/*.jsonl``.
    """
    existing = read_prime_session_info(bridge_dir)
    if existing is not None:
        return existing

    workspace_real = os.path.realpath(workspace)
    floor_s = launch_epoch_s - _LAUNCH_SKEW_S

    daemon_rows = _query_prime_daemon_sessions()
    matched: list[tuple[float, dict[str, object]]] = []
    for row in daemon_rows:
        sid = row.get("sessionId")
        sfile = row.get("sessionFile")
        if not isinstance(sid, str) or not isinstance(sfile, str):
            continue
        if explicit_session_id is not None:
            if (
                sid == explicit_session_id
                or sfile == explicit_session_id
                or row.get("activeSessionId") == explicit_session_id
            ):
                ts = (
                    _parse_iso_timestamp(row.get("modified"))
                    or _parse_iso_timestamp(row.get("created"))
                    or time.time()
                )
                matched.append((ts, row))
            continue
        if row.get("rlmDepth", 0) not in (0, None):
            continue
        cwd = row.get("cwd")
        if not isinstance(cwd, str) or os.path.realpath(cwd) != workspace_real:
            continue
        created_ts = _parse_iso_timestamp(row.get("created"))
        if created_ts is not None and created_ts < floor_s:
            continue
        matched.append((created_ts or time.time(), row))

    if not matched:
        for row in _scan_jsonl_sessions(
            workspace_real, launch_epoch_s, explicit_session_id=explicit_session_id
        ):
            ts = _parse_iso_timestamp(row.get("created")) or time.time()
            matched.append((ts, row))

    matched.sort(key=lambda item: item[0], reverse=True)
    for _, row in matched:
        sid = str(row["sessionId"])
        sfile = str(row["sessionFile"])
        active = row.get("activeSessionId")
        active_str = str(active) if isinstance(active, str) and active else None
        if explicit_session_id is None and not _claim_prime_session(sid, owner_id):
            continue
        write_prime_session_info(
            bridge_dir,
            prime_session_id=sid,
            session_file=sfile,
            active_session_id=active_str,
        )
        return read_prime_session_info(bridge_dir)
    return None


def _wait_for_tmux_info(bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        info = read_tmux_info(bridge_dir)
        if info is not None:
            return info
        time.sleep(_POLL_INTERVAL_S)
    raise PrimeInputNotSent(f"prime-native tmux target not advertised in {bridge_dir}")


def _run_tmux(socket_path: str, *args: str, input_bytes: bytes | None = None) -> str:
    proc = subprocess.run(
        ["tmux", "-S", socket_path, *args],
        input=input_bytes,
        capture_output=True,
        timeout=_TMUX_SEND_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
        raise PrimeInputNotSent(f"tmux {' '.join(args)} failed: {err}")
    return (proc.stdout or b"").decode("utf-8", errors="replace")


def _try_prime_cli_send(bridge_dir: Path, text: str, *, steer: bool) -> bool:
    """Deliver *text* directly through ``prime-agent send`` when a session is bound."""
    info = read_prime_session_info(bridge_dir)
    if info is None:
        return False
    target = info.get("active_session_id") or info.get("prime_session_id")
    if not target:
        return False
    binary = _resolve_prime_binary()
    cmd = [binary, "send"]
    if steer:
        cmd.append("--steer")
    cmd.extend([target, text])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_PRIME_CLI_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _logger.debug("prime-agent send failed, falling back to tmux: %s", exc)
        return False
    if proc.returncode == 0:
        return True
    _logger.debug(
        "prime-agent send returned %s (%s), falling back to tmux",
        proc.returncode,
        proc.stderr.strip(),
    )
    return False


def _inject_via_tmux(bridge_dir: Path, text: str, *, timeout_s: float) -> None:
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    buf_name = f"omnigent-prime-{os.getpid()}-{time.monotonic_ns()}"
    payload = text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")
    _run_tmux(socket_path, "load-buffer", "-b", buf_name, "-", input_bytes=payload)
    _run_tmux(socket_path, "paste-buffer", "-p", "-d", "-b", buf_name, "-t", tmux_target)
    time.sleep(0.05)
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")


def inject_user_message(
    bridge_dir: Path,
    text: str,
    *,
    steer: bool = False,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """Deliver a web-UI user message to the running prime-agent TUI."""
    if not text.strip():
        return
    if _try_prime_cli_send(bridge_dir, text, steer=steer):
        return
    _inject_via_tmux(bridge_dir, text, timeout_s=timeout_s)


def inject_interrupt(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Abort the active prime-agent turn by sending ``Escape`` to the pane."""
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "Escape")


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the prime-agent session and kill its tmux pane."""
    sess = read_prime_session_info(bridge_dir)
    if sess is not None:
        target = sess.get("active_session_id") or sess.get("prime_session_id")
        if target:
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    [_resolve_prime_binary(), "stop", target],
                    capture_output=True,
                    timeout=5.0,
                    check=False,
                )
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: ready once prime-agent registers its session or settles."""
    if read_prime_session_info(bridge_dir_for_session_id(session_id)) is not None:
        return True
    return _pane_settled_probe(session_id, instance)
