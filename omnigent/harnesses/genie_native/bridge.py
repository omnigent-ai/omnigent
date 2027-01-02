"""tmux bridge + session-rollout paths for the genie-native terminal harness.

The runner launches the interactive ``genie`` TUI in a runner-owned tmux pane
and records that pane here via :func:`write_tmux_target`. Directions:

- **web-UI → TUI**: :func:`inject_user_message` delivers each turn via a tmux
  bracketed paste + Enter (the goose-/cursor-/copilot-native model — genie
  exposes no remote-input channel on its CLI).
- **TUI → web**: ``genie`` writes codex-style session rollouts at
  ``$GENIE_HOME/sessions/<YYYY>/<MM>/<DD>/rollout-<ts>-<uuid>.jsonl``
  (``session_meta`` / ``response_item`` / ``event_msg`` records);
  :mod:`omnigent.harnesses.genie_native.forwarder` tails the file whose
  ``session_meta.cwd`` matches the workspace.
- **Interrupt** (Stop → ``Escape``) and **hard stop** (:func:`kill_session`)
  go through the pane as well.

Unlike copilot-native, the vendor session id is **not** assignable (no
``--session-id`` flag): :func:`discover_new_rollout` finds the rollout minted
for this launch (``session_meta`` cwd and start time match), and the runner
persists its embedded uuid as ``external_session_id`` for ``genie resume``.

Genie's first-launch **profile picker** is answered automatically by
:func:`wait_for_ready` — Enter selects the highlighted last-used profile —
so a managed launch never deadlocks on the modal.

Verified against ``genie`` v0.6.0. See ``docs/GENIE_NATIVE_DESIGN.md``.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from omnigent._platform import stable_user_id
from omnigent.native.input_ready import PaneSettledProbe
from omnigent.util.json_types import JsonObject as _JsonObject

#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_GENIE_NATIVE_BRIDGE_DIR"

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "genie-native"
_TMUX_FILE = "tmux.json"
_TMUX_READY_TIMEOUT_S = 30.0
_TMUX_SEND_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_PASTE_SETTLE_S = 0.3
_PASTE_BUFFER = "omnigent-genie-paste"
_PASTE_COMMIT_TIMEOUT_S = 5.0
# Pane-settled readiness gate (genie's busy footer differs from its idle one).
_SETTLE_STABLE_POLLS = 3
#: How long after launch the TUI may record its session start (picker included).
_LAUNCH_START_WINDOW_S = 60.0
#: Seconds between discovery scans; they run until the first turn is submitted.
_DISCOVER_POLL_INTERVAL_S = 1.0

#: Pane needles. The profile picker blocks input until answered; the composer
#: footer marker appears once the prompt accepts typing (absent on the picker).
_PROFILE_PICKER_NEEDLES = ("Select a profile", "Choose a Databricks profile")
_COMPOSER_NEEDLE = "? for shortcuts"


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge dir, e.g. ``/tmp/omnigent-<uid>/genie-native/<hash>``."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_root() -> Path:
    """Return the configured genie-native bridge root."""
    return _BRIDGE_ROOT


def genie_home() -> Path:
    """Return ``$GENIE_HOME`` (default ``~/.genie``) as genie resolves it."""
    raw = os.environ.get("GENIE_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".genie"


def _rollout_glob() -> str:
    """Codex-style dated rollout layout: ``sessions/<Y>/<M>/<D>/rollout-*-<uuid>.jsonl``."""
    return "rollout-*.jsonl"


def iter_rollouts() -> list[Path]:
    """Return every rollout file under ``$GENIE_HOME/sessions``, newest-first."""
    root = genie_home() / "sessions"
    try:
        files = list(root.glob(f"*/*/*/{_rollout_glob()}"))
    except OSError:
        return []
    return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)


def genie_rollout_for_session(genie_session_id: str) -> Path | None:
    """Return the rollout file for *genie_session_id*, if one exists."""
    suffix = f"-{genie_session_id}.jsonl"
    for path in iter_rollouts():
        if path.name.endswith(suffix):
            return path
    return None


def genie_session_recording_exists(genie_session_id: str) -> bool:
    """Return whether genie has prior on-disk state for *genie_session_id*.

    The resume guard: ``genie resume <id>`` on an id genie never recorded
    would fail — pick a fresh ``genie`` launch instead.
    """
    return genie_rollout_for_session(genie_session_id) is not None


def _rollout_meta(path: Path) -> dict[str, object] | None:
    """Read the first ``session_meta`` record's payload from a rollout file."""
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("type") == "session_meta":
                    payload = record.get("payload")
                    return payload if isinstance(payload, dict) else None
    except OSError:
        pass
    return None


