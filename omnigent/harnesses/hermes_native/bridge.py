"""Filesystem bridge + tmux injection for the hermes-native terminal harness.

The runner launches the ``hermes`` TUI in a private tmux pane and records that
pane's socket + target here via :func:`write_tmux_target`. The harness executor
then delivers Omnigent web-UI messages into the *same* pane via
:func:`inject_user_message` (tmux bracketed paste + a single Enter) — the Hermes
analog of the goose-native tmux bridge. This is what wires the web-UI chat box to
the running Hermes TUI (and, since the web UI embeds that pane, the message shows
in both surfaces).

When Omnigent policies are configured the runner writes a per-session
``HERMES_HOME`` with a ``pre_tool_call`` hook (via :func:`write_policy_hook_config`)
that evaluates tool calls against the Omnigent policy engine — the same hook used
by the headless ``hermes`` harness (:mod:`omnigent.inner.hermes_executor`). The
``HERMES_HOME`` env var in :func:`build_hermes_native_spawn_env` points the TUI at
this per-session dir so the hook fires alongside Hermes' own approval prompt.

The native TUI's own tool-approval prompt is surfaced to the web UI as a synced
approval card by the runner-side mirror
(:mod:`omnigent.harnesses.hermes_native.permissions`), which reads the pane via
:func:`capture_hermes_pane` and answers it via :func:`send_hermes_pane_keys`.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import TypeAlias

from omnigent._platform import stable_user_id
from omnigent.harnesses.hermes_native.credentials import with_hermes_ci_request_tags
from omnigent.native.input_ready import PaneSettledProbe

_logger = logging.getLogger(__name__)

_ConfigObject: TypeAlias = dict[str, object]

#: Env var carrying the bridge dir into the harness executor process.
BRIDGE_DIR_ENV_VAR = "HARNESS_HERMES_NATIVE_BRIDGE_DIR"

_BRIDGE_ROOT = Path(tempfile.gettempdir()) / f"omnigent-{stable_user_id()}" / "hermes-native"
_TMUX_FILE = "tmux.json"
_TMUX_READY_TIMEOUT_S = 30.0
# A fresh per-session HERMES_HOME cold-starts Hermes (runtime preparation and
# home maintenance), which can take over 30 s before state.db exists. Only the
# delivery readiness gates use this; interrupt and kill keep the short timeout.
_FIRST_INPUT_READY_TIMEOUT_S = 90.0
_TMUX_SEND_TIMEOUT_S = 10.0
_POLL_INTERVAL_S = 0.2
_PASTE_SETTLE_S = 0.3
_PASTE_BUFFER = "omnigent-hermes-paste"
# How long to wait for the pasted text to become visible in the pane before
# sending Enter — submitting before the TUI commits the paste folds the Enter
# into the paste as a newline and the message sits unsent.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# Hermes' prompt_toolkit TUI emits no fixed ready-prompt sentinel; readiness is
# detected by the pane settling (no byte changes across consecutive captures).
# This many stable polls in a row marks the input box ready.
_SETTLE_STABLE_POLLS = 3
# A static startup banner can settle before prompt_toolkit takes ownership of
# terminal input. Require its noncanonical, no-echo mode before the first paste.
# Persistence can lag accepted input, so an absent row never authorizes replay.
_DELIVERY_CONFIRM_TIMEOUT_S = 24.0
_DELIVERY_POLL_INTERVAL_S = 0.3


class HermesInputNotSent(RuntimeError):
    """The terminal did not become ready before any message bytes were sent."""


class HermesApprovalPendingError(HermesInputNotSent):
    """Hermes is waiting on its Dangerous Command panel, so nothing may be typed into the pane."""


class HermesDeliveryUnconfirmed(RuntimeError):
    """The paste was transferred, but Hermes has not confirmed transcript progress."""


def mint_hermes_session_id() -> str:
    """Generate a fresh Hermes session id (UUID4 string)."""
    return str(uuid.uuid4())


_SESSIONS_DDL = """\
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    cwd TEXT,
    started_at REAL NOT NULL
);
"""

_MESSAGES_DDL = """\
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    timestamp REAL NOT NULL DEFAULT 0,
    token_count INTEGER,
    finish_reason TEXT,
    reasoning TEXT,
    reasoning_content TEXT,
    reasoning_details TEXT,
    codex_reasoning_items TEXT,
    codex_message_items TEXT,
    platform_message_id TEXT,
    observed INTEGER DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0
);
"""


def clone_hermes_session(
    source_db: Path,
    target_db: Path,
    source_session_id: str,
    target_session_id: str,
    *,
    workspace: str | None = None,
) -> int:
    """Clone a Hermes session from *source_db* into *target_db* under a new id.

    Copies the entire source database (preserving whatever schema Hermes uses)
    then remaps the session and message rows to the new id. This avoids
    hard-coding the schema — if Hermes adds columns (e.g. ``parent_session_id``)
    the clone picks them up automatically.

    :param source_db: Path to the source Hermes ``state.db``.
    :param target_db: Path to the target Hermes ``state.db`` (created/overwritten).
    :param source_session_id: Hermes session id in the source database.
    :param target_session_id: New session id for the cloned rows.
    :param workspace: If provided, overrides ``cwd`` on the cloned session row.
    """
    # Deferred import: keeps this module importable on interpreters built
    # without the _sqlite3 C extension (the startup orphan sweep imports it).
    try:
        import sqlite3
    except ImportError:
        _logger.warning("sqlite3 unavailable on this interpreter; skipping hermes session clone")
        return 0

    # Validate the source DB before copying: it must have a sessions table
    # and contain the requested session. If not, skip the clone silently so
    # Hermes starts fresh rather than crashing on a broken state.db.
    try:
        src_conn = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
        try:
            row = src_conn.execute(
                "SELECT id FROM sessions WHERE id = ?",
                (source_session_id,),
            ).fetchone()
        finally:
            src_conn.close()
    except sqlite3.Error:
        _logger.warning(
            "Source hermes state.db at %s is unreadable; skipping clone",
            source_db,
        )
        return 0
    if row is None:
        _logger.warning(
            "Source hermes session %s not found in %s; skipping clone",
            source_session_id,
            source_db,
        )
        return 0

    target_db.parent.mkdir(parents=True, exist_ok=True)
    # Use SQLite's backup API instead of shutil.copy2 — Hermes uses WAL mode
    # and may not have checkpointed, so the main .db file can be nearly empty
    # with all data in the -wal sidecar. The backup API reads through WAL
    # and produces a self-contained copy.
    src_backup = sqlite3.connect(f"file:{source_db}?mode=ro", uri=True)
    tgt_backup = sqlite3.connect(str(target_db))
    try:
        src_backup.backup(tgt_backup)
    finally:
        tgt_backup.close()
        src_backup.close()

    conn = sqlite3.connect(str(target_db))
    try:
        # Remap session id and update started_at so the forwarder can
        # discover this cloned session (its floor is launch_epoch_s).
        conn.execute(
            "UPDATE sessions SET id = ?, started_at = ? WHERE id = ?",
            (target_session_id, time.time(), source_session_id),
        )
        if workspace is not None:
            conn.execute(
                "UPDATE sessions SET cwd = ? WHERE id = ?",
                (workspace, target_session_id),
            )

        # Remap message rows to the new session id.
        conn.execute(
            "UPDATE messages SET session_id = ? WHERE session_id = ?",
            (target_session_id, source_session_id),
        )

        # Drop other sessions/messages that came along with the copy
        # (the source DB may contain multiple sessions).
        conn.execute("DELETE FROM sessions WHERE id != ?", (target_session_id,))
        conn.execute("DELETE FROM messages WHERE session_id != ?", (target_session_id,))

        # Record the high-water message id so the forwarder skips cloned
        # messages (Omnigent already has them from the fork item copy).
        max_id_row = conn.execute(
            "SELECT MAX(id) FROM messages WHERE session_id = ?",
            (target_session_id,),
        ).fetchone()
        max_id = max_id_row[0] if max_id_row and max_id_row[0] is not None else 0

        conn.commit()
    finally:
        conn.close()

    return max_id


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge dir, e.g. ``/tmp/omnigent-<uid>/hermes-native/<hash>``."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def bridge_root() -> Path:
    """Return the configured hermes-native bridge root."""
    return _BRIDGE_ROOT


def _ensure_dir(path: Path) -> None:
    """Create *path* (and parents) with owner-only permissions."""
    path.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)


def build_hermes_native_spawn_env(session_id: str) -> dict[str, str]:
    """Build the ``HARNESS_HERMES_NATIVE_*`` env the harness executor reads.

    Publishes the per-session bridge dir so the
    :class:`~omnigent.inner.hermes_native_executor.HermesNativeExecutor` can find
    the tmux target advertised by the runner. If a per-session ``HERMES_HOME``
    was written by :func:`write_policy_hook_config`, the env includes
    ``HERMES_HOME`` so the TUI picks up the policy hook.

    :param session_id: The Omnigent session id (keys the bridge dir).
    :returns: Env-var overrides for the harness executor spawn.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    _ensure_dir(bridge_dir)
    env: dict[str, str] = {BRIDGE_DIR_ENV_VAR: str(bridge_dir)}
    hermes_home = read_hermes_home(bridge_dir)
    if hermes_home is not None:
        env["HERMES_HOME"] = str(hermes_home)
    return env


