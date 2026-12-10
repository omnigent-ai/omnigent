"""Bridge utilities for native Pi TUI sessions."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import itertools
import json
import os
import tempfile
import time
import uuid
from collections.abc import Mapping
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.native import native_bridge_common
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.inner.terminal import TerminalInstance

# Per-process tiebreaker for inbox ordering. The extension delivers inbox
# files in lexicographic filename order, so a high-resolution timestamp alone
# can still tie when two payloads are queued within the same nanosecond; the
# counter disambiguates them in enqueue order.
_ENQUEUE_SEQUENCE = itertools.count()

PI_NATIVE_BRIDGE_DIR_ENV_VAR = "HARNESS_PI_NATIVE_BRIDGE_DIR"
PI_NATIVE_REQUEST_SESSION_ID_ENV_VAR = "HARNESS_PI_NATIVE_REQUEST_SESSION_ID"
PI_NATIVE_CONFIG_ENV_VAR = "OMNIGENT_PI_NATIVE_CONFIG"

#: Env var naming credential variables to strip from the Pi terminal
#: (comma-separated). Pi activates a built-in provider's whole catalog on the
#: mere presence of its credential (any value); managed deployments that export
#: dummy tokens for other harnesses (e.g. ``ANTHROPIC_AUTH_TOKEN`` for
#: claude-code against a gateway) would otherwise see Pi's picker flooded with
#: built-in entries that bypass the managed provider. Pi's own auth rides the
#: managed models.json ``apiKey``, so it needs no credential env. Operator-
#: declared (not a code constant) because the deployment knows which credential
#: vars it projects; unset means no scrubbing.
PI_NATIVE_ENV_UNSET_ENV_VAR = "OMNIGENT_PI_ENV_UNSET"


def pi_native_env_unset(environ: Mapping[str, str]) -> list[str]:
    """Parse the Pi terminal credential-env denylist.

    :param environ: The environment mapping to read
        :data:`PI_NATIVE_ENV_UNSET_ENV_VAR` from (``os.environ`` at call sites,
        a dict in tests).
    :returns: Sorted, deduplicated variable names to pop from the Pi terminal
        env; empty when the var is unset or blank.
    """
    raw = environ.get(PI_NATIVE_ENV_UNSET_ENV_VAR, "")
    return sorted({name.strip() for name in raw.split(",") if name.strip()})


_BRIDGE_ROOT = native_bridge_common.native_bridge_data_dir() / "pi-native"
_CONFIG_FILE = "config.json"
_EXTENSION_FILE = "omnigent_pi_native_extension.js"
_EXTENSION_PACKAGE = "omnigent.resources.pi_native"
_INBOX_DIR = "inbox"
# Written by the extension once ``session_start`` has armed the inbox poller.
_INPUT_READY_FILE = "input_ready"
# Written by the extension after an acknowledged ``model_change`` resolves.
_ACK_DIR = "acks"
_SESSIONS_DIR = "sessions"
_ORPHAN_RETENTION_SECONDS = 7 * 24 * 60 * 60


def bridge_root() -> Path:
    """Return the root directory used for native Pi bridge files."""
    return _BRIDGE_ROOT


def bridge_dir_for_session_id(session_id: str) -> Path:
    """
    Return the bridge directory for a native Pi session.

    :param session_id: Omnigent conversation id, e.g. ``"conv_abc123"``.
    :returns: Absolute bridge directory under ``~/.omnigent/pi-native``.
    """
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def prepare_bridge_dir(session_id: str) -> Path:
    """
    Create the bridge directory and inbox for *session_id*.

    :param session_id: Omnigent conversation id.
    :returns: Prepared bridge directory.
    """
    bridge_dir = bridge_dir_for_session_id(session_id)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bridge_dir, 0o700)
        (bridge_dir / _INBOX_DIR).mkdir(mode=0o700, exist_ok=True)
        (bridge_dir / _ACK_DIR).mkdir(mode=0o700, exist_ok=True)
        (bridge_dir / _SESSIONS_DIR).mkdir(mode=0o700, exist_ok=True)
        # Owner-pid marker for the periodic dead-owner prune; refreshed every
        # turn so it always names the current runner. See native_bridge_common.
        native_bridge_common.write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs() -> int:
    """
    Remove Pi bridges inactive for seven days whose owner is provably dead.

    Runner death is a normal resume boundary. Keep the native session JSONL
    through restarts so Pi retains provider usage and compaction history.
    Explicit session deletion still removes the bridge immediately.

    :returns: The number of orphaned bridge dirs removed.
    """
    return native_bridge_common.prune_orphaned_dirs(
        bridge_root(), should_prune=_pi_orphan_retention_expired
    )


def _pi_orphan_retention_expired(bridge_dir: Path) -> bool:
    """Keep recent bridge preparations or native session writes; retain on I/O errors."""
    cutoff = time.time() - _ORPHAN_RETENTION_SECONDS
    try:
        marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
        try:
            if marker.stat().st_mtime > cutoff:
                return False
        except FileNotFoundError:
            # An unmarked directory may be unrelated state under this root.
            if not ((bridge_dir / _CONFIG_FILE).exists() or (bridge_dir / _SESSIONS_DIR).exists()):
                return False
            if bridge_dir.stat().st_mtime > cutoff or any(
                child.lstat().st_mtime > cutoff for child in bridge_dir.iterdir()
            ):
                return False
        sessions = bridge_dir / _SESSIONS_DIR
        try:
            session_files = list(sessions.iterdir())
        except FileNotFoundError:
            return True
        return all(
            entry.stat().st_mtime <= cutoff for entry in session_files if entry.suffix == ".jsonl"
        )
    except OSError:
        return False


def clear_inbox(bridge_dir: Path) -> None:
    """
    Drop leftover inbox payloads from a previous Pi process.

    A freshly launched Pi process has an empty in-memory dedup set, so any
    payload a prior process left undelivered would replay into it. Call on
    terminal (re)launch — mirroring codex-native's ``clear_bridge_state``.
    Best-effort: a concurrent drain removing a file first is benign.

    :param bridge_dir: The session's prepared bridge directory.
    :returns: None.
    """
    inbox = bridge_dir / _INBOX_DIR
    if not inbox.is_dir():
        return
    for entry in inbox.iterdir():
        if entry.is_file():
            with contextlib.suppress(OSError):
                entry.unlink()


def build_pi_native_spawn_env(conversation_id: str) -> dict[str, str]:
    """
    Build spawn env for the ``pi-native`` harness process.

    :param conversation_id: Omnigent conversation id.
    :returns: Environment variables needed by the Pi-native harness executor.
    """
    return {
        PI_NATIVE_BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_session_id(conversation_id)),
        PI_NATIVE_REQUEST_SESSION_ID_ENV_VAR: conversation_id,
    }


def pi_session_dir(bridge_dir: Path) -> Path:
    """
    Return the Pi session directory under *bridge_dir*.

    :param bridge_dir: Prepared Pi bridge directory.
    :returns: Directory passed to ``pi --session-dir``.
    """
    path = bridge_dir / _SESSIONS_DIR
    path.mkdir(mode=0o700, exist_ok=True)
    return path


def extension_path(bridge_dir: Path) -> Path:
    """Return the generated Pi extension path for *bridge_dir*."""
    return bridge_dir / _EXTENSION_FILE


def config_path(bridge_dir: Path) -> Path:
    """Return the generated Pi extension config path for *bridge_dir*."""
    return bridge_dir / _CONFIG_FILE


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: the extension is polling its inbox.

    :param session_id: Omnigent conversation id (unused; the marker lives in
        the terminal's own bridge directory).
    :param instance: The live Pi terminal; its extension config env var
        locates the bridge directory.
    :returns: Whether this launch's extension wrote the input-ready marker.
    """
    del session_id
    config = instance.env.get(PI_NATIVE_CONFIG_ENV_VAR)
    return bool(config) and (Path(config).parent / _INPUT_READY_FILE).is_file()