def _rollout_session_id(path: Path) -> str | None:
    """Extract the embedded session uuid from a rollout's ``session_meta``."""
    meta = _rollout_meta(path)
    sid = meta.get("session_id") if isinstance(meta, dict) else None
    if isinstance(sid, str) and sid:
        return sid
    # Fall back to the filename suffix (rollout-<ts>-<uuid>.jsonl).
    stem = path.stem
    marker = stem.rfind("-")
    candidate = stem[marker + 1 :] if marker != -1 else ""
    return candidate or None


def _is_subagent_rollout(meta: dict[str, object]) -> bool:
    """Return whether *meta* belongs to a genie sub-agent, not the user's thread.

    Genie records its own sub-agents (e.g. the approval guardian) beside the
    parent, with the same ``cwd`` and ``session_id``.
    """
    source = meta.get("source")
    return bool(meta.get("parent_thread_id")) or (
        isinstance(source, dict) and "subagent" in source
    )


def _rollout_started_at(meta: dict[str, object]) -> float | None:
    """Return the epoch time *meta* says its genie session started, if recorded."""
    raw = meta.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        return datetime.fromisoformat(raw).timestamp()
    except ValueError:
        return None


def find_launch_rollout(workspace: Path | str, *, launched_at: float) -> tuple[str, Path] | None:
    """Scan once for the rollout of the TUI launched in *workspace* at *launched_at*.

    Genie creates the file on the first turn but records when the TUI started,
    so an idle launch still matches its own rollout and not one from another
    genie started later in the same workspace. Sub-agent rollouts are skipped.

    :param workspace: The terminal's cwd as genie records it.
    :param launched_at: Epoch time taken just before the TUI was launched.
    :returns: ``(session_id, rollout_path)`` of the earliest matching start.
    """
    real_workspace = os.path.realpath(str(workspace))
    best: tuple[float, Path] | None = None
    for path in iter_rollouts():
        try:
            if path.stat().st_mtime < launched_at:
                continue
        except OSError:
            continue
        meta = _rollout_meta(path)
        if meta is None or _is_subagent_rollout(meta):
            continue
        cwd = meta.get("cwd")
        if not isinstance(cwd, str) or os.path.realpath(cwd) != real_workspace:
            continue
        started_at = _rollout_started_at(meta)
        if started_at is None or not 0 <= started_at - launched_at <= _LAUNCH_START_WINDOW_S:
            continue
        if best is None or started_at < best[0]:
            best = (started_at, path)
    if best is None:
        return None
    session_id = _rollout_session_id(best[1])
    return (session_id, best[1]) if session_id else None


async def discover_new_rollout(
    workspace: Path | str,
    *,
    launched_at: float,
    poll_interval_s: float = _DISCOVER_POLL_INTERVAL_S,
) -> tuple[str, Path]:
    """Wait for :func:`find_launch_rollout` to match, however long the TUI sits idle.

    Has no deadline because the user may type the first message at any time;
    the owning task is cancelled when the terminal is torn down.
    """
    while True:
        found = await asyncio.to_thread(find_launch_rollout, workspace, launched_at=launched_at)
        if found is not None:
            return found
        await asyncio.sleep(poll_interval_s)


def _ensure_dir(path: Path) -> None:
    """Create *path* (and parents) with owner-only permissions."""
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def _is_owner_only(path: Path) -> bool:
    """Return whether *path* is a dir with no group/other access."""
    try:
        return path.is_dir() and (path.stat().st_mode & 0o077) == 0
    except OSError:
        return False


