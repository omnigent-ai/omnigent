"""tmux bridge + session-state paths for the copilot-native terminal harness.

The runner launches the interactive ``copilot`` TUI in a runner-owned tmux pane
and records that pane here via :func:`write_tmux_target`. Directions:

- **web-UI → TUI**: :func:`inject_user_message` delivers each turn via a tmux
  bracketed paste + Enter (the goose-/cursor-native model — Copilot's remote
  steering surface, ``/remote on``, routes through GitHub and can't drive a
  local pane).
- **TUI → web**: ``copilot`` persists a rich NDJSON event log at
  ``$COPILOT_HOME/session-state/<session-id>/events.jsonl`` (``user.message``,
  ``assistant.message``, ``assistant.turn_*``, ``session.compaction_*``, …);
  :mod:`omnigent.harnesses.copilot_native.forwarder` tails it — the qwen-native
  mirroring model, except the file lives under Copilot's home, not the bridge.
- **Interrupt** (Stop → ``Escape``) and **hard stop** (:func:`kill_session`)
  go through the pane as well.

Copilot's per-launch "Confirm folder trust" dialog is answered automatically by
:func:`wait_for_ready` (Enter selects the default session-scoped "1. Yes"), so a
managed launch never deadlocks on the modal.

Verified against ``copilot`` v1.0.122. See ``docs/COPILOT_NATIVE_DESIGN.md``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

from omnigent._platform import stable_user_id
from omnigent.native.input_ready import PaneSettledProbe
from omnigent.util.json_types import JsonObject as _JsonObject

#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_COPILOT_NATIVE_BRIDGE_DIR"

#: Fixed namespace for deriving a stable copilot ``--session-id`` from an
#: Omnigent conversation id (UUIDv5). Never change it — it would orphan every
#: existing copilot session (resume would mint a new id and lose history).
_COPILOT_SESSION_NAMESPACE = uuid.UUID("f4a8b2c1-3d5e-4f6a-8b9c-0d1e2f3a4b5c")

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "copilot-native"
_TMUX_FILE = "tmux.json"
_TMUX_READY_TIMEOUT_S = 30.0
_TMUX_SEND_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_PASTE_SETTLE_S = 0.3
_PASTE_BUFFER = "omnigent-copilot-paste"
# How long to wait for the pasted text to become visible in the pane before
# sending Enter — submitting before the TUI commits the paste folds the Enter
# into the paste as a newline and the message sits unsent.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# Copilot renders a busy spinner ("Working") during a turn; the composer region
# is detectable but not a clean idle marker, so readiness is detected by the
# pane settling (no byte changes across this many consecutive polls).
_SETTLE_STABLE_POLLS = 3

#: Token config the shared Omnigent MCP relay (``serve-mcp``) reads from the
#: bridge dir. Mirrors cursor-/claude-native (``cursor_native_bridge.py``).
_BRIDGE_CONFIG_FILE = "bridge.json"
#: Name Copilot lists the Omnigent MCP server under.
_MCP_SERVER_NAME = "omnigent"
#: Per-session MCP config passed to copilot via ``--additional-mcp-config
#: @<path>``. Lives in the bridge dir (NOT the workspace), so we never drop a
#: file in the user's repo and concurrent same-workspace sessions can't
#: collide.
_MCP_CONFIG_FILE = "mcp_config.json"

#: Pane needles. The trust dialog blocks input until answered; the footer
#: marker appears once the composer accepts typing (it is absent while the
#: modal is up, so it doubles as the ready signal).
_TRUST_PROMPT_NEEDLE = "Do you trust the files in this folder"
_COMPOSER_NEEDLE = "/ commands"


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge dir, e.g. ``/tmp/omnigent-<uid>/copilot-native/<hash>``."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_root() -> Path:
    """Return the configured copilot-native bridge root."""
    return _BRIDGE_ROOT


def copilot_session_id_for_conversation(conversation_id: str) -> str:
    """Derive a deterministic copilot ``--session-id`` for an Omnigent conversation.

    Copilot accepts a caller-assigned UUID (``--session-id``), so — like qwen —
    we mint a stable UUIDv5 per conversation instead of capturing a vendor id.
    A failed ``external_session_id`` persist self-heals because the id is
    recomputable.
    """
    return str(uuid.uuid5(_COPILOT_SESSION_NAMESPACE, conversation_id))


def copilot_home() -> Path:
    """Return ``$COPILOT_HOME`` (default ``~/.copilot``) as copilot resolves it."""
    raw = os.environ.get("COPILOT_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".copilot"


def copilot_session_state_dir(copilot_session_id: str) -> Path:
    """Return ``$COPILOT_HOME/session-state/<id>`` — the session's on-disk dir."""
    return copilot_home() / "session-state" / copilot_session_id


def copilot_events_file(copilot_session_id: str) -> Path:
    """Return the session's ``events.jsonl`` (the forwarder's tail target)."""
    return copilot_session_state_dir(copilot_session_id) / "events.jsonl"