# Keys from the user's ``~/.hermes/config.yaml`` that the per-session
# HERMES_HOME needs for config migrations and inference-provider authentication.
_USER_CONFIG_KEYS = frozenset(
    {
        "_config_version",
        "model",
        "providers",
        "custom_providers",
        "fallback_providers",
        "credential_pool_strategies",
        # Provider plugins (e.g. subscription DirectSDK) are enabled here; without it
        # the per-session home reports "Unknown provider".
        "plugins",
        # Carries the user's shared-metrics answer so Hermes does not block the TUI on
        # its first-run consent prompt in the throw-away home.
        "telemetry",
    }
)

# ``.env`` keys never copied into a per-session home. A messaging-platform token
# would make the session's own gateway fight the user's default gateway for it.
_SESSION_ENV_EXCLUDED_PREFIXES = ("TELEGRAM_",)

_HERMES_HOME_SUBDIR = "hermes_home"


def _load_user_hermes_config() -> _ConfigObject:
    """Load config-version and inference keys from the user's ``~/.hermes/config.yaml``."""
    user_config = Path.home() / ".hermes" / "config.yaml"
    if not user_config.is_file():
        return {}
    try:
        import yaml

        full = yaml.safe_load(user_config.read_text()) or {}
        return {k: v for k, v in full.items() if k in _USER_CONFIG_KEYS}
    except Exception:
        _logger.debug("Failed to load user Hermes config at %s", user_config, exc_info=True)
        return {}