def _ensure_secure_bridge_dir(bridge_dir: Path) -> None:
    """Require the bridge root and session dir to be owner-only directories."""
    # mkdir(parents=True) creates the root with the umask mode, so tighten it too.
    _ensure_dir(_BRIDGE_ROOT)
    _ensure_dir(bridge_dir)
    for candidate in (_BRIDGE_ROOT, bridge_dir):
        if not _is_owner_only(candidate):
            raise RuntimeError(f"genie-native bridge path {candidate} is not owner-only")


def prepare_bridge_files(bridge_dir: Path) -> None:
    """Create a fresh bridge dir for a (re)launch — mirrors qwen/copilot parity.

    genie needs no input/event files in the bridge dir (injection is tmux,
    rollouts live under ``$GENIE_HOME``); only the dir itself (for
    ``tmux.json``) is required.
    """
    _ensure_secure_bridge_dir(bridge_dir)


def build_genie_native_spawn_env(session_id: str) -> dict[str, str]:
    """Build the ``HARNESS_GENIE_NATIVE_*`` env the harness executor reads.

    The executor only needs the bridge dir (to locate ``tmux.json`` for pane
    injection). genie's profile / resume flags are set by the runner when it
    launches the TUI (``_auto_create_genie_terminal``), not here.

    :param session_id: The Omnigent session id (keys the bridge dir).
    :returns: Env-var overrides for the harness spawn.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    return {BRIDGE_DIR_ENV_VAR: str(bridge_dir)}


# ---------------------------------------------------------------------------
# tmux target (display pane) — injection, interrupt, hard-stop, pane probes.
# ---------------------------------------------------------------------------


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """Advertise the tmux socket + target for the running genie terminal."""
    _ensure_dir(bridge_dir)
    payload: _JsonObject = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
        "updated_at": time.time(),
    }
    if pid is not None:
        payload["pid"] = pid
    tmp = bridge_dir / (_TMUX_FILE + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp, bridge_dir / _TMUX_FILE)


def read_tmux_info(bridge_dir: Path) -> dict[str, str] | None:
    """Return ``{socket_path, tmux_target}`` from ``tmux.json``, or ``None``."""
    try:
        raw = (bridge_dir / _TMUX_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    socket_path = data.get("socket_path")
    tmux_target = data.get("tmux_target")
    if (
        isinstance(socket_path, str)
        and socket_path
        and isinstance(tmux_target, str)
        and tmux_target
    ):
        return {"socket_path": socket_path, "tmux_target": tmux_target}
    return None


def _wait_for_tmux_info(bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
    """Block until ``tmux.json`` is advertised, or raise on timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        info = read_tmux_info(bridge_dir)
        if info is not None:
            return info
        time.sleep(_POLL_INTERVAL_S)
    raise RuntimeError(f"genie-native tmux target was not advertised within {timeout_s:.0f}s")


def _run_tmux(socket_path: str, *args: str) -> None:
    """Invoke ``tmux -S <socket> <args...>`` and raise on failure."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"tmux command timed out after {_TMUX_SEND_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "<no output>"
        raise RuntimeError(f"tmux command failed (rc={proc.returncode}): {detail}")


def _capture_pane(socket_path: str, tmux_target: str) -> str:
    """Capture the visible pane contents; ``""`` on any failure."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "capture-pane", "-p", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _paste_payload_bytes(text: str) -> bytes:
    r"""Encode text for ``tmux load-buffer``: line breaks → CR, tabs kept, other
    control bytes dropped (a stray ESC would close the bracketed-paste early)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    body = bytearray()
    for ch in normalized:
        if ch == "\n":
            body.append(0x0D)
            continue
        if ch == "\t":
            body.append(0x09)
            continue
        if ord(ch) < 0x20:
            continue
        body.extend(ch.encode("utf-8"))
    return bytes(body)


def _session_alive(socket_path: str, tmux_target: str) -> bool:
    """Return whether the tmux session/pane still exists (the TUI is running)."""
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "has-session", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def _submit_needle(content: str) -> str:
    """A stable single-line substring used to confirm the paste rendered."""
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if len(stripped) >= 4:
            return stripped[:24]
    stripped = content.strip()
    return stripped[:24] if len(stripped) >= 4 else ""


def _settle_pane(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Best-effort wait until the genie composer is ready to receive a paste."""
    deadline = time.monotonic() + timeout_s
    previous = _capture_pane(socket_path, tmux_target)
    stable = 0
    while time.monotonic() < deadline:
        time.sleep(_POLL_INTERVAL_S)
        current = _capture_pane(socket_path, tmux_target)
        if current and current == previous:
            stable += 1
            if stable >= _SETTLE_STABLE_POLLS:
                return
        else:
            stable = 0
        previous = current