def enqueue_user_message(bridge_dir: Path, content: str) -> str:
    """
    Queue a web-originated user message for the resident Pi extension.

    The extension polls ``inbox/*.json`` and deletes each file after
    handing it to ``pi.sendUserMessage``. Writing through a temporary file
    plus atomic rename keeps the poller from reading partial JSON.

    :param bridge_dir: Native Pi bridge directory.
    :param content: Plain text user message.
    :returns: Opaque message id.
    """
    message_id = f"msg_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": message_id,
        "type": "user_message",
        "content": content,
        "created_at": time.time(),
    }
    _enqueue_payload(bridge_dir, message_id, payload)
    return message_id


def enqueue_interrupt(bridge_dir: Path) -> str:
    """
    Queue a UI-originated interrupt for the resident Pi extension.

    Pi-native turns run inside the already-open TUI process, so the runner
    cannot cancel them by cancelling its short-lived harness task. The
    extension consumes this inbox payload and calls Pi's active
    ``ExtensionContext.abort()``.

    :param bridge_dir: Native Pi bridge directory.
    :returns: Opaque interrupt id.
    """
    interrupt_id = f"interrupt_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": interrupt_id,
        "type": "interrupt",
        "created_at": time.time(),
    }
    _enqueue_payload(bridge_dir, interrupt_id, payload)
    return interrupt_id