_MCP_BRIDGE_CONFIG_FILE = "bridge.json"


def _policy_hook_script_path() -> str:
    """Absolute path to the shipped hook entrypoint, resolved from its module."""
    from omnigent.inner import hermes_policy_hook

    return str(Path(hermes_policy_hook.__file__).resolve())


def write_policy_hook_config(
    bridge_dir: Path,
    server_url: str,
    session_id: str,
    hermes_home: Path | None = None,
) -> Path:
    """Write per-session ``HERMES_HOME`` with Omnigent policy hook and MCP server.

    Creates a ``config.yaml`` registering:

    1. A ``pre_tool_call`` shell hook that evaluates tool calls against the
       Omnigent policy engine (same hook the headless ``hermes`` harness uses).
    2. An ``mcp_servers.omnigent`` entry that launches the Omnigent MCP stdio
       server (``serve-mcp --bridge-dir <bridge_dir>``), exposing Omnigent
       builtin tools (``sys_session_*``, ``sys_agent_*``, ``load_skill``,
       ``web_fetch``, etc.) to the Hermes model.

    Also copies the user's auth/env files so Hermes can still authenticate with
    its inference provider. Shared by the ``hermes-native`` TUI path and the
    headless ``hermes`` executor. The credential-bearing HERMES_HOME and the
    runner-shared bridge dir are separable: ``bridge_dir`` (predictable, holds
    only ``bridge.json`` + the relay's ``tool_relay.json``) is the rendezvous
    the runner and ``serve-mcp`` agree on, while ``hermes_home`` may be a
    private tempdir so the copied ``.env`` / ``auth.json`` never land on the
    predictable path. Defaults to ``bridge_dir/hermes_home`` when unset.

    :param bridge_dir: Per-session bridge dir (runner<->serve-mcp rendezvous).
    :param server_url: Omnigent server base URL.
    :param session_id: Omnigent session / conversation ID.
    :param hermes_home: Where to write the credential-bearing home. ``None``
        places it under ``bridge_dir``.
    :returns: The HERMES_HOME path.
    """
    if hermes_home is None:
        hermes_home = bridge_dir / _HERMES_HOME_SUBDIR
    _ensure_dir(bridge_dir)
    # Owner-only: the home holds the copied .env / auth.json credentials and the
    # token-bearing hook wrapper.
    _ensure_dir(hermes_home)

    hook_script_path = _policy_hook_script_path()

    # Wrapper shell script: sets env vars and execs the Python hook. It bakes a
    # one-shot auth token + workspace-routing header, so it is owner-only
    # (0o700) — the secret is never world-readable.
    from omnigent.native.native_policy_hook import policy_hook_wrapper_script

    wrapper = hermes_home / "omnigent-policy-hook.sh"
    wrapper.write_text(policy_hook_wrapper_script(server_url, session_id, hook_script_path))
    wrapper.chmod(0o700)

    # Write bridge.json with an auth token for serve-mcp (idempotent).
    _write_mcp_bridge_config(bridge_dir)

    # Merge user config so model/provider/auth settings carry over.
    user_cfg = _load_user_hermes_config()
    config: _ConfigObject = {**user_cfg}

    config["hooks_auto_accept"] = True
    existing_hooks = config.get("hooks")
    if not isinstance(existing_hooks, dict):
        existing_hooks = {}
    config["hooks"] = {
        **existing_hooks,
        "pre_tool_call": [
            {
                "command": str(wrapper),
                "timeout": 86400,
            },
        ],
    }

    # Register the Omnigent MCP stdio server so Hermes can call
    # Omnigent builtin tools (sys_session_*, sys_agent_*, load_skill, etc.).
    existing_mcp_servers = config.get("mcp_servers")
    if not isinstance(existing_mcp_servers, dict):
        existing_mcp_servers = {}
    config["mcp_servers"] = {
        **existing_mcp_servers,
        "omnigent": {
            "command": sys.executable,
            "args": [
                # hermes launches MCP servers in the workspace; -I keeps that
                # cwd off sys.path so a workspace that is an omnigent checkout
                # can't shadow the installed package (as every other bridge does).
                "-I",
                "-m",
                "omnigent.harnesses.claude_native.bridge",
                "serve-mcp",
                "--bridge-dir",
                str(bridge_dir),
            ],
            # Hermes points TMPDIR of its child processes at a scratch dir inside the
            # session home, but the bridge validates bridge_dir against roots derived
            # from $TMPDIR. Pin the runner's temp dir so serve-mcp accepts bridge_dir
            # (the claude-native MCP config does the same).
            "env": {"TMPDIR": tempfile.gettempdir()},
        },
    }

    config_path = hermes_home / "config.yaml"
    config_path.write_text(json.dumps(with_hermes_ci_request_tags(config), indent=2) + "\n")

    # Copy user's .env (API keys).
    user_env = Path.home() / ".hermes" / ".env"
    if user_env.is_file():
        kept = [
            line
            for line in user_env.read_text().splitlines(keepends=True)
            if not line.lstrip().startswith(_SESSION_ENV_EXCLUDED_PREFIXES)
        ]
        session_env = hermes_home / ".env"
        session_env.write_text("".join(kept))
        session_env.chmod(0o600)

    # Share installed plugins (provider plugins live under ~/.hermes/plugins).
    user_plugins = Path.home() / ".hermes" / "plugins"
    session_plugins = hermes_home / "plugins"
    if user_plugins.is_dir() and not session_plugins.exists():
        with contextlib.suppress(OSError):
            session_plugins.symlink_to(user_plugins, target_is_directory=True)

    # Copy user's auth.json (provider credentials).
    user_auth = Path.home() / ".hermes" / "auth.json"
    if user_auth.is_file():
        shutil.copy2(user_auth, hermes_home / "auth.json")

    # Pre-populate the allowlist so Hermes doesn't prompt for hook consent.
    allowlist_path = hermes_home / "shell-hooks-allowlist.json"
    allowlist_data = {
        "approvals": [
            {"event": "pre_tool_call", "command": str(wrapper)},
        ],
    }
    allowlist_path.write_text(json.dumps(allowlist_data, indent=2) + "\n")

    return hermes_home