def wait_for_ready(
    bridge_dir: Path,
    *,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    poll_interval_s: float = _POLL_INTERVAL_S,
) -> bool:
    """Block until the genie composer accepts input; auto-answer the profile picker.

    A multi-profile setup can open genie's profile picker modal, which swallows
    keys — a paste sent into it is lost. Enter selects the highlighted
    (last-used) profile, then we wait for the composer footer marker. Returns
    ``False`` on timeout — the caller injects anyway (best effort).

    :param bridge_dir: The genie-native bridge dir holding ``tmux.json``.
    :param timeout_s: Max seconds to wait for the composer.
    :param poll_interval_s: Seconds between pane polls.
    :returns: ``True`` once the composer is up; ``False`` on timeout.
    """
    try:
        info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    except RuntimeError:
        return False
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    deadline = time.monotonic() + timeout_s
    picker_answered = False
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        if _COMPOSER_NEEDLE in pane:
            return True
        if not picker_answered and any(needle in pane for needle in _PROFILE_PICKER_NEEDLES):
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
            picker_answered = True
        time.sleep(poll_interval_s)
    return _COMPOSER_NEEDLE in _capture_pane(socket_path, tmux_target)


def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """Deliver a web-UI user message into the Genie TUI via a tmux paste.

    Clears any leftover draft (``C-a`` + ``C-k``), pastes *content*
    (bracketed-paste so interior newlines stay data), settles, then submits
    with a single Enter. Mirrors
    :func:`omnigent.harnesses.goose_native.bridge.inject_user_message`.

    :param bridge_dir: The genie-native bridge dir holding ``tmux.json``.
    :param content: User text (non-empty).
    :param timeout_s: Per-readiness-gate timeout.
    :raises RuntimeError: If the tmux target is never advertised or a tmux
        command fails.
    """
    if not content:
        raise RuntimeError("genie-native injection requires non-empty content")
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        raise RuntimeError(
            "genie terminal is no longer running (the TUI exited); restart the session"
        )
    _settle_pane(socket_path, tmux_target, timeout_s=timeout_s)
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-a")
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-k")
    fd, paste_path_raw = tempfile.mkstemp(dir=bridge_dir, prefix="paste_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as paste_file:
            paste_file.write(_paste_payload_bytes(content + "\n"))
        _run_tmux(socket_path, "load-buffer", "-b", _PASTE_BUFFER, paste_path_raw)
        _run_tmux(
            socket_path,
            "paste-buffer",
            "-p",
            "-d",
            "-b",
            _PASTE_BUFFER,
            "-t",
            tmux_target,
        )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(paste_path_raw)
    needle = _submit_needle(content)
    if needle:
        deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
        while time.monotonic() < deadline:
            if needle in _capture_pane(socket_path, tmux_target):
                break
            time.sleep(_POLL_INTERVAL_S)
    time.sleep(_PASTE_SETTLE_S)
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")


def inject_interrupt(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Cancel the in-flight genie turn by sending ``Escape`` to the pane."""
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "Escape")


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the genie session by killing its tmux session."""
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def capture_genie_pane(bridge_dir: Path) -> str | None:
    """Return the visible genie pane text, or ``None`` if the TUI is not running."""
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        return None
    return _capture_pane(socket_path, tmux_target)


def send_genie_pane_keys(bridge_dir: Path, *keys: str) -> None:
    """Send one or more keys to the genie pane (tmux ``send-keys``)."""
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError("genie-native tmux target not advertised")
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], *keys)


#: Provider ``input_ready_probe``: the pane-settled gate is the robust
#: readiness signal across genie's boot screens (profile picker, update banner).
native_input_ready = PaneSettledProbe(_SETTLE_STABLE_POLLS)