def enqueue_compact(bridge_dir: Path, custom_instructions: str | None = None) -> str:
    """
    Queue a UI-originated ``/compact`` for the resident Pi extension.

    Pi owns its own context window inside the already-open TUI process, so
    explicit compaction must run there rather than as AP-side compaction
    (which would only summarise the transcript mirror and desync the two
    context windows). Mirrors :func:`enqueue_interrupt`: the extension
    consumes this inbox payload in the Pi process and calls Pi's active
    ``ExtensionContext.compact()`` (see ``docs/compaction.md`` / ``ctx.compact``
    in the pi-coding-agent extension API), which summarises older context and
    appends a ``CompactionEntry`` to the Pi session.

    :param bridge_dir: Native Pi bridge directory.
    :param custom_instructions: Optional text passed to Pi's
        ``compact({customInstructions})`` to focus the summary. Empty/blank
        values are dropped so the extension uses Pi's default summarisation.
    :returns: Opaque compact id.
    """
    compact_id = f"compact_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": compact_id,
        "type": "compact",
        "created_at": time.time(),
    }
    if isinstance(custom_instructions, str) and custom_instructions.strip():
        payload["custom_instructions"] = custom_instructions
    _enqueue_payload(bridge_dir, compact_id, payload)
    return compact_id


def enqueue_thinking_level_change(bridge_dir: Path, level: str) -> str:
    """Queue a UI-originated thinking-level switch for the resident Pi extension.

    The extension consumes this inbox payload and calls Pi's
    ``setThinkingLevel``, taking effect immediately without a restart.

    :param bridge_dir: Native Pi bridge directory.
    :param level: Pi thinking level, e.g. ``"high"`` or ``"off"``. Must be in
        Pi vocabulary — translate canonical ``"none"`` to ``"off"`` and
        ``"ultra"`` to ``"max"`` before calling.
    :returns: Opaque change id.
    """
    change_id = f"thinking_level_change_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": change_id,
        "type": "thinking_level_change",
        "thinkingLevel": level,
        "created_at": time.time(),
    }
    _enqueue_payload(bridge_dir, change_id, payload)
    return change_id


def enqueue_model_change(
    bridge_dir: Path,
    model: str,
    *,
    thinking_level: str | None = None,
    wait_for_ack: bool = False,
) -> str:
    """
    Queue a UI-originated model switch for the resident Pi extension.

    Pi owns the active model inside the already-open TUI process, so a
    web-picked model must be applied there rather than at the next spawn's
    ``--model`` arg (which would only take effect on relaunch). Mirrors
    :func:`enqueue_compact`: the extension consumes this inbox payload in the
    Pi process, resolves *model* against ``ctx.modelRegistry`` and calls Pi's
    ``setModel`` — taking effect immediately, no ``/reload`` required.

    :param bridge_dir: Native Pi bridge directory.
    :param model: Model id to switch to, e.g.
        ``"databricks-claude-sonnet-4-6"``.
    :param thinking_level: Explicit session effort to apply after the model switch.
    :param wait_for_ack: Ask the resident extension to write an acknowledgement
        after Pi has accepted or rejected the model. Used during startup replay;
        ordinary mid-session changes remain fire-and-forget.
    :returns: Opaque model-change id.
    """
    model_change_id = f"model_change_{uuid.uuid4().hex}"
    payload: _JsonObject = {
        "id": model_change_id,
        "type": "model_change",
        "model": model,
        "created_at": time.time(),
    }
    if thinking_level is not None:
        payload["thinkingLevel"] = thinking_level
    if wait_for_ack:
        payload["ack_id"] = model_change_id
    _enqueue_payload(bridge_dir, model_change_id, payload)
    return model_change_id