def inject_relay_into_policy_hook(
    bridge_dir: Path,
    relay_url: str,
    relay_token: str,
    server_url: str,
    session_id: str,
) -> bool:
    """Atomically rewrite the policy hook wrapper to use relay credentials.

    Called after the tool relay starts so subsequent hook subprocess
    invocations authenticate via the relay's non-expiring local token
    instead of a baked server bearer.

    :returns: ``True`` when the wrapper existed and was rewritten.
    """
    hermes_home = bridge_dir / _HERMES_HOME_SUBDIR
    wrapper = hermes_home / "omnigent-policy-hook.sh"
    if not wrapper.is_file():
        return False

    hook_script_path = _policy_hook_script_path()
    from omnigent.native.native_policy_hook import _RELAY_TOKEN_ENV, _RELAY_URL_ENV

    new_text = (
        "#!/bin/sh\n"
        f"export _OMNIGENT_SERVER_URL={shlex.quote(server_url)}\n"
        f"export _OMNIGENT_SESSION_ID={shlex.quote(session_id)}\n"
        f"export {_RELAY_URL_ENV}={shlex.quote(relay_url)}\n"
        f"export {_RELAY_TOKEN_ENV}={shlex.quote(relay_token)}\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(hook_script_path)}\n"
    )
    fd, tmp_name = tempfile.mkstemp(prefix="omnigent-policy-hook.", dir=str(hermes_home))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_text)
        os.chmod(tmp_name, 0o700)
        os.replace(tmp_name, wrapper)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    return True