def copilot_session_recording_exists(copilot_session_id: str) -> bool:
    """Return whether copilot has prior on-disk state for *copilot_session_id*.

    The resume guard: ``--resume`` on an id copilot never recorded would be a
    fresh session at best, so we pick ``--session-id`` (assign) on the first
    launch and ``--resume`` once the state dir exists.
    """
    return copilot_session_state_dir(copilot_session_id).is_dir()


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
            raise RuntimeError(f"copilot-native bridge path {candidate} is not owner-only")


def prepare_bridge_files(bridge_dir: Path) -> None:
    """Create a fresh bridge dir for a (re)launch — mirrors qwen/goose parity.

    copilot needs no input/event files in the bridge dir (injection is tmux,
    events live under ``$COPILOT_HOME``); only the dir itself (for ``tmux.json``
    and the MCP config) is required.
    """
    _ensure_secure_bridge_dir(bridge_dir)


def build_copilot_native_spawn_env(session_id: str) -> dict[str, str]:
    """Build the ``HARNESS_COPILOT_NATIVE_*`` env the harness executor reads.

    The executor only needs the bridge dir (to locate ``tmux.json`` for pane
    injection). copilot's model / session / MCP flags are set by the runner when
    it launches the TUI (``_auto_create_copilot_terminal``), not here.

    :param session_id: The Omnigent session id (keys the bridge dir).
    :returns: Env-var overrides for the harness spawn.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    return {BRIDGE_DIR_ENV_VAR: str(bridge_dir)}


# ---------------------------------------------------------------------------
# Omnigent MCP server config — expose Omnigent's builtin tools (sys_*,
# load_skill, web_fetch, …) to the copilot TUI. Reuses the shared stdio relay
# implemented in ``omnigent.harnesses.claude_native.bridge serve-mcp`` (the same
# server cursor-/claude-/qwen-native point at); only the registration surface
# differs per CLI.
# ---------------------------------------------------------------------------


def write_mcp_bridge_config(bridge_dir: Path) -> None:
    """Write the token config the shared Omnigent MCP relay reads at startup.

    The ``serve-mcp`` relay (spawned by copilot) reads ``bridge.json`` for a
    bearer token and exits if it's missing, so this must exist *before* copilot
    launches. ``bridge.json`` only ever holds ``{token}``; the live tool surface
    is advertised separately via the ``tool_relay.json`` that the runner's
    comment relay writes into this same bridge dir when it starts. Mirrors
    :func:`omnigent.harnesses.cursor_native.bridge.write_mcp_bridge_config`.

    :raises RuntimeError: If the bridge dir fails owner-only validation.
    """
    _ensure_secure_bridge_dir(bridge_dir)
    config_path = bridge_dir / _BRIDGE_CONFIG_FILE
    if config_path.exists():
        return
    payload = {"token": secrets.token_urlsafe(32)}
    tmp = bridge_dir / (_BRIDGE_CONFIG_FILE + ".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, config_path)


def build_mcp_server_entry(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> _JsonObject:
    """Build copilot's ``mcpServers.omnigent`` entry for the Omnigent relay.

    ``tools: ["*"]`` exposes every advertised relay tool; approval stays on
    Omnigent's own policy/elicitation engine inside the relay, so copilot's
    per-call gate would only be a hidden duplicate.
    """
    python = python_executable or sys.executable
    return {
        "type": "local",
        "command": python,
        "args": [
            "-I",
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        "env": {
            "PYTHONUNBUFFERED": "1",
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        },
        "tools": ["*"],
    }


def mcp_config_path(bridge_dir: Path) -> Path:
    """Return the per-session ``--additional-mcp-config`` file path."""
    return bridge_dir / _MCP_CONFIG_FILE


def write_mcp_config(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> Path:
    """Write the per-session Omnigent MCP config for ``--additional-mcp-config``.

    Writes ``{"mcpServers": {"omnigent": ...}}`` to a file *inside the bridge
    dir* (never the workspace) plus the relay token; the runner passes
    ``@<returned path>`` to copilot. Session-scoped by construction, so
    concurrent same-workspace sessions can't collide.

    :returns: Path to the written MCP config file.
    """
    write_mcp_bridge_config(bridge_dir)
    path = mcp_config_path(bridge_dir)
    payload = {
        "mcpServers": {
            _MCP_SERVER_NAME: build_mcp_server_entry(
                bridge_dir, python_executable=python_executable
            )
        }
    }
    tmp = path.with_name(f"{_MCP_CONFIG_FILE}.{secrets.token_hex(8)}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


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
    """Advertise the tmux socket + target for the running copilot terminal."""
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
    raise RuntimeError(f"copilot-native tmux target was not advertised within {timeout_s:.0f}s")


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
    """A stable single-line substring used to confirm the paste rendered.

    Anchored to the LAST qualifying line: the tail of a fresh paste is far less
    likely to already be visible (prior echo, scrollback) than its opening line.
    """
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if len(stripped) >= 4:
            return stripped[:24]
    stripped = content.strip()
    return stripped[:24] if len(stripped) >= 4 else ""


def _settle_pane(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Best-effort wait until the copilot composer is ready to receive a paste.

    The pane is considered settled once captures stop changing for
    :data:`_SETTLE_STABLE_POLLS` consecutive polls. Falls through after the
    timeout (mid-turn steering may never fully settle) rather than raising.
    """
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
    """Block until the copilot composer accepts input; auto-answer folder trust.

    On a workspace copilot hasn't trusted, the TUI opens with a modal "Confirm
    folder trust" dialog that swallows all keys — a paste sent into it is lost.
    The dialog highlights ``1. Yes`` (session-scoped trust, no persistent config
    write) by default, so a single Enter dismisses it; we then wait for the
    composer footer marker. Returns ``False`` on timeout — the caller injects
    anyway (best effort beats hanging the turn).

    :param bridge_dir: The copilot-native bridge dir holding ``tmux.json``.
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
    trust_answered = False
    while time.monotonic() < deadline:
        pane = _capture_pane(socket_path, tmux_target)
        if _COMPOSER_NEEDLE in pane:
            return True
        if not trust_answered and _TRUST_PROMPT_NEEDLE in pane:
            _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
            trust_answered = True
        time.sleep(poll_interval_s)
    return _COMPOSER_NEEDLE in _capture_pane(socket_path, tmux_target)


def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
) -> None:
    """Deliver a web-UI user message into the Copilot TUI via a tmux paste.

    Clears any leftover draft (``C-a`` + ``C-k``), pastes *content* (multi-line
    safe via ``load-buffer``/``paste-buffer -p`` so interior newlines stay data,
    not submits), settles, then submits with a *single* Enter. Mirrors
    :func:`omnigent.harnesses.goose_native.bridge.inject_user_message`.

    :param bridge_dir: The copilot-native bridge dir holding ``tmux.json``.
    :param content: User text (non-empty).
    :param timeout_s: Per-readiness-gate timeout.
    :raises RuntimeError: If the tmux target is never advertised or a tmux
        command fails.
    """
    if not content:
        raise RuntimeError("copilot-native injection requires non-empty content")
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    # Fast-fail if the TUI already exited: otherwise _settle_pane polls a dead
    # pane for the full timeout and the web message is silently lost.
    if not _session_alive(socket_path, tmux_target):
        raise RuntimeError(
            "copilot terminal is no longer running (the TUI exited); restart the session"
        )
    _settle_pane(socket_path, tmux_target, timeout_s=timeout_s)
    # Clear any leftover draft: Home (C-a) + kill-to-end (C-k).
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-a")
    _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-k")
    fd, paste_path_raw = tempfile.mkstemp(dir=bridge_dir, prefix="paste_", suffix=".bin")
    try:
        with os.fdopen(fd, "wb") as paste_file:
            # Trailing newline absorbs any trailing backslash so it can't escape Enter.
            paste_file.write(_paste_payload_bytes(content + "\n"))
        paste_path = paste_path_raw
        _run_tmux(socket_path, "load-buffer", "-b", _PASTE_BUFFER, paste_path)
        _run_tmux(
            socket_path,
            "paste-buffer",
            "-p",  # bracketed-paste markers — the TUI keeps newlines as data
            "-d",  # drop the buffer after pasting
            "-b",
            _PASTE_BUFFER,
            "-t",
            tmux_target,
        )
    finally:
        with contextlib.suppress(OSError):
            os.unlink(paste_path_raw)
    # Wait until the paste is visibly committed before Enter. Submitting mid-
    # paste folds the Enter in as a newline, leaving the message unsent.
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
    """Cancel the in-flight copilot turn by sending ``Escape`` to the pane.

    The harness ``run_turn`` returns right after the paste, so the runner's
    in-process cancel floor can't reach the turn — this is the analog of
    :func:`inject_user_message` for the web UI's Stop button.

    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    # No ``-l``: tmux must interpret ``Escape`` as a key name.
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "Escape")


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the copilot session by killing its tmux session.

    Terminates ``copilot`` and the pane outright — the analog of the user
    manually exiting the attached TUI, for the web UI's "Stop session"
    affordance.

    :raises RuntimeError: If the tmux target is not advertised or kill-session fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def capture_copilot_pane(bridge_dir: Path) -> str | None:
    """Return the visible copilot pane text, or ``None`` if the TUI is not running.

    ``None`` (no advertised tmux target, or a dead pane) is distinct from ``""``
    (a live but empty capture). Mirrors ``capture_goose_pane``.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        return None
    return _capture_pane(socket_path, tmux_target)


def send_copilot_pane_keys(bridge_dir: Path, *keys: str) -> None:
    """Send one or more keys to the copilot pane (tmux ``send-keys``).

    :param bridge_dir: The copilot-native bridge dir holding ``tmux.json``.
    :param keys: tmux key arguments, e.g. ``"Down"`` or ``"Enter"``.
    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError("copilot-native tmux target not advertised")
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], *keys)


#: Provider ``input_ready_probe``: the composer region is detectable but the
#: pane-settled gate is the robust readiness signal across copilot's boot
#: screens (trust dialog, update banners).
native_input_ready = PaneSettledProbe(_SETTLE_STABLE_POLLS)