async def wait_for_model_change_ack(
    bridge_dir: Path,
    change_id: str,
    *,
    timeout: float = 15.0,
) -> bool:
    """Wait for Pi to accept or reject an acknowledged model change.

    The extension writes the acknowledgement only after ``setModel`` resolves,
    so a successful return proves the new Pi process actually applied the
    persisted web selection rather than merely consuming the inbox file.

    :returns: ``True`` when Pi accepted the model; ``False`` on rejection,
        timeout, malformed acknowledgement, or bridge I/O failure.
    """
    ack_path = bridge_dir / _ACK_DIR / f"{change_id}.json"
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        try:
            payload = json.loads(await asyncio.to_thread(ack_path.read_text, encoding="utf-8"))
            if isinstance(payload, dict) and payload.get("id") == change_id:
                with contextlib.suppress(FileNotFoundError):
                    ack_path.unlink()
                return payload.get("ok") is True
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            return False
        await asyncio.sleep(0.1)
    return False


def _enqueue_payload(bridge_dir: Path, item_id: str, payload: _JsonObject) -> None:
    inbox = bridge_dir / _INBOX_DIR
    inbox.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Order-preserving filename. The extension polls ``inbox/*.json`` and
    # delivers them in lexicographic order, but ``item_id`` is a random uuid
    # with no time ordering — and an ``interrupt_`` id sorts before a ``msg_``
    # id regardless of which was queued first. Prefix with a zero-padded
    # nanosecond timestamp plus a per-process counter so the on-disk sort
    # matches enqueue order. The payload's ``id`` (used by the extension for
    # dedup) stays ``item_id``; only the filename carries the ordinal.
    ordinal = f"{time.time_ns():020d}_{next(_ENQUEUE_SEQUENCE):08d}"
    file_stem = f"{ordinal}_{item_id}"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{file_stem}.", suffix=".tmp", dir=str(inbox))
    final_path = inbox / f"{file_stem}.json"
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, final_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def write_extension_files(
    bridge_dir: Path,
    *,
    session_id: str,
    server_url: str,
    conversation_url: str,
    auth_headers: dict[str, str] | None = None,
    tools: list[_JsonObject] | None = None,
    usage_baseline: dict[str, int | float] | None = None,
) -> tuple[Path, Path]:
    """
    Write the Pi extension and config used by a native Pi terminal.

    :param bridge_dir: Prepared bridge directory.
    :param session_id: Omnigent conversation id.
    :param server_url: Omnigent server base URL.
    :param conversation_url: Human-facing web conversation URL.
    :param auth_headers: HTTP headers the extension should use when posting
        terminal-originated events back to Omnigent.
    :param tools: Flat Omnigent tool schemas
        (``[{"name", "description", "parameters"}]``) the extension should
        register via ``pi.registerTool``. Each tool's ``execute`` round-trips
        the call through ``POST /v1/sessions/{id}/mcp`` (the same MCP proxy the
        runner uses), so the Pi agent can invoke Omnigent ``sys_*`` tools with
        centralized server-side policy enforcement. ``None``/empty registers no
        tools (Pi falls back to its own built-in tool surface only).
    :param usage_baseline: Server-recorded own-session cumulative usage,
        excluding child sessions; ``None`` retains local-only restoration.
    :returns: ``(extension_path, config_path)``.
    """
    from omnigent.native.native_policy_hook import _EVALUATE_POLICY_RETRY_BUDGET_S

    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: _JsonObject = {
        "policyRetryBudgetMs": int(_EVALUATE_POLICY_RETRY_BUDGET_S * 1000),
        "sessionId": session_id,
        "serverUrl": server_url.rstrip("/"),
        "conversationUrl": conversation_url,
        "bridgeDir": str(bridge_dir),
        "inboxDir": str(bridge_dir / _INBOX_DIR),
        "authHeaders": auth_headers or {},
        "tools": tools or [],
    }
    if usage_baseline is not None:
        payload["usageBaseline"] = usage_baseline
    # A marker left by a previous Pi process would report this launch ready early.
    (bridge_dir / _INPUT_READY_FILE).unlink(missing_ok=True)
    _atomic_json(config_path(bridge_dir), payload)
    _atomic_text(extension_path(bridge_dir), _extension_source())
    return extension_path(bridge_dir), config_path(bridge_dir)


def write_agent_instructions(bridge_dir: Path, instructions: str | None) -> Path | None:
    """Atomically replace owner-only startup instructions, or remove stale text."""
    path = bridge_dir / "agent_instructions.md"
    if instructions is None:
        path.unlink(missing_ok=True)
        return None
    _atomic_text(path, instructions)
    return path


def refresh_config_auth_headers(bridge_dir: Path, auth_headers: dict[str, str]) -> bool:
    """
    Merge fresh headers into the ``authHeaders`` of an existing extension config.

    The bearer baked into ``config.json`` at launch dies with the ~1h
    Databricks OAuth lifetime. The resident extension re-reads the config on
    every outbound request (``freshAuthHeaders``), so refreshing this one key
    — e.g. at the start of each turn — keeps its ``/policies/evaluate`` and
    ``/mcp`` POSTs authenticated instead of failing closed mid-session.
    Best-effort and behavior-preserving: it touches only ``authHeaders``,
    leaving ``serverUrl`` / ``tools`` / etc. intact.

    Headers are **merged** (fresh values win on collision) rather than replaced,
    so launch-written headers such as ``X-Omnigent-Runner-Tunnel-Token`` — set
    when the binding token was available in the runner-main process env and
    needed for guest-on-shared-host self-access — survive every bearer rotation.

    :param bridge_dir: Native Pi bridge directory.
    :param auth_headers: Fresh outbound auth headers to merge in, e.g.
        ``{"Authorization": "Bearer <token>"}``.
    :returns: ``True`` when the config was rewritten; ``False`` when
        *auth_headers* is empty (local/unauthenticated), the config is
        missing/unreadable, or the merged result is unchanged.
    """
    if not auth_headers:
        return False
    path = config_path(bridge_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    existing = payload.get("authHeaders") or {}
    # Header names are case-insensitive: a fresh "User-Agent" replaces a stored "user-agent".
    fresh_names = {name.lower() for name in auth_headers}
    merged = {key: value for key, value in existing.items() if key.lower() not in fresh_names}
    merged.update(auth_headers)
    if merged == existing:
        return False
    payload["authHeaders"] = merged
    _atomic_json(path, payload)
    return True


def inject_relay_into_config(bridge_dir: Path, relay_url: str, relay_token: str) -> bool:
    """Write ``relayUrl`` and ``relayToken`` into ``config.json``.

    The pi extension reads these on every policy POST via ``relayCredentials()``
    and routes to the relay instead of the server — eliminating server bearer
    expiry for policy evaluation.

    :returns: ``True`` when the config was updated.
    """
    path = config_path(bridge_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("relayUrl") == relay_url and payload.get("relayToken") == relay_token:
        return False
    payload["relayUrl"] = relay_url
    payload["relayToken"] = relay_token
    _atomic_json(path, payload)
    return True


def _extension_source() -> str:
    """
    Return the packaged Pi extension source.

    Keeping the JavaScript in a resource file makes the extension lintable and
    reviewable without embedding JS syntax in a Python raw string.
    """
    resource = files(_EXTENSION_PACKAGE).joinpath(_EXTENSION_FILE)
    return resource.read_text(encoding="utf-8")


def _atomic_json(path: Path, payload: _JsonObject) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _atomic_text(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