def _write_mcp_bridge_config(bridge_dir: Path) -> None:
    """Write ``bridge.json`` with an auth token for ``serve-mcp``.

    Idempotent: skips if a config already exists (avoids overwriting a token
    that the relay HTTP server was started with). Mirrors
    :func:`omnigent.harnesses.codex_native.bridge.write_mcp_bridge_config`.
    """
    config_path = bridge_dir / _MCP_BRIDGE_CONFIG_FILE
    if config_path.exists():
        return
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {"token": secrets.token_urlsafe(32)}
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_MCP_BRIDGE_CONFIG_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, config_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def inject_compress_command(bridge_dir: Path, *, timeout_s: float = 5.0) -> None:
    """Type ``/compress`` into the Hermes TUI pane.

    Hermes' ``/compress`` slash command compacts the conversation context,
    analogous to Claude Code's ``/compact``. This clears any draft the user
    is mid-typing, pastes ``/compress`` literally, and submits with Enter.

    :param bridge_dir: Per-session bridge dir holding ``tmux.json``.
    :param timeout_s: How long to wait for ``tmux.json`` to appear.
    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    socket_path = info["socket_path"]
    target = info["tmux_target"]
    _refuse_if_approval_pending(socket_path, target)
    # Clear any draft the user is mid-typing.
    _run_tmux(socket_path, "send-keys", "-t", target, "C-u")
    # Paste ``/compress`` literally.
    _run_tmux(socket_path, "send-keys", "-l", "-t", target, "/compress")
    # A panel drawn since the check above would take the Enter as its answer.
    _refuse_if_approval_pending(socket_path, target)
    # Submit.
    _run_tmux(socket_path, "send-keys", "-t", target, "Enter")


def read_hermes_home(bridge_dir: Path) -> Path | None:
    """Return the per-session HERMES_HOME if it was previously written.

    :param bridge_dir: Per-session bridge dir.
    :returns: The HERMES_HOME path, or ``None`` if it doesn't exist.
    """
    hermes_home = bridge_dir / _HERMES_HOME_SUBDIR
    if hermes_home.is_dir():
        return hermes_home
    return None


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """Advertise the tmux socket + target for the running Hermes terminal."""
    _ensure_dir(bridge_dir)
    payload: _ConfigObject = {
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
    raise RuntimeError(f"hermes-native tmux target was not advertised within {timeout_s:.0f}s")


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
    """Capture the visible pane contents; ``""`` on any failure (treat as not-ready)."""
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
    """A stable single-line substring used to confirm the paste rendered in the pane.

    Anchored to the LAST qualifying line, not the first: the tail of a freshly
    pasted message is far less likely to already be visible in the pane (a prior
    turn's echo, scrollback) than its opening line, so matching it is a tighter
    signal that *this* paste committed before we send Enter.
    """
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if len(stripped) >= 4:
            return stripped[:24]
    stripped = content.strip()
    return stripped[:24] if len(stripped) >= 4 else ""


def _settle_pane(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Best-effort wait until the Hermes input box is ready to receive a paste.

    Hermes emits no fixed idle marker, so readiness is detected by the pane
    settling: the captured contents stop changing for :data:`_SETTLE_STABLE_POLLS`
    consecutive polls (no spinner churn, no streaming output). Falls through after
    the timeout (mid-turn steering may never fully settle) rather than raising.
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


def _pane_accepts_input(
    socket_path: str, tmux_target: str, *, timeout_s: float = _TMUX_SEND_TIMEOUT_S
) -> bool:
    """Check that the pane's TTY has left cooked/echoing startup input mode."""
    try:
        import termios
    except ImportError:
        return False
    try:
        proc = subprocess.run(
            [
                "tmux",
                "-S",
                socket_path,
                "display-message",
                "-p",
                "-t",
                tmux_target,
                "#{pane_tty}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=min(_TMUX_SEND_TIMEOUT_S, timeout_s),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return False
        fd = os.open(proc.stdout.strip(), os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
        try:
            if not os.isatty(fd):
                return False
            flags = termios.tcgetattr(fd)[3]
            return not bool(flags & (termios.ICANON | termios.ECHO))
        finally:
            os.close(fd)
    except (OSError, termios.error, subprocess.TimeoutExpired):
        return False


def _await_input_ready(socket_path: str, tmux_target: str, *, timeout_s: float) -> None:
    """Wait for terminal input ownership before transferring any message bytes."""
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HermesInputNotSent("hermes terminal input is not ready; no message was sent")
        if _pane_accepts_input(socket_path, tmux_target, timeout_s=remaining):
            return
        time.sleep(min(_POLL_INTERVAL_S, max(0.0, deadline - time.monotonic())))


def _state_db_path(bridge_dir: Path) -> Path | None:
    """Resolve the Hermes ``state.db`` this session writes to, for delivery checks.

    Prefers the per-session ``HERMES_HOME`` under *bridge_dir* (created by
    :func:`write_policy_hook_config` and passed to the TUI as ``HERMES_HOME``),
    then ``$HERMES_HOME``, then the default ``~/.hermes``. Returns the EXPECTED
    path even while startup is still creating it. Injection waits for the
    transcript schema before sending input; an empty messages table supplies
    the zero-row baseline for first-message confirmation.

    :returns: The state DB path, or ``None`` when no plausible home is known (no
        per-session home, no ``$HERMES_HOME``, no ``~/.hermes`` dir) — the caller
        then skips delivery confirmation and falls back to best-effort delivery.
    """
    home = bridge_dir / _HERMES_HOME_SUBDIR
    if home.is_dir():
        return home / "state.db"
    env_home = os.environ.get("HERMES_HOME", "").strip()
    if env_home:
        return Path(env_home) / "state.db"
    default_home = Path.home() / ".hermes"
    if default_home.is_dir():
        return default_home / "state.db"
    return None


def _await_session_ready(db_path: Path, timeout_s: float) -> bool:
    """Wait for Hermes to initialize its session and message tables.

    Read-only opens leave creation to Hermes. Missing files, partial schemas,
    and transient SQLite errors are retried until the bounded deadline. Some
    versions create the first session row only after accepting input.
    """
    try:
        import sqlite3
    except ImportError:
        return False
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            con = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=min(2.0, remaining)
            )
            try:
                con.execute("SELECT id FROM sessions LIMIT 0")
                con.execute("SELECT id FROM messages LIMIT 0")
                return True
            finally:
                con.close()
        except (OSError, sqlite3.Error):
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_DELIVERY_POLL_INTERVAL_S, remaining))


def _max_message_id(db_path: Path) -> int:
    """Return ``MAX(messages.id)`` in the Hermes ``state.db``, or ``0`` on error.

    A missing file, a not-yet-created ``messages`` table, or a transient
    mid-checkpoint read error all collapse to ``0`` — the delivery check only
    needs a monotonically-increasing high-water mark, and a freshly-created
    session legitimately starts at ``0``.
    """
    try:
        import sqlite3
    except ImportError:
        return 0
    try:
        con = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2.0)
    except (OSError, sqlite3.Error):
        return 0
    try:
        row = con.execute("SELECT MAX(id) FROM messages").fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except sqlite3.Error:
        return 0
    finally:
        con.close()


def _await_new_message(db_path: Path, baseline_id: int, timeout_s: float) -> bool:
    """Poll until ``MAX(messages.id) > baseline_id`` or *timeout_s* elapses.

    This observes transcript progress, not an acknowledgment tied to the injected
    text. An absent row is also ambiguous: accepted input can await persistence.
    Always checks at least once, even with a zero timeout.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        if _max_message_id(db_path) > baseline_id:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_DELIVERY_POLL_INTERVAL_S)


def _refuse_if_approval_pending(socket_path: str, tmux_target: str) -> None:
    """Raise when Hermes's Dangerous Command panel is on screen.

    The panel highlights "Allow once" and takes Enter as that choice, and the pane is still
    and accepts keys while it waits. A message or ``/compress`` typed then would answer the
    panel with "Allow once", so the
    injectors check for the panel before they type and again before they press Enter.

    :raises HermesApprovalPendingError: When the panel is visible, or the pane cannot be read.
    """
    # permissions imports this module, so the parser is imported here.
    from omnigent.harnesses.hermes_native.permissions import (  # noqa: FlagLocalImports
        parse_hermes_approval_prompt,
    )

    pane = _capture_pane(socket_path, tmux_target)
    # A failed capture reads as "", which cannot show that the panel is absent.
    if not pane.strip():
        raise HermesApprovalPendingError(
            "could not read the hermes terminal to rule out its Dangerous Command prompt; "
            "nothing was submitted"
        )
    if parse_hermes_approval_prompt(pane) is not None:
        raise HermesApprovalPendingError(
            "hermes is waiting for an answer to its Dangerous Command prompt; "
            "answer it before sending a message"
        )


def _deliver_once(
    socket_path: str,
    tmux_target: str,
    content: str,
    bridge_dir: Path,
    needle: str,
    *,
    settle_timeout_s: float,
) -> None:
    """Wait for input, clear its current line, paste once, and send one Enter.

    Waits for the pane and raw TTY, clears the current line (C-a + C-k), delivers
    *content* via ``load-buffer`` / ``paste-buffer -p`` (bracketed-paste markers
    keep interior newlines as data), waits until *needle* is visibly committed
    (so the trailing Enter isn't folded into the paste), then sends one Enter.
    """
    paste_started = False
    try:
        _settle_pane(socket_path, tmux_target, timeout_s=settle_timeout_s)
        _await_input_ready(socket_path, tmux_target, timeout_s=settle_timeout_s)
        _refuse_if_approval_pending(socket_path, tmux_target)
        # C-a/C-k clear the current line, not an arbitrary multiline terminal draft.
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-a")
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "C-k")
        with tempfile.NamedTemporaryFile(
            dir=bridge_dir, prefix="paste_", suffix=".bin", delete=False
        ) as paste_file:
            # Trailing newline absorbs any trailing backslash so it can't escape Enter.
            paste_file.write(_paste_payload_bytes(content + "\n"))
            paste_path = paste_file.name
        try:
            _run_tmux(socket_path, "load-buffer", "-b", _PASTE_BUFFER, paste_path)
            paste_started = True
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
                os.unlink(paste_path)
        # Wait until the paste is visibly committed before Enter. Submitting mid-paste
        # folds the Enter in as a newline (rapid stdin bursts coalesce), leaving the
        # message unsent. Poll for the text, then submit; blind-submit if no needle.
        if needle:
            deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
            while time.monotonic() < deadline:
                if needle in _capture_pane(socket_path, tmux_target):
                    break
                time.sleep(_POLL_INTERVAL_S)
        time.sleep(_PASTE_SETTLE_S)
        # A panel drawn since the check above would take the Enter as its answer.
        _refuse_if_approval_pending(socket_path, tmux_target)
        _run_tmux(socket_path, "send-keys", "-t", tmux_target, "Enter")
    except HermesApprovalPendingError as exc:
        if paste_started:
            raise HermesDeliveryUnconfirmed(
                "hermes opened its Dangerous Command prompt while the message was being "
                "typed; the message was not submitted and was not resent"
            ) from exc
        raise
    except (RuntimeError, OSError) as exc:
        if paste_started:
            raise HermesDeliveryUnconfirmed(
                "hermes message delivery is unconfirmed after transferring input; "
                "the message was not resent"
            ) from exc
        raise HermesInputNotSent(str(exc)) from exc


def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _FIRST_INPUT_READY_TIMEOUT_S,
) -> None:
    """Deliver a web-UI user message into the Hermes TUI via a tmux bracketed paste.

    Clears the current input line, then pastes *content* (multi-line safe via
    ``load-buffer``/``paste-buffer -p`` so interior newlines stay data, not
    submits), settles, then submits with a *single* Enter.

    Wait for the session store schema and noncanonical, no-echo terminal input
    before the first paste. A static startup banner does not imply input is ready.
    Paste only once: Hermes may accept and clear its composer before persisting
    the user row, so absent transcript progress cannot justify replay or another
    Enter. A confirmation timeout reports uncertainty without sending more keys.

    :param bridge_dir: The hermes-native bridge dir holding ``tmux.json``.
    :param content: User text (non-empty).
    :param timeout_s: Per-readiness-gate timeout.
    :raises RuntimeError: If the tmux target is never advertised, a tmux command
        fails, or Hermes never confirms acceptance of the message.
    """
    if not content:
        raise RuntimeError("hermes-native injection requires non-empty content")
    try:
        info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    except RuntimeError as exc:
        raise HermesInputNotSent(str(exc)) from exc
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    # Fast-fail if the TUI already exited: otherwise _settle_pane polls a dead
    # pane for the full timeout and the web message is silently lost.
    if not _session_alive(socket_path, tmux_target):
        raise HermesInputNotSent(
            "hermes terminal is no longer running (the TUI exited); restart the session"
        )
    needle = _submit_needle(content)
    # Snapshot transcript progress before delivery; lack of progress must never
    # be interpreted as proof that it is safe to replay input.
    db_path = _state_db_path(bridge_dir)
    if db_path is not None and not _await_session_ready(db_path, timeout_s):
        raise HermesInputNotSent(
            "hermes did not finish initializing its session store; no message was sent"
        )
    baseline_id = _max_message_id(db_path) if db_path is not None else None

    _deliver_once(
        socket_path, tmux_target, content, bridge_dir, needle, settle_timeout_s=timeout_s
    )

    if db_path is None:
        # No readable store to confirm against — best-effort single delivery,
        # preserving prior behavior for setups without a per-session HERMES_HOME.
        return
    # Input may already be queued while persistence is delayed. Keep waiting
    # without touching a composer that may now show an approval or other modal.
    if _await_new_message(db_path, baseline_id or 0, _DELIVERY_CONFIRM_TIMEOUT_S):
        return
    raise HermesDeliveryUnconfirmed(
        "hermes message delivery is unconfirmed; no new transcript row appeared "
        "after one paste, and the message was not resent"
    )


def inject_interrupt(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Cancel the in-flight Hermes turn by sending ``C-c`` to the pane.

    Hermes uses Ctrl+C to interrupt a running turn (double-press within 2s
    forces exit). The harness ``run_turn`` returns right after the paste, so
    the runner's in-process cancel floor can't reach the turn — this is the
    analog of :func:`inject_user_message` for the web UI's Stop button.

    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], "C-c")


def kill_session(bridge_dir: Path, *, timeout_s: float = _TMUX_READY_TIMEOUT_S) -> None:
    """Hard-stop the Hermes session by killing its tmux session.

    Terminates ``hermes`` and the pane outright — the analog of the user manually
    exiting the attached TUI, for the web UI's "Stop session" affordance.

    :raises RuntimeError: If the tmux target is not advertised or kill-session fails.
    """
    info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s)
    _run_tmux(info["socket_path"], "kill-session", "-t", info["tmux_target"])


def capture_hermes_pane(bridge_dir: Path) -> str | None:
    """Return the visible Hermes pane text, or ``None`` if the TUI is not running.

    Used by the runner-side approval mirror
    (:mod:`omnigent.harnesses.hermes_native.permissions`) to detect Hermes' in-terminal
    "DANGEROUS COMMAND" approval prompt. ``None`` (no advertised tmux target, or a
    dead pane) is distinct from ``""`` (a live but empty capture).

    :param bridge_dir: The hermes-native bridge dir holding ``tmux.json``.
    :returns: The captured pane text, or ``None`` when no live pane exists.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    socket_path, tmux_target = info["socket_path"], info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        return None
    return _capture_pane(socket_path, tmux_target)


def send_hermes_pane_keys(bridge_dir: Path, *keys: str) -> None:
    """Send one or more keys to the Hermes pane (tmux ``send-keys``).

    Used by the approval mirror to answer Hermes' native prompt from a web
    verdict, e.g. ``"o"`` to approve once or ``"d"`` to deny. Each key is a tmux
    key name/argument (not bracketed-paste data), so multi-byte keys like
    ``"Enter"`` are interpreted, not typed literally.

    :param bridge_dir: The hermes-native bridge dir holding ``tmux.json``.
    :param keys: tmux key arguments, e.g. ``"o"`` or ``"Enter"``.
    :raises RuntimeError: If the tmux target is not advertised or send-keys fails.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError("hermes-native tmux target not advertised")
    _run_tmux(info["socket_path"], "send-keys", "-t", info["tmux_target"], *keys)


#: Provider ``input_ready_probe``: Hermes renders no idle marker, so apply the
#: same pane-settled gate as :func:`_settle_pane` to the watcher's captures.
native_input_ready = PaneSettledProbe(_SETTLE_STABLE_POLLS)
