"""Bridge state for native Antigravity TUI sessions."""

from __future__ import annotations

import contextlib
import fnmatch
import hashlib
import json
import logging
import os
import re
import secrets
import shlex
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from filelock import FileLock, Timeout

from omnigent.harnesses.antigravity_native.rpc import _RPC_CALL_TIMEOUT_S
from omnigent.install_ledger import atomic_write_json
from omnigent.native import native_bridge_common
from omnigent.native.unprompted_tools import FRAMEWORK_APPROVED_OMNIGENT_TOOLS
from omnigent.process_logging import DATA_DIR_ENV_VAR

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from omnigent.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY = "omnigent.antigravity_native.bridge_id"
ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR = "HARNESS_ANTIGRAVITY_NATIVE_BRIDGE_DIR"
ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR = "HARNESS_ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID"

_STATE_FILE = "state.json"
_TURN_COMPLETION_FILE = "turn_completion.json"
_INTERRUPT_CONFIRMATION_FILE = "interrupt_confirmation.json"
_INTERRUPT_PENDING_FILE = "interrupt_pending.json"
# Advertises the runner-owned tmux pane (socket + target) hosting agy, so the
# executor can deliver a FIRST web turn into the idle agy TUI via send-keys (see
# the tmux/TUI section at the end of this module). Written by the runner after
# the agy terminal launches; read by the executor's first-turn bootstrap.
_TMUX_FILE = "tmux.json"
_LAUNCH_ID_FILE = "launch.json"
_BRIDGE_ROOT = native_bridge_common.native_bridge_data_dir() / "antigravity-native"
_ORPHAN_RETENTION_SECONDS = 7 * 24 * 60 * 60

# Prefix of the launcher-minted placeholder conversation id (see
# ``antigravity_native._mint_agy_conversation_id``). agy mints its own real
# UUID, so the placeholder only seeds bridge state until the forwarder discovers
# and overwrites it; consumers (e.g. the executor) must treat a placeholder id as
# "not ready yet" rather than resolving an RPC against it.
AGY_PLACEHOLDER_CONVERSATION_PREFIX = "agy_conv_"


def is_placeholder_conversation_id(conversation_id: str) -> bool:
    """Return whether *conversation_id* is the launcher placeholder, not agy's real id.

    :param conversation_id: A bridge-state conversation id.
    :returns: ``True`` when it is an ``agy_conv_*`` placeholder (the forwarder has
        not yet discovered agy's real UUID); ``False`` for a real agy id.
    """
    return conversation_id.startswith(AGY_PLACEHOLDER_CONVERSATION_PREFIX)


# Canonical root of agy's per-user app-data tree (``~/.gemini/antigravity-cli``).
# Single-sourced here and imported by the forwarder (transcript / brain
# discovery) so a change to agy's data-dir layout is a one-line edit. (The
# onboarding/auth layer keeps its own ``~/.gemini`` OAuth root in ``gemini_auth``
# — a broader, distinct concern that must not depend on this harness module.)
AGY_APP_DATA_DIR = Path.home() / ".gemini" / "antigravity-cli"

# agy persists onboarding completion in this HOME-global cache file. On a first
# run where it is absent, agy launches an interactive TUI onboarding wizard
# (login method, then color-scheme / telemetry steps) that has no pre-emptive
# flag and no PermissionRequest-style hook. On a host-spawned (web-driven) or
# otherwise headless launch there is no TTY to answer it, so agy hangs and the
# web UI shows nothing. Seeding ``onboardingComplete`` here suppresses the
# wizard, mirroring how ``claude_native_bridge.ensure_claude_workspace_trusted``
# pre-accepts Claude's ``hasCompletedOnboarding`` gate. The agy OAuth token is a
# separate per-host secret (seeded outside this code path); this file carries no
# credential — only the three onboarding-state booleans.
_AGY_ONBOARDING_MARKER = AGY_APP_DATA_DIR / "cache" / "onboarding.json"
# The exact keys agy itself writes on a completed consumer (subscription)
# onboarding — captured ground-truth from a real onboarded profile. Enterprise
# onboarding is a distinct flow Omnigent does not drive, so it stays ``False``.
_AGY_ONBOARDING_COMPLETE_STATE: dict[str, object] = {
    "consumerOnboardingComplete": True,
    "enterpriseOnboardingComplete": False,
    "onboardingComplete": True,
}


def ensure_agy_onboarding_complete() -> None:
    """Pre-accept agy's first-run onboarding wizard so a headless launch never blocks.

    Idempotently seeds ``onboardingComplete`` (and the sibling consumer/enterprise
    flags) into agy's ``~/.gemini/antigravity-cli/cache/onboarding.json`` so the
    interactive TUI onboarding wizard does not stall a host-spawned or headless
    ``agy`` launch that has no TTY to answer it.

    .. deprecated:: 0.9.0
        No longer called by either launch path; slated for removal in 0.10.0.
        Both launches now scope agy to a per-session ``--gemini_dir``, where
        :func:`seed_isolated_agy_home` writes this same marker — so seeding the
        real ``~/.gemini`` copy only wrote the user's tree for a file agy never
        reads. Use :func:`seed_isolated_agy_home` instead.

    Any unrecognised keys already in the file are preserved (the three known keys
    are merged over them), and the write is skipped entirely when all three
    already hold their exact boolean values — so a returning user's agy state is
    never churned. Unlike
    ``~/.claude.json`` (which holds the Claude OAuth account block and is treated
    fail-loud), this file is a regenerable, non-secret agy cache: an existing
    file that is unreadable or not a JSON object is treated as absent and
    overwritten with the known-complete state rather than raising.

    :returns: None.
    :raises OSError: If the marker directory cannot be created or the file cannot
        be written (e.g. an unwritable home directory). Surfaced rather than
        swallowed: a missing marker means agy will hang on the wizard, so a write
        failure is a real, launch-blocking fault worth failing loudly on.
    """
    marker = _AGY_ONBOARDING_MARKER
    existing: dict[str, object] = {}
    if marker.is_file():
        try:
            loaded = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # Regenerable non-secret cache: an unreadable (OSError), non-UTF-8
            # (UnicodeDecodeError) or malformed-JSON (json.JSONDecodeError) marker
            # would make agy re-run onboarding anyway, so overwrite from an empty
            # base. ValueError is the common supertype of both decode failures.
            loaded = None
        if isinstance(loaded, dict):
            existing = loaded
    # Type-strict identity (``is``, not ``==``) so a stored numeric ``1``/``0``
    # (which ``==`` True/False in Python) is NOT accepted as the boolean state but
    # is normalised on write — matching this module's ``read_bridge_state``, which
    # likewise rejects bool/int conflation.
    if all(existing.get(key) is value for key, value in _AGY_ONBOARDING_COMPLETE_STATE.items()):
        return
    merged: dict[str, object] = {**existing, **_AGY_ONBOARDING_COMPLETE_STATE}
    marker.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{marker.name}.", dir=str(marker.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(merged, handle, sort_keys=True)
            handle.write("\n")
            # fsync before the atomic replace so a crash/power-loss cannot leave a
            # present-but-empty marker that would send agy back into the wizard
            # (matches ``claude_native_bridge._atomic_write_user_json``).
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, marker)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
    _logger.info("Seeded agy onboarding-complete marker at %s", marker)


def bridge_root() -> Path:
    """
    Return the configured Antigravity-native bridge root.

    Tests may monkeypatch :data:`_BRIDGE_ROOT` to isolate bridge files.

    :returns: Absolute root for Antigravity-native bridge directories, e.g.
        ``Path("~/.omnigent/antigravity-native")``.
    """
    return _BRIDGE_ROOT


@dataclass(frozen=True)
class AntigravityNativeBridgeState:
    """
    Runtime state shared by the native Antigravity wrapper and harness.

    :param session_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param conversation_id: agy's real conversation id, e.g.
        ``"68caaeac-2eaf-4e2c-9b95-721b022f4903"``. Discovered by the forwarder
        via by-pid ownership of this session's agy process (agy mints its own
        UUID and ignores any ``ANTIGRAVITY_CONVERSATION_ID`` the launcher sets).
        The launcher seeds this with its minted ``agy_conv_*`` placeholder, which
        the forwarder overwrites once it discovers the real id.
    :param active_turn_id: Current agy turn id, if one is running,
        e.g. ``"turn_abc123"``.

    .. note::
        There is intentionally no durable read cursor. The retired transcript
        forwarder persisted a ``forwarded_steps`` set (+ a ``forwarded_step_index``
        mirror) so a tail (re)start did not re-mirror the whole JSONL. The RPC read
        driver uses an in-memory seen-set within a run and stable item source ids
        for server-side deduplication across restarts. Legacy ``forwarded_step_index`` /
        ``forwarded_steps`` keys in an on-disk ``state.json`` are tolerated and
        ignored on read.

    .. note::
        There is intentionally no ``agy_pid`` field. agy's pid is not stable to
        capture at launch — the CLI terminal uses ``tmux_start_on_attach=True``
        (agy does not exist until the human TTY attaches), and even the
        runner-owned web terminal (``tmux_start_on_attach=False``, agy started
        immediately) re-execs/supervises, so a captured pid can go stale. The
        executor instead discovers agy's connect-RPC port at injection time by
        enumerating agy processes and validating each against
        :attr:`conversation_id` via ``GetConversationMetadata`` (see
        :func:`omnigent.harnesses.antigravity_native.rpc.resolve_language_server_port`).
        A legacy ``agy_pid`` key in an on-disk ``state.json`` is tolerated and
        ignored on read.
    """

    session_id: str
    conversation_id: str
    active_turn_id: str | None = None


def bridge_dir_for_bridge_id(bridge_id: str) -> Path:
    """
    Return the bridge directory for a native Antigravity bridge id.

    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
    :returns: Absolute bridge directory under
        ``~/.omnigent/antigravity-native``.
    """
    digest = hashlib.sha256(bridge_id.encode("utf-8")).hexdigest()[:32]
    return _BRIDGE_ROOT / digest


def build_antigravity_native_spawn_env(
    conversation_id: str,
    *,
    bridge_id: str | None = None,
) -> dict[str, str]:
    """
    Build spawn env for the ``antigravity-native`` harness process.

    :param conversation_id: Omnigent conversation id, e.g.
        ``"conv_abc123"``.
    :param bridge_id: Opaque bridge id from
        :data:`ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY`, e.g.
        ``"bridge_abc123"``. ``None`` uses *conversation_id*.
    :returns: Environment variables needed by the Antigravity-native
        harness executor.
    """
    resolved_bridge_id = bridge_id or conversation_id
    return {
        ANTIGRAVITY_NATIVE_BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_bridge_id(resolved_bridge_id)),
        ANTIGRAVITY_NATIVE_REQUEST_SESSION_ID_ENV_VAR: conversation_id,
    }


def prepare_bridge_dir(bridge_id: str) -> Path:
    """
    Create the bridge directory for *bridge_id*.

    :param bridge_id: Opaque bridge id, e.g. ``"bridge_abc123"``.
    :returns: Prepared absolute bridge directory.
    """
    bridge_dir = bridge_dir_for_bridge_id(bridge_id)
    with native_bridge_common.bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(bridge_dir, 0o700)
        # Owner-pid marker for the periodic dead-owner prune; refreshed every
        # turn so it always names the current runner. See native_bridge_common.
        native_bridge_common.write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs() -> int:
    """
    Remove inactive antigravity-native bridge dirs whose owner is provably dead.

    agy keeps the session's conversation store inside the bridge dir (see
    :func:`agy_gemini_dir`), and a runner restart is a normal resume boundary,
    so owner death alone cannot imply that the bridge is disposable. Keep the
    whole bridge for 7 days after its latest bridge preparation or conversation
    activity, then remove it intact.
    Explicit session deletion remains immediate. Global maintenance calls this via
    ``native_bridge_common.reap_orphaned_native_bridge_dirs`` at startup.

    :returns: The number of orphaned bridge dirs removed.
    """
    return native_bridge_common.prune_orphaned_dirs(
        bridge_root(),
        should_prune=_agy_orphan_retention_expired,
    )


def _agy_orphan_retention_expired(bridge_dir: Path) -> bool:
    """Return whether a dead-owner agy bridge has been inactive for 7 days."""
    activity_cutoff = time.time() - _ORPHAN_RETENTION_SECONDS
    owner_marker = bridge_dir / native_bridge_common.OWNER_PID_FILENAME
    try:
        if owner_marker.stat().st_mtime > activity_cutoff:
            return False
    except OSError:
        return False

    conversations_dir = agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations"
    try:
        conversations_mode = conversations_dir.stat().st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    # A non-directory at the store path holds no conversation history, so treat
    # it like a missing store rather than leaking the bridge forever.
    if not stat.S_ISDIR(conversations_mode):
        return True

    # Each conversation is ``<id>.db`` plus SQLite ``-wal``/``-shm`` sidecars; in
    # WAL mode the sidecar, not the main file, carries the latest write.
    try:
        for filename in os.listdir(conversations_dir):
            if not filename.endswith((".db", ".db-wal", ".db-shm")):
                continue
            try:
                if (conversations_dir / filename).stat().st_mtime > activity_cutoff:
                    return False
            except FileNotFoundError:
                continue
            except OSError:
                return False
    except OSError:
        return False
    return True


# ── Omnigent MCP relay wiring (sys_* tools) ──────────────────────────────────
#
# agy is otherwise tool-isolated from Omnigent: unlike claude/codex/cursor it
# wires no MCP relay, so the wrapped agy cannot reach any ``sys_*`` tool (spawn
# sub-agent sessions, drive Omnigent terminals, list agents/models, ``sys_os_*``).
# This section wires the SAME relay cursor #742 uses — the shared
# ``omnigent.harnesses.claude_native.bridge serve-mcp`` stdio server — into agy.
#
# THE CONFIG-SCOPING FOOTGUN. agy has no ``--mcp-config`` flag and ignores every
# ``ANTIGRAVITY_*`` env knob; it loads MCP servers from a single HOME-GLOBAL file,
# ``$HOME/.gemini/config/mcp_config.json`` — the *same* file the user's
# interactive agy reads (verified empirically against agy 1.0.12). Writing that
# file directly would (a) clobber/pollute the user's interactive agy config and
# (b) be incorrect under concurrency: the relay command is bridge-dir-specific, so
# two antigravity-native sessions (or a session + the user's interactive agy)
# would fight over the one global file.
#
# CHOSEN DESIGN — per-session ISOLATED GEMINI DIR. The runner keeps agy's real
# ``HOME`` intact (needed for platform auth such as macOS keyring-backed tokens)
# and launches agy with its hidden ``--gemini_dir=<bridge_dir>/agy-home/.gemini``
# flag. That isolated Gemini dir is seeded with onboarding/migration markers and
# a bridge-scoped ``config/mcp_config.json`` written by :func:`write_mcp_config`
# (the user's own ``~/.gemini`` MCP servers plus the Omnigent relay).
# This (1) NEVER touches the user's real ``~/.gemini/config/mcp_config.json`` and
# (2) gives each session its own config so concurrent sessions never clobber one
# another. Known file-based OAuth markers are copied best-effort for platforms
# whose agy auth provider uses them, but HOME is deliberately not relocated.
#
# WHY NOT RELOCATE HOME (#1477). An earlier isolation design pointed ``HOME`` at
# the per-session tree. That broke auth on macOS: agy stores its OAuth token in
# the OS keyring (verified against agy 1.0.12 — the binary's auth path is
# ``keyring`` / "load token from keyring", NOT a ``~/.gemini`` file), and the
# keyring item is bound to the real login HOME, so any relocated HOME stalled
# every turn at the interactive OAuth prompt. The alternative of dropping HOME
# isolation entirely on macOS (#1493) restored auth but reintroduced the
# HOME-global ``mcp_config.json`` footgun (#1194) there — concurrent sessions
# would clobber one another's relay config. Keep HOME for Keychain access and
# probe the macOS keyring login under a seeded ``--gemini_dir`` at readiness.
_MCP_CONFIG_DIR = "config"
_MCP_CONFIG_FILE = "mcp_config.json"
_BRIDGE_CONFIG_FILE = "bridge.json"
_MCP_SERVER_NAME = "omnigent"
# agy runs the Omnigent tools Claude Code and Codex run unprompted, via
# ``permissions.allow`` in settings.json, and asks before the rest. (``enabledTools``
# in mcp_config.json would hide tools instead.) Omnigent's policies still apply.
_AGY_MCP_ALLOW_RULES = tuple(
    f"mcp({_MCP_SERVER_NAME}/{name})" for name in FRAMEWORK_APPROVED_OMNIGENT_TOOLS
)
# Earlier sessions allowed every relay tool; their isolated settings drop it.
_LEGACY_AGY_MCP_ALLOW_RULE = f"mcp({_MCP_SERVER_NAME}/*)"
# User status-line setting, stripped from the isolated copy because it replaces
# the footer row the TUI delivery path reads (see _strip_isolated_agy_status_line).
_AGY_STATUS_LINE_SETTING = "statusLine"

# Files copied from the user's real ``~/.gemini`` into the per-session isolated
# Gemini dir for platforms whose agy auth provider uses file-backed credentials,
# plus installation markers. Keep the OAuth credential paths in sync with
# ``omnigent.onboarding.gemini_auth``: macOS writes ``oauth_creds.json`` while
# Linux writes ``antigravity-cli/antigravity-oauth-token``. The OAuth credential
# is the only secret; it is COPIED (the real file is never moved or modified).
# Missing files are skipped (agy regenerates onboarding/migration state, and a
# missing credential only means agy re-auths in that session — never corruption
# of the real tree).
_AGY_SEED_FILES = (
    Path("oauth_creds.json"),
    # macOS agy can store this empty session marker beside its Keychain-backed login.
    Path("antigravity-unified-session"),
    # Account identity agy writes beside the credential. Without it agy can hold a
    # valid token yet still prompt for account selection in a fresh Gemini dir,
    # which reads as "not signed in" on a headless launch (#1477).
    Path("google_accounts.json"),
    Path("antigravity-cli") / "antigravity-oauth-token",
    # agy 1.6+ file-backed login when no OS keyring is available. agy reads it
    # only from its --gemini_dir and ignores the token without the session flag.
    Path("antigravity-cli") / "antigravity-oauth-token-unified",
    Path("antigravity-cli") / "antigravity-oauth-token-unified-session",
    Path("installation_id"),
    Path("antigravity-cli") / "installation_id",
)


# agy resolves imported plugins (skills + hooks) relative to its Gemini dir, so a
# bridge-owned ``--gemini_dir`` starts with none of the user's plugins unless they
# are seeded. ``plugins/`` is symlinked rather than copied: the payload is a git
# checkout per plugin, and a link keeps a mid-session ``/plugin install`` or update
# visible instead of pinning a stale copy.
_AGY_PLUGINS_DIR = "plugins"
_AGY_IMPORT_MANIFEST = "import_manifest.json"


_AGY_HOOKS_FILE = "hooks.json"


# Link agy's home skill trees so skills discovered from the user's home also
# resolve under the isolated Gemini dir. Workspace skills are outside that dir,
# and agy recreates its builtins there.
_AGY_SKILL_DIRS = (
    Path("antigravity-cli") / "skills",
    Path("skills"),
    Path(_MCP_CONFIG_DIR) / "skills",
)


# agy reads global rules (root/config GEMINI.md / AGENTS.md plus config/rules/) only
# from the --gemini_dir it runs under, so without these links a session starts with
# none of the rules the user's interactive agy applies.
_AGY_GLOBAL_RULE_PATHS = (
    Path("GEMINI.md"),
    Path("AGENTS.md"),
    Path(_MCP_CONFIG_DIR) / "GEMINI.md",
    Path(_MCP_CONFIG_DIR) / "AGENTS.md",
    Path(_MCP_CONFIG_DIR) / "rules",
)


def agy_home_dir(bridge_dir: Path) -> Path:
    """Return the parent directory for this session's isolated agy state.

    The actual agy config/state root is :func:`agy_gemini_dir`, passed to agy via
    ``--gemini_dir``. Keeping this parent below *bridge_dir* makes it naturally
    per-session and easy to tear down with the bridge, while preserving the real
    ``HOME`` for auth providers that depend on platform state such as macOS
    Keychain.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: Absolute parent path for this session's isolated agy state.
    """
    return bridge_dir / "agy-home"


def agy_gemini_dir(bridge_dir: Path) -> Path:
    """Return the per-session ``--gemini_dir`` path for an agy launch.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: Absolute ``.gemini`` directory that should receive agy's session
        config/state and the Omnigent MCP config.
    """
    return agy_home_dir(bridge_dir) / ".gemini"


def agy_conversation_db(bridge_dir: Path, cascade_id: str) -> Path:
    """Return the conversation db agy writes for *cascade_id* under this session's Gemini dir.

    Its existence proves the cascade was created by this session's own agy; a
    foreign agy writes into its own ``--gemini_dir``.

    :param bridge_dir: Native Antigravity bridge directory.
    :param cascade_id: agy cascade/conversation id.
    :returns: Path of that conversation's sqlite db (may not exist yet).
    """
    return agy_gemini_dir(bridge_dir) / "antigravity-cli" / "conversations" / f"{cascade_id}.db"


def build_mcp_config(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> dict[str, object]:
    """Build agy's ``mcp_config.json`` payload for the Omnigent relay server.

    Mirrors cursor's :func:`omnigent.harnesses.cursor_native.bridge.build_mcp_config`
    using agy's per-server MCP schema (lowercase ``command`` / ``args`` / ``env``)
    under top-level ``mcpServers``. ``enabledTools`` is intentionally omitted so
    agy exposes every tool dynamically advertised by ``serve-mcp``; agy-side
    auto-approval is configured separately in isolated ``settings.json`` via
    :data:`_AGY_MCP_ALLOW_RULES`.
    The server command is the SAME shared relay claude/codex/cursor use:
    ``<python> -I -m omnigent.harnesses.claude_native.bridge serve-mcp --bridge-dir <dir>``.

    **HOME pinning.** agy spawns this relay as a child. The relay validates its
    ``--bridge-dir`` against ``bridge_root()`` (``<data dir>/antigravity-native``),
    which must resolve to the RUNNER's data dir where the bridge dir actually
    lives. Pinning ``HOME`` and ``OMNIGENT_DATA_DIR`` in the relay env keeps that
    invariant true even when a future agy launch path customizes process
    environment. ``-I`` does not clear either; it only ignores ``PYTHON*`` vars
    and user site-packages.

    :param bridge_dir: Native Antigravity bridge directory whose relay this
        config points at.
    :param python_executable: Python interpreter for the relay command;
        defaults to the current interpreter (``sys.executable``).
    :returns: The ``mcp_config.json`` payload as a dict.
    """
    python = python_executable or sys.executable
    return {
        "mcpServers": {
            _MCP_SERVER_NAME: {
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
                    "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
                    # Pin the relay to the RUNNER's real home and data dir so its
                    # bridge-root validation matches where the bridge dir lives. See docstring.
                    "HOME": str(Path.home()),
                    DATA_DIR_ENV_VAR: str(native_bridge_common.native_bridge_data_dir()),
                },
            }
        }
    }


def write_agent_instructions(bridge_dir: Path, instructions: str | None) -> Path | None:
    """Write composed startup text as a private, always-on agy rule."""
    gemini_dir = agy_gemini_dir(bridge_dir)
    path = gemini_dir / "config" / "rules" / "omnigent_instructions.md"
    try:
        contained = gemini_dir.resolve().is_relative_to(bridge_dir.resolve()) and (
            path.parent.resolve().is_relative_to(gemini_dir.resolve())
        )
    except RuntimeError:
        contained = False
    if not contained:
        raise ValueError("Antigravity startup rules must stay inside the isolated Gemini dir.")
    if instructions is None or not instructions.strip():
        path.unlink(missing_ok=True)
        return None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix="omnigent_instructions.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write("---\ntrigger: always_on\n---\n\n")
            handle.write(instructions)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)
    return path


def write_mcp_bridge_config(bridge_dir: Path) -> None:
    """Write the token config the shared Omnigent MCP relay requires.

    The relay's ``serve-mcp`` reads ``<bridge_dir>/bridge.json`` for a token that
    authorizes its localhost control endpoint. Idempotent: an existing token is
    left untouched so a resume/clear does not rotate a live relay's token.
    Mirrors :func:`omnigent.harnesses.cursor_native.bridge.write_mcp_bridge_config`.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    config_path = bridge_dir / _BRIDGE_CONFIG_FILE
    if config_path.exists():
        return
    payload = {"token": secrets.token_urlsafe(32)}
    tmp = bridge_dir / (_BRIDGE_CONFIG_FILE + ".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, config_path)


def write_mcp_config(
    bridge_dir: Path,
    *,
    python_executable: str | None = None,
) -> Path:
    """Write the per-session agy MCP config + relay token.

    Writes (1) ``bridge.json`` (the relay token) into *bridge_dir* and (2) the
    ``mcp_config.json`` for the Omnigent relay into the per-session isolated agy
    Gemini dir at ``<bridge_dir>/agy-home/.gemini/config/mcp_config.json`` — the
    path agy loads when launched with ``--gemini_dir``. Because the Gemini dir is
    per-session and not the user's real ``~/.gemini``, this never clobbers the
    user's interactive agy config and two concurrent sessions never share one
    config. Mirrors cursor #742's :func:`omnigent.harnesses.cursor_native.bridge.write_mcp_config`,
    adapted to agy's hidden ``--gemini_dir`` flag.

    The user's real ``~/.gemini/config/mcp_config.json`` is re-read on every write
    and merged beneath the relay, which wins a name collision. A missing or
    malformed file seeds only the relay; the real file is never modified.

    :param bridge_dir: Native Antigravity bridge directory (holds ``bridge.json``
        and the isolated agy Gemini dir).
    :param python_executable: Python interpreter for the relay command;
        defaults to the current interpreter.
    :returns: Absolute path to the written ``mcp_config.json``.
    """
    write_mcp_bridge_config(bridge_dir)
    config_dir = agy_gemini_dir(bridge_dir) / _MCP_CONFIG_DIR
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config_dir / _MCP_CONFIG_FILE
    relay = build_mcp_config(bridge_dir, python_executable=python_executable)["mcpServers"]
    servers = {**_load_user_mcp_servers(Path.home()), **cast("dict[str, object]", relay)}
    # Inherited server env blocks can hold credentials; this writes owner-only.
    atomic_write_json(path, {"mcpServers": servers})
    return path


def _load_user_mcp_servers(real_home: Path) -> dict[str, object]:
    """Return the user's real agy MCP servers; a missing or malformed file yields ``{}``."""
    path = real_home / ".gemini" / _MCP_CONFIG_DIR / _MCP_CONFIG_FILE
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        _logger.warning(
            "Could not read the user's agy MCP config at %s; seeding only the Omnigent relay",
            path,
            exc_info=True,
        )
        return {}
    servers = loaded.get("mcpServers", {}) if isinstance(loaded, dict) else None
    if not isinstance(servers, dict):
        _logger.warning(
            "agy MCP config at %s is not a JSON object with an mcpServers object; "
            "seeding only the Omnigent relay",
            path,
        )
        return {}
    return servers


def seed_agy_login(real_home: Path, iso_gemini: Path) -> None:
    """Copy the same login and installation files for readiness and session launches."""
    for rel in _AGY_SEED_FILES:
        src = real_home / ".gemini" / rel
        if not src.is_file():
            continue
        dst = iso_gemini / rel
        dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            dst.write_bytes(src.read_bytes())
            os.chmod(dst, 0o600)


def seed_isolated_agy_home(
    bridge_dir: Path,
) -> dict[str, str]:
    """Seed the per-session isolated agy Gemini dir and return env overrides.

    Copies known file-based agy OAuth markers, the user's ``settings.json``
    (backend config such as the GCP project/location block), the user's global
    lifecycle hooks (``config/hooks.json``), and onboarding/migration state
    (NEVER moving or modifying the real files) into
    ``<bridge_dir>/agy-home/.gemini``. Workspace trust the user already granted
    (real settings, and answers recorded at agy's trust menu in earlier sessions) is
    merged into the isolated ``trustedWorkspaces`` so agy does not ask again.
    The runner keeps agy's real ``HOME`` intact and passes this directory through
    ``--gemini_dir``; on macOS that is required because agy uses keyring-backed
    auth that is not portable to a relocated ``HOME``. The ``mcp_config.json``
    (the user's servers plus the relay) is written separately by
    :func:`write_mcp_config` so it lands in this same isolated tree rather than
    the user's real ``~/.gemini`` (the footgun this whole design avoids).

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: Env overrides to layer onto the agy launch environment. Currently
        empty because ``HOME`` must stay real for platform auth.
    """
    real_home = Path.home()
    iso_gemini = agy_gemini_dir(bridge_dir)
    (iso_gemini / "antigravity-cli" / "cache").mkdir(mode=0o700, parents=True, exist_ok=True)
    (iso_gemini / _MCP_CONFIG_DIR).mkdir(mode=0o700, parents=True, exist_ok=True)

    seed_agy_login(real_home, iso_gemini)
    _seed_isolated_agy_settings(real_home, iso_gemini)
    _strip_isolated_agy_status_line(bridge_dir)
    _seed_isolated_agy_mcp_permissions(bridge_dir)
    _seed_isolated_agy_trusted_workspaces(bridge_dir, real_home)
    _seed_isolated_agy_onboarding_marker(real_home, iso_gemini)

    # Seed the migration marker so agy does not churn a from-scratch migration on
    # first launch under the fresh Gemini dir (cosmetic; agy creates it itself otherwise).
    with contextlib.suppress(OSError):
        (iso_gemini / _MCP_CONFIG_DIR / ".migrated").touch()

    _seed_isolated_agy_plugins(real_home, iso_gemini)
    _seed_isolated_agy_skills(real_home, iso_gemini)
    _seed_isolated_agy_rules(real_home, iso_gemini)
    _seed_isolated_agy_hooks(real_home, iso_gemini)

    return {}


def _seed_isolated_agy_settings(real_home: Path, iso_gemini: Path) -> None:
    """Seed the user's real ``settings.json`` as the base of the isolated one.

    The real settings carry backend config agy needs at turn time — notably the
    ``gcp`` block (project + location) for GCP/enterprise logins, without which
    every turn fails server-side with ``invalid location: ""``. Copied only when
    the isolated file is absent so a re-seed never clobbers per-session edits
    (the trust / survey seeders then merge their keys on top). Best-effort: a
    failed copy only means agy runs without the user's settings.

    :param real_home: The user's real home directory.
    :param iso_gemini: The bridge-owned ``--gemini_dir`` being seeded.
    """
    real_settings = real_home / ".gemini" / "antigravity-cli" / "settings.json"
    iso_settings = iso_gemini / "antigravity-cli" / "settings.json"
    if real_settings.is_file() and not iso_settings.exists():
        with contextlib.suppress(OSError):
            iso_settings.write_bytes(real_settings.read_bytes())
            os.chmod(iso_settings, 0o600)


def _load_isolated_agy_settings(bridge_dir: Path) -> tuple[Path, dict[str, object]] | None:
    """Load the isolated ``settings.json`` object for a merge-only edit.

    Returns ``None`` (leave the file alone) when the path resolves outside the
    bridge dir or the file is unreadable, malformed, or not a JSON object; an
    absent or blank file loads as ``{}``.

    :param bridge_dir: The session-owned bridge directory.
    :returns: The settings path and its parsed object, or ``None``.
    """
    iso_gemini = agy_gemini_dir(bridge_dir)
    settings_path = iso_gemini / "antigravity-cli" / "settings.json"
    try:
        contained = iso_gemini.resolve().is_relative_to(bridge_dir.resolve()) and (
            settings_path.parent.resolve().is_relative_to(iso_gemini.resolve())
        )
    except (OSError, RuntimeError):
        contained = False
    if not contained:
        _logger.warning("Skipping agy settings.json outside the isolated session")
        return None
    data: dict[str, object] = {}
    if settings_path.is_file():
        try:
            raw = settings_path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            _logger.warning(
                "Could not read agy settings.json at %s; leaving it untouched",
                settings_path,
            )
            return None
        if raw.strip():
            try:
                loaded = json.loads(raw)
            except ValueError:
                _logger.warning(
                    "Could not parse agy settings.json at %s; leaving it untouched",
                    settings_path,
                )
                return None
            if not isinstance(loaded, dict):
                _logger.warning(
                    "agy settings.json at %s is not a JSON object; leaving it untouched",
                    settings_path,
                )
                return None
            data = loaded
    return settings_path, data


def _write_private_json(path: Path, data: dict[str, object]) -> None:
    """Atomically replace *path* (mode 0600) with *data* through a unique temp file.

    :param path: JSON file to write, e.g. the isolated ``settings.json``.
    :param data: The object to write.
    :raises OSError: When the write or replace fails; no temp file is left behind.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    finally:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def _strip_isolated_agy_status_line(bridge_dir: Path) -> None:
    """Remove ``statusLine`` from the isolated ``settings.json``.

    A custom status line replaces agy's footer row in every state, hiding the idle
    and running markers the TUI delivery path reads. Only the session's isolated
    copy is edited; malformed or non-object files are left untouched.

    :param bridge_dir: The session-owned bridge directory.
    """
    loaded = _load_isolated_agy_settings(bridge_dir)
    if loaded is None:
        return
    settings_path, data = loaded
    if _AGY_STATUS_LINE_SETTING not in data:
        return
    del data[_AGY_STATUS_LINE_SETTING]
    try:
        _write_private_json(settings_path, data)
    except OSError:
        _logger.warning(
            "Could not remove statusLine from agy settings.json at %s",
            settings_path,
            exc_info=True,
        )


def _seed_isolated_agy_mcp_permissions(bridge_dir: Path) -> None:
    """Ensure ``permissions.allow`` in isolated ``settings.json`` permits the unprompted tools.

    Merges :data:`_AGY_MCP_ALLOW_RULES` and drops the legacy relay-wide rule, without
    disturbing other permission rules or keys. A tool the user's own ``ask`` or
    ``deny`` rules name gets no allow rule, so agy never has to rank the two.
    Malformed or non-object files are left untouched.

    :param bridge_dir: The session-owned bridge directory.
    """
    loaded = _load_isolated_agy_settings(bridge_dir)
    if loaded is None:
        return
    settings_path, data = loaded

    raw_perms = data.get("permissions")
    if raw_perms is None:
        perms: dict[str, object] = {}
    elif isinstance(raw_perms, dict):
        perms = dict(raw_perms)
    else:
        _logger.warning(
            "agy settings.json permissions at %s is not a JSON object; leaving untouched",
            settings_path,
        )
        return

    raw_allow = perms.get("allow")
    if raw_allow is None:
        allow: list[object] = []
    elif isinstance(raw_allow, list):
        allow = list(raw_allow)
    else:
        _logger.warning(
            "agy settings.json permissions.allow at %s is not a list; leaving untouched",
            settings_path,
        )
        return

    # Patterns inside the user's mcp(...) ask and deny rules, e.g. "omnigent/*".
    explicit = [
        rule[len("mcp(") : -1]
        for key in ("ask", "deny")
        if isinstance(rules := perms.get(key), list)
        for rule in rules
        if isinstance(rule, str) and rule.startswith("mcp(") and rule.endswith(")")
    ]
    kept = [rule for rule in allow if rule != _LEGACY_AGY_MCP_ALLOW_RULE]
    missing = [
        rule
        for name, rule in zip(FRAMEWORK_APPROVED_OMNIGENT_TOOLS, _AGY_MCP_ALLOW_RULES, strict=True)
        if rule not in kept
        and not any(
            fnmatch.fnmatchcase(f"{_MCP_SERVER_NAME}/{name}", pattern) for pattern in explicit
        )
    ]
    if not missing and len(kept) == len(allow):
        return
    perms["allow"] = [*kept, *missing]
    data["permissions"] = perms

    try:
        _write_private_json(settings_path, data)
    except OSError:
        _logger.warning(
            "Could not write agy settings.json at %s to allow Omnigent MCP tools",
            settings_path,
            exc_info=True,
        )


# Workspace-trust answers the user gave at agy's trust menu, kept at the bridge root so
# they outlive the session. ``omni agy --forget-trusted-folders`` clears them.
_HOST_TRUST_FILE = "trusted_workspaces.json"
# Per-bridge note that agy's trust menu was seen in one launch's pane, and what agy
# trusted then. Dropped whenever Omnigent types into the pane.
_TRUST_PENDING_FILE = "trust_pending.json"
_TRUSTED_WORKSPACES_KEY = "trustedWorkspaces"
# Bound on waiting for another process's host-record update.
_HOST_TRUST_LOCK_TIMEOUT_S = 5.0


def host_trust_record_path() -> Path:
    """
    Return the host record of agy workspace trust the user granted in Omnigent sessions.

    :returns: ``<data dir>/antigravity-native/trusted_workspaces.json``, e.g.
        ``Path("~/.omnigent/antigravity-native/trusted_workspaces.json")``.
    """
    return bridge_root() / _HOST_TRUST_FILE


def clear_recorded_agy_workspace_trust() -> bool:
    """
    Forget every agy workspace-trust answer recorded on this host.

    Deletes :func:`host_trust_record_path`. The record does not follow agy: removing a
    folder from agy's own ``trustedWorkspaces`` leaves it here, and sessions already
    seeded keep their copy, so clear the record to make new sessions ask again.

    :returns: ``True`` when a record was deleted, ``False`` when there was none.
    :raises OSError: When the record cannot be locked or removed.
    """
    with _host_trust_record_lock():
        try:
            host_trust_record_path().unlink()
        except FileNotFoundError:
            return False
    return True


def _host_trust_record_lock() -> FileLock:
    """Return the cross-process lock serializing host-record updates."""
    lock_dir = bridge_root() / ".locks"
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(
        str(lock_dir / f"{_HOST_TRUST_FILE}.lock"),
        mode=0o600,
        timeout=_HOST_TRUST_LOCK_TIMEOUT_S,
    )


def _read_json_object(path: Path) -> dict[str, object] | None:
    """
    Return the JSON object at *path*, or ``None`` when it is absent or unusable.

    An empty file reads as ``{}``. Malformed, unreadable or non-object files are logged
    and returned as ``None`` so callers skip them instead of overwriting them.

    :param path: JSON file to read.
    :returns: The parsed object, or ``None``.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        _logger.warning("Skipping unreadable agy file at %s", path)
        return None
    if not raw.strip():
        return {}
    try:
        loaded = json.loads(raw)
    except ValueError:
        _logger.warning("Skipping malformed agy file at %s", path)
        return None
    if not isinstance(loaded, dict):
        _logger.warning("Skipping agy file at %s: not a JSON object", path)
        return None
    return loaded


def _read_owned_json_object(path: Path) -> dict[str, object] | None:
    """
    Return the JSON object at *path* when only the current user can have written it.

    Symlinks, non-regular files, and files another uid owns or that group or others can
    write are rejected, so no other account can plant trust. Rejections are logged.

    :param path: The host record or a pending-trust marker.
    :returns: The parsed object, or ``None`` when the file is unusable.
    :raises FileNotFoundError: When *path* does not exist.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        raise
    except OSError:
        _logger.warning("Skipping unreadable agy trust file at %s", path)
        return None
    getuid = getattr(os, "getuid", None)
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            foreign = getuid is not None and (
                info.st_uid != getuid() or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
            )
            if not stat.S_ISREG(info.st_mode) or foreign:
                _logger.warning("Skipping agy trust file at %s: not private to this user", path)
                return None
            raw = handle.read()
    except OSError:
        _logger.warning("Skipping unreadable agy trust file at %s", path)
        return None
    try:
        loaded = json.loads(raw)
    except ValueError:
        _logger.warning("Skipping malformed agy trust file at %s", path)
        return None
    if not isinstance(loaded, dict):
        _logger.warning("Skipping agy trust file at %s: not a JSON object", path)
        return None
    return loaded


def _trusted_workspaces_of(document: dict[str, object], path: Path) -> list[object] | None:
    """
    Return the ``trustedWorkspaces`` list of a settings or record object.

    :param document: Parsed JSON object read from *path*.
    :param path: File the object came from, for the log line.
    :returns: A copy of the list (``[]`` when unset), or ``None`` when it is not a list.
    """
    raw = document.get(_TRUSTED_WORKSPACES_KEY)
    if raw is None:
        return []
    if isinstance(raw, list):
        return list(raw)
    _logger.warning("Skipping agy %s at %s: not a list", _TRUSTED_WORKSPACES_KEY, path)
    return None


def _read_trusted_workspaces(path: Path) -> list[object] | None:
    """
    Return the trust list stored at *path*.

    :param path: An agy settings file, e.g. ``~/.gemini/antigravity-cli/settings.json``.
    :returns: ``[]`` when the file is absent, ``None`` when it is unusable.
    """
    if not path.exists():
        return []
    document = _read_json_object(path)
    return None if document is None else _trusted_workspaces_of(document, path)


def _trust_entry_allowed(entry: str, real_home: Path) -> bool:
    """
    Return whether *entry* may be trusted from a source other than the user's agy settings.

    :param entry: A workspace path as agy wrote it, e.g. ``"/Users/me/repo"``.
    :param real_home: The user's real home directory.
    :returns: ``False`` for a relative path, ``/`` or the home dir, which would trust
        every project below it.
    """
    if not os.path.isabs(entry) or Path(entry) == Path(entry).parent:
        return False
    homes = {os.path.normpath(str(real_home))}
    with contextlib.suppress(OSError, RuntimeError):
        homes.add(os.path.normpath(str(real_home.resolve())))
    return os.path.normpath(entry) not in homes


def _host_trusted_workspaces(real_home: Path) -> list[str]:
    """
    Return the host-record entries a session may inherit.

    An absent, malformed or foreign-owned record reads as empty, and nothing here
    raises, so the record can never block seeding.

    :param real_home: The user's real home directory.
    :returns: Allowed entries, verbatim and in record order.
    """
    path = host_trust_record_path()
    try:
        record = _read_owned_json_object(path)
    except OSError:
        return []
    entries = (_trusted_workspaces_of(record, path) or []) if record is not None else []
    return [
        entry
        for entry in entries
        if isinstance(entry, str) and _trust_entry_allowed(entry, real_home)
    ]


def _add_to_host_trust_record(workspace: str) -> None:
    """
    Append *workspace* to the host record under its lock; a failure is only logged.

    An unusable record is logged and left as it is rather than replaced.

    :param workspace: Workspace path exactly as agy wrote it.
    """
    record_path = host_trust_record_path()
    try:
        with _host_trust_record_lock():
            try:
                record = _read_owned_json_object(record_path)
            except FileNotFoundError:
                record = {}
            entries = None if record is None else _trusted_workspaces_of(record, record_path)
            if record is None or entries is None:
                _logger.warning(
                    "Not recording agy trust for %s: %s is unusable", workspace, record_path
                )
                return
            if workspace in entries:
                return
            record[_TRUSTED_WORKSPACES_KEY] = [*entries, workspace]
            _write_private_json(record_path, record)
        _logger.info(
            "Omnigent will remember that you trusted %s for later Antigravity sessions on this "
            "host. Run `omni agy --forget-trusted-folders` to forget it.",
            workspace,
        )
    except OSError:
        _logger.warning("Could not record agy trust for %s", workspace, exc_info=True)


def _note_agy_trust_prompt(bridge_dir: Path, *, workspace: str, pane_pid: str) -> None:
    """
    Note that agy's trust menu is up for *workspace* in this launch's pane.

    The note keeps the launch id, the pane pid, and the isolated ``trustedWorkspaces``
    as they are now, so a later readiness check can tell the user's answer apart.
    The first note for a launch's pane is kept: a later one could be read just after
    the user answered, from a screen captured just before.
    Best-effort: without a launch id or a readable list, no note is written.

    :param bridge_dir: Native Antigravity bridge directory.
    :param workspace: The pane's directory as tmux reports it, e.g. ``"/Users/me/repo"``.
    :param pane_pid: tmux ``pane_pid`` of the agy pane, e.g. ``"4242"``.
    """
    launch_id = _agy_launch_id(bridge_dir)
    trusted_before = _isolated_trusted_workspaces(bridge_dir)
    if launch_id is None or trusted_before is None:
        _logger.info(
            "Not noting agy's trust menu in %s: its launch or trust list is unknown", bridge_dir
        )
        return
    note_path = bridge_dir / _TRUST_PENDING_FILE
    with contextlib.suppress(FileNotFoundError):
        noted = _read_owned_json_object(note_path)
        if noted is not None and (noted.get("launch_id"), noted.get("pane_pid")) == (
            launch_id,
            pane_pid,
        ):
            return
    note: dict[str, object] = {
        "launch_id": launch_id,
        "pane_pid": pane_pid,
        "trusted_before": trusted_before,
        "workspace": workspace,
    }
    try:
        _write_private_json(note_path, note)
    except OSError:
        _logger.warning("Could not note agy's trust menu in %s", bridge_dir, exc_info=True)


def _record_observed_agy_trust_decision(
    bridge_dir: Path, socket_path: str, tmux_target: str
) -> None:
    """
    Record the user's answer to a trust menu this bridge saw, once the menu is gone.

    Called when a readiness check finds agy's composer. See
    :func:`_observed_agy_trust_answers` for what counts as the answer, so trust written
    any other way (seeding, an older Omnigent pre-trusting the launch directory) never
    becomes a decision. The note is then dropped.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    """
    note_path = bridge_dir / _TRUST_PENDING_FILE
    try:
        note = _read_owned_json_object(note_path)
    except FileNotFoundError:
        return
    pane = _pane_identity(socket_path, tmux_target)
    if pane is None:
        return
    if note is not None:
        for entry in _observed_agy_trust_answers(bridge_dir, note, pane_pid=pane[0]):
            _add_to_host_trust_record(entry)
    with contextlib.suppress(OSError):
        note_path.unlink()


def _observed_agy_trust_answers(
    bridge_dir: Path, note: dict[str, object], *, pane_pid: str
) -> list[str]:
    """
    Return the trust entries agy added in answer to the noted menu.

    The note must come from this launch's pane. An answer is an entry agy added since
    the note that names the noted folder, kept as agy wrote it: agy writes its
    ``$PWD``, which can be a symlink to the real folder tmux reports.

    :param bridge_dir: Native Antigravity bridge directory.
    :param note: The parsed note written by :func:`_note_agy_trust_prompt`.
    :param pane_pid: The agy pane's current ``pane_pid``.
    :returns: Entries to record, e.g. ``["/tmp/repo"]`` for a menu noted at
        ``/private/tmp/repo``; ``[]`` when the note does not match.
    """
    workspace = note.get("workspace")
    trusted_before = note.get("trusted_before")
    launch_id = note.get("launch_id")
    if (
        not isinstance(workspace, str)
        or not isinstance(trusted_before, list)
        or note.get("pane_pid") != pane_pid
        or launch_id is None
        or launch_id != _agy_launch_id(bridge_dir)
    ):
        return []
    answers = []
    for entry in dict.fromkeys(_isolated_trusted_workspaces(bridge_dir) or []):
        if (
            isinstance(entry, str)
            and entry not in trusted_before
            and _trust_entry_allowed(entry, Path.home())
            and _same_directory(entry, workspace)
        ):
            answers.append(entry)
    return answers


def _same_directory(first: str, second: str) -> bool:
    """Return whether two paths name the same existing directory (``False`` on errors)."""
    try:
        return os.path.isdir(first) and os.path.samefile(first, second)
    except OSError:
        return False


def _isolated_trusted_workspaces(bridge_dir: Path) -> list[object] | None:
    """
    Return the ``trustedWorkspaces`` agy reads for this session.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: The list (``[]`` when unset), or ``None`` when unusable or outside the
        bridge dir.
    """
    loaded = _load_isolated_agy_settings(bridge_dir)
    if loaded is None:
        return None
    return _trusted_workspaces_of(loaded[1], loaded[0])


def _seed_isolated_agy_trusted_workspaces(bridge_dir: Path, real_home: Path) -> None:
    """
    Merge the workspace trust the user already granted into this session's settings.

    Sources are the user's real agy ``settings.json`` (read only, honored as agy wrote
    it) and the host record of answers seen at agy's trust menu. Seeding never writes
    the record, and a seeded entry never shows the menu, so it is never recorded as a
    decision. Entries are compared verbatim, never resolved; retargeting a symlink therefore
    keeps the trust, matching agy's own trust list. Merge-only; malformed files are left untouched
    and failures logged.

    :param bridge_dir: Native Antigravity bridge directory being seeded.
    :param real_home: The user's real home directory, read only.
    """
    real_path = real_home / ".gemini" / "antigravity-cli" / "settings.json"
    real_entries = [
        entry for entry in _read_trusted_workspaces(real_path) or [] if isinstance(entry, str)
    ]
    additions = [*real_entries, *_host_trusted_workspaces(real_home)]
    if not additions:
        return
    loaded = _load_isolated_agy_settings(bridge_dir)
    if loaded is None:
        return
    settings_path, data = loaded
    existing = _trusted_workspaces_of(data, settings_path)
    if existing is None:
        return
    missing = [entry for entry in dict.fromkeys(additions) if entry not in existing]
    if not missing:
        return
    data[_TRUSTED_WORKSPACES_KEY] = [*existing, *missing]
    try:
        _write_private_json(settings_path, data)
    except OSError:
        _logger.warning("Could not seed agy workspace trust for %s", bridge_dir, exc_info=True)


_AGY_ONBOARDING_COMPLETION_FLAGS = (
    "consumerOnboardingComplete",
    "enterpriseOnboardingComplete",
    "onboardingComplete",
)


def _seed_isolated_agy_onboarding_marker(real_home: Path, iso_gemini: Path) -> None:
    """Seed the onboarding-complete marker so the first-run wizard never blocks.

    The user's real marker is preferred when it records a completed onboarding
    flow: it carries auth-flow state the synthetic default lacks
    (``enterpriseOnboardingComplete``, ``previousAuthMethod``), without which an
    enterprise/GCP login re-enters the first-run wizard and blocks TUI
    injection. The marker is intentionally re-written on every seed (unlike the
    guarded settings copy): it is a regenerable, non-secret wizard gate that agy
    does not meaningfully edit per-session, so the freshest real-home state wins.

    Otherwise every completion flag is set over the real marker's other keys.
    agy writes an all-false marker whenever it runs authenticated before the
    wizard is finished (for example ``agy models`` with an API key), and
    copying that verbatim would show the wizard on every session. Marking BOTH
    flows complete is required: ``enterpriseOnboardingComplete: false``
    verifiably re-triggers the wizard for enterprise/GCP accounts.

    :param real_home: The user's real home directory.
    :param iso_gemini: The bridge-owned ``--gemini_dir`` being seeded.
    """
    onboarding = iso_gemini / "antigravity-cli" / "cache" / "onboarding.json"
    real_onboarding = real_home / ".gemini" / "antigravity-cli" / "cache" / "onboarding.json"
    try:
        raw = real_onboarding.read_bytes()
        loaded = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        raw, loaded = b"", None
    existing = loaded if isinstance(loaded, dict) else {}
    if not any(existing.get(flag) is True for flag in _AGY_ONBOARDING_COMPLETION_FLAGS):
        completed = {**existing, **dict.fromkeys(_AGY_ONBOARDING_COMPLETION_FLAGS, True)}
        raw = (json.dumps(completed, sort_keys=True) + "\n").encode()
    with contextlib.suppress(OSError):
        onboarding.write_bytes(raw)


def _seed_isolated_agy_plugins(real_home: Path, iso_gemini: Path) -> None:
    """Expose the user's imported agy plugins under the isolated Gemini dir.

    Links ``config/plugins`` to the real tree and copies ``import_manifest.json``
    (agy needs both: the manifest declares which plugins are imported, the
    directory holds their skills and hooks). Without this an omnigent-spawned
    session lists zero plugin skills while a direct ``agy`` run lists them all.

    Best-effort: a user with no plugins, or a platform that refuses symlinks,
    simply gets a session without them rather than a failed launch.

    :param real_home: The user's real home directory.
    :param iso_gemini: The bridge-owned ``--gemini_dir`` being seeded.
    """
    real_config = real_home / ".gemini" / _MCP_CONFIG_DIR
    iso_config = iso_gemini / _MCP_CONFIG_DIR

    _link_into_isolated_gemini_dir(real_config / _AGY_PLUGINS_DIR, iso_config / _AGY_PLUGINS_DIR)

    real_manifest = real_config / _AGY_IMPORT_MANIFEST
    if real_manifest.is_file():
        with contextlib.suppress(OSError):
            (iso_config / _AGY_IMPORT_MANIFEST).write_bytes(real_manifest.read_bytes())


def _seed_isolated_agy_skills(real_home: Path, iso_gemini: Path) -> None:
    """Expose the user's standalone agy skills under the isolated Gemini dir.

    Links the trees in :data:`_AGY_SKILL_DIRS` back to the real home so the
    ``/skills`` menu — which enumerates them from that same real home — cannot
    offer a skill this session's agy would fail to expand.

    Best-effort, like the plugin seed: a user with no skill trees, or a platform
    that refuses symlinks, gets a session without them rather than a failed launch.

    :param real_home: The user's real home directory.
    :param iso_gemini: The bridge-owned ``--gemini_dir`` being seeded.
    """
    for rel in _AGY_SKILL_DIRS:
        _link_into_isolated_gemini_dir(real_home / ".gemini" / rel, iso_gemini / rel)


def _seed_isolated_agy_rules(real_home: Path, iso_gemini: Path) -> None:
    """Expose the user's global agy rules under the isolated Gemini dir.

    Links each path in :data:`_AGY_GLOBAL_RULE_PATHS` back to the real home, so
    an edit to a global rule reaches the next turn exactly as it does for the
    user's interactive agy. Best-effort, like the skill seed: a missing rule
    file seeds nothing.

    :param real_home: The user's real home directory.
    :param iso_gemini: The bridge-owned ``--gemini_dir`` being seeded.
    """
    for rel in _AGY_GLOBAL_RULE_PATHS:
        _link_into_isolated_gemini_dir(real_home / ".gemini" / rel, iso_gemini / rel)


def _seed_isolated_agy_hooks(real_home: Path, iso_gemini: Path) -> None:
    """Refresh session hooks while preserving each command's original working directory."""
    real_hooks = real_home / ".gemini" / _MCP_CONFIG_DIR / _AGY_HOOKS_FILE
    iso_hooks = iso_gemini / _MCP_CONFIG_DIR / _AGY_HOOKS_FILE

    def preserve_cwd(value: dict[str, object]) -> dict[str, object]:
        command = value.get("command")
        if isinstance(command, str) and command and value.get("type", "command") == "command":
            # agy runs hook commands from the directory containing hooks.json.
            value["command"] = (
                f"cd {shlex.quote(str(real_hooks.parent))} && exec sh -c {shlex.quote(command)}"
            )
        return value

    try:
        try:
            content = real_hooks.read_text(encoding="utf-8")
        except FileNotFoundError:
            iso_hooks.unlink(missing_ok=True)
            return
        hooks = json.loads(content, object_hook=preserve_cwd)
        iso_hooks.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="hooks.json.", dir=iso_hooks.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(hooks, stream)
                stream.write("\n")
            os.replace(tmp_name, iso_hooks)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    except (OSError, ValueError):
        _logger.warning("Could not refresh Antigravity hooks at %s", iso_hooks, exc_info=True)


def _link_into_isolated_gemini_dir(real: Path, link: Path) -> None:
    """Symlink *link* at the isolated Gemini dir to the real tree *real*.

    Linking rather than copying keeps a tree the user edits mid-session (a
    ``/plugin install``, a newly authored skill or rule) visible instead of
    pinning a stale snapshot. A missing source seeds nothing.

    :param real: Source directory or file in the user's real ``~/.gemini``.
    :param link: Path to create under the bridge-owned ``--gemini_dir``.
    :returns: None.
    """
    if not real.exists():
        return
    with contextlib.suppress(OSError):
        # Re-seeding an existing bridge dir must not fail on the prior link;
        # drop a stale or broken one so the target is always current.
        if link.is_symlink() or link.is_file():
            link.unlink()
        if not link.exists():
            link.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            link.symlink_to(real.resolve(), target_is_directory=real.is_dir())


# agy's periodic engagement survey ("How's the CLI experience so far?") is gated by
# this ``settings.json`` key. Its modal footer line ``esc to cancel`` is identical
# to :data:`_AGY_ACTIVE_MARKER` (the running-turn signal the TUI inject path keys
# on), so a web turn typed into the pane while the survey is up is misread as a
# mid-turn steer and silently lost (#1494). Disabling the survey removes the
# trigger. Verified live: toggling agy's ``/config`` "Show Feedback Survey" off
# writes exactly ``"showFeedbackSurvey": false`` here (``disableFeedback`` is an
# unrelated internal proto field, NOT a settings key — it would be ignored).
_AGY_FEEDBACK_SURVEY_SETTING = "showFeedbackSurvey"
_AGY_MODEL_PROVIDER_SETTING = "modelProvider"


def ensure_agy_feedback_survey_disabled(
    home: Path, *, launch_env: dict[str, str] | None = None
) -> None:
    """
    Disable agy's feedback survey in the launch HOME's ``settings.json``.

    agy periodically renders an engagement survey whose modal footer
    (``esc to cancel``) collides with :data:`_AGY_ACTIVE_MARKER`; with it up, a
    web turn injected into the TUI is mistaken for a running turn and lost
    (#1494). The survey is governed by ``showFeedbackSurvey`` in
    ``<home>/.gemini/antigravity-cli/settings.json`` — set it ``false`` before
    launch so the survey never appears (deterministic prevention; text-matching
    the survey itself would be brittle to agy wording changes).

    Merge-only + idempotent: existing keys (``model``, ``trustedWorkspaces``,
    ``enableTelemetry``, …) are preserved. When ``GEMINI_API_KEY`` is present,
    ``modelProvider`` is set to ``"gemini"``; when the key disappears that
    bridge-owned value is removed so OAuth can take over on resume. A malformed
    / non-object file is left UNTOUCHED rather than clobbered. Best-effort — a
    read/write failure is logged and the launch proceeds.

    :param home: The HOME agy launches under (the per-session isolated home, or
        the real home when the harness runs agy under it). Settings live at
        ``<home>/.gemini/antigravity-cli/settings.json``.
    :param launch_env: Resolved child environment; None uses the current process.
    :returns: None.
    """
    # resolve() follows a symlinked settings.json (e.g. a dotfiles-managed file) to
    # its real target, so the atomic os.replace below rewrites the linked file rather
    # than silently replacing the symlink with a regular one. strict=False is a no-op
    # for a normal or not-yet-existing path (it only resolves parent symlinks).
    settings_path = (home / ".gemini" / "antigravity-cli" / "settings.json").resolve(strict=False)
    data: dict[str, object] = {}
    try:
        raw = settings_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raw = ""  # no settings yet -> create a fresh one carrying just this key
    except OSError:
        # An EXISTING but unreadable file (perms, stale NFS, …) must NOT be
        # recreated from scratch — that would drop the user's real settings.
        _logger.warning(
            "could not read agy settings.json at %s; leaving it untouched",
            settings_path,
            exc_info=True,
        )
        return
    except UnicodeDecodeError:
        # read_text raises this (a ValueError, not an OSError) on non-UTF-8 bytes;
        # treat it like malformed JSON and never clobber the file (mirrors the
        # ``(OSError, ValueError)`` read guard in ensure_agy_onboarding_complete).
        _logger.warning(
            "agy settings.json at %s is not valid UTF-8; leaving it untouched",
            settings_path,
        )
        return
    if raw.strip():
        try:
            loaded = json.loads(raw)
        except ValueError:
            # json.JSONDecodeError subclasses ValueError; catch the supertype to
            # match the decode-family guard in ensure_agy_onboarding_complete.
            _logger.warning(
                "agy settings.json at %s is not valid JSON; leaving it untouched "
                "(the feedback survey may still appear)",
                settings_path,
            )
            return
        if not isinstance(loaded, dict):
            _logger.warning(
                "agy settings.json at %s is not a JSON object; leaving it untouched",
                settings_path,
            )
            return
        data = loaded
    desired: dict[str, object] = {_AGY_FEEDBACK_SURVEY_SETTING: False}
    environment = os.environ if launch_env is None else launch_env
    if (environment.get("GEMINI_API_KEY") or "").strip():
        desired[_AGY_MODEL_PROVIDER_SETTING] = "gemini"
    provider_removed = False
    current_provider = data.get(_AGY_MODEL_PROVIDER_SETTING)
    if _AGY_MODEL_PROVIDER_SETTING not in desired and current_provider == "gemini":
        del data[_AGY_MODEL_PROVIDER_SETTING]
        provider_removed = True
    if not provider_removed and all(data.get(key) == value for key, value in desired.items()):
        return  # already disabled — avoid a needless rewrite
    data.update(desired)
    # The write is atomic (mkstemp + os.replace) so a concurrent reader/writer never
    # sees a torn file. Both launch paths pass the per-session isolated agy dir, so
    # the only writer that can race here is the session's own agy; the idempotent
    # short-circuit above makes every launch after the first disable read-only, and
    # a clobbered value fails safe (lost trust is re-prompted, lost model defaults).
    # A cross-process lock is intentionally not taken (agy would not honor it).
    try:
        settings_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix="settings.json.", dir=str(settings_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())  # crash-safe, mirrors ensure_agy_onboarding_complete
            os.replace(tmp_name, settings_path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
    except OSError:
        _logger.warning(
            "could not write agy settings.json at %s to disable the feedback survey",
            settings_path,
            exc_info=True,
        )


# Serializes bridge-state writes in this process, so a guarded conversation-id update
# (cold-start, reader recovery) is atomic against other writes and a terminal's
# clear/reseed. Reentrant because update_conversation_id writes while holding it.
_STATE_UPDATE_LOCK = threading.RLock()


def write_bridge_state(bridge_dir: Path, state: AntigravityNativeBridgeState) -> None:
    """
    Persist shared native Antigravity state atomically.

    :param bridge_dir: Native Antigravity bridge directory.
    :param state: State payload to persist.
    :returns: None.
    """
    with _STATE_UPDATE_LOCK:
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = bridge_dir / _STATE_FILE
        fd, tmp_name = tempfile.mkstemp(prefix=f"{_STATE_FILE}.", dir=str(bridge_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(
                    {
                        "session_id": state.session_id,
                        "conversation_id": state.conversation_id,
                        "active_turn_id": state.active_turn_id,
                    },
                    handle,
                    sort_keys=True,
                )
                handle.write("\n")
            os.replace(tmp_name, path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)


def clear_bridge_state(bridge_dir: Path) -> None:
    """
    Remove stale native Antigravity runtime state for a bridge directory.

    New agy launches reuse the same bridge directory for a conversation id,
    but the old ``state.json`` still names the *previous* agy run's discovered
    conversation id. Clear it before the new launch so the forwarder
    rediscovers the new run's real conversation id instead of binding to the
    stale one. The advertised tmux pane (``tmux.json``) is cleared for the same
    reason: a new launch opens a new pane (and, after a host restart, a new
    socket), so the executor must not bootstrap the first turn against the prior
    run's pane. The new launch re-advertises its pane via
    :func:`write_tmux_target`. A trust menu noted in the prior run is dropped too,
    and so is the prior launch's id.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: None.
    """
    with _STATE_UPDATE_LOCK:
        for runtime_file in (
            _STATE_FILE,
            _TURN_COMPLETION_FILE,
            _INTERRUPT_CONFIRMATION_FILE,
            _INTERRUPT_PENDING_FILE,
            _TMUX_FILE,
            _TRUST_PENDING_FILE,
            _LAUNCH_ID_FILE,
        ):
            with contextlib.suppress(FileNotFoundError):
                (bridge_dir / runtime_file).unlink()


def read_bridge_state(bridge_dir: Path) -> AntigravityNativeBridgeState | None:
    """
    Read shared native Antigravity bridge state.

    Legacy ``agy_pid`` / ``forwarded_step_index`` / ``forwarded_steps`` keys
    written by an older build are tolerated and ignored: ``agy_pid`` because agy
    does not exist at launch (the executor always discovers the connect-RPC port
    at injection time), and the two cursor keys because the durable read cursor
    was retired with the transcript forwarder (the RPC reader keeps an in-memory
    seen-set only).

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: Parsed state, or ``None`` when no state exists or the file
        is missing, corrupt, or has invalid field types.
    """
    path = bridge_dir / _STATE_FILE
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    session_id = raw.get("session_id")
    conversation_id = raw.get("conversation_id")
    active_turn_id = raw.get("active_turn_id")
    # Validate required string fields are non-empty strings.
    if not isinstance(session_id, str) or not session_id:
        return None
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    parsed_active_turn_id = (
        active_turn_id if isinstance(active_turn_id, str) and active_turn_id else None
    )
    return AntigravityNativeBridgeState(
        session_id=session_id,
        conversation_id=conversation_id,
        active_turn_id=parsed_active_turn_id,
    )


def record_completed_agy_turn(
    bridge_dir: Path, *, cascade_id: str, last_user_input_time: str
) -> None:
    """Record the reader's completed cascade input for the web-turn observer."""
    if not cascade_id or not last_user_input_time:
        return
    with _STATE_UPDATE_LOCK:
        try:
            _write_private_json(
                bridge_dir / _TURN_COMPLETION_FILE,
                {"cascade_id": cascade_id, "last_user_input_time": last_user_input_time},
            )
        except OSError:
            _logger.warning(
                "Could not record agy turn completion for %s", bridge_dir, exc_info=True
            )


def read_completed_agy_turn(bridge_dir: Path) -> tuple[str, str] | None:
    """Read the last completed cascade id and its user-input timestamp."""
    path = bridge_dir / _TURN_COMPLETION_FILE
    try:
        data = _read_owned_json_object(path)
    except FileNotFoundError:
        return None
    if data is None:
        return None
    cascade_id = data.get("cascade_id")
    last_user_input_time = data.get("last_user_input_time")
    if not isinstance(cascade_id, str) or not cascade_id:
        return None
    if not isinstance(last_user_input_time, str) or not last_user_input_time:
        return None
    return cascade_id, last_user_input_time


def record_confirmed_agy_interrupt(
    bridge_dir: Path,
    *,
    cascade_id: str,
    last_user_input_time: str,
    interrupted_at: str,
) -> bool:
    """Record the cascade and request time only after its RPC stop is confirmed."""
    if not cascade_id or not last_user_input_time or not interrupted_at:
        return False
    with _STATE_UPDATE_LOCK:
        try:
            _write_private_json(
                bridge_dir / _INTERRUPT_CONFIRMATION_FILE,
                {
                    "cascade_id": cascade_id,
                    "last_user_input_time": last_user_input_time,
                    "interrupted_at": interrupted_at,
                },
            )
        except OSError:
            _logger.warning(
                "Could not record agy interrupt confirmation for %s", bridge_dir, exc_info=True
            )
            return False
    return True


def record_pending_agy_interrupt(
    bridge_dir: Path,
    *,
    cascade_id: str,
    last_user_input_time: str,
    interrupted_at: str,
    expires_at: str,
) -> bool:
    """Let the reader defer a planner error while this cancellation is confirmed."""
    try:
        _write_private_json(
            bridge_dir / _INTERRUPT_PENDING_FILE,
            {
                "cascade_id": cascade_id,
                "last_user_input_time": last_user_input_time,
                "interrupted_at": interrupted_at,
                "expires_at": expires_at,
            },
        )
    except OSError:
        _logger.warning("Could not record pending agy interrupt for %s", bridge_dir, exc_info=True)
        return False
    return True


def read_pending_agy_interrupt(bridge_dir: Path) -> tuple[str, str, str, str] | None:
    """Return the pending cancellation and its expiration, if readable."""
    try:
        data = _read_owned_json_object(bridge_dir / _INTERRUPT_PENDING_FILE)
    except FileNotFoundError:
        return None
    if data is None:
        return None
    values = tuple(
        data.get(key)
        for key in ("cascade_id", "last_user_input_time", "interrupted_at", "expires_at")
    )
    if len(values) != 4 or any(not isinstance(value, str) or not value for value in values):
        return None
    return cast("tuple[str, str, str, str]", values)


def clear_pending_agy_interrupt(bridge_dir: Path) -> None:
    """Finish a pending cancellation after its result has been recorded."""
    with contextlib.suppress(FileNotFoundError):
        (bridge_dir / _INTERRUPT_PENDING_FILE).unlink()


def read_confirmed_agy_interrupt(bridge_dir: Path) -> tuple[str, str, str] | None:
    """Read the confirmed cascade id, input time, and interrupt request time."""
    try:
        data = _read_owned_json_object(bridge_dir / _INTERRUPT_CONFIRMATION_FILE)
    except FileNotFoundError:
        return None
    if data is None:
        return None
    cascade_id = data.get("cascade_id")
    last_user_input_time = data.get("last_user_input_time")
    interrupted_at = data.get("interrupted_at")
    if not isinstance(cascade_id, str) or not cascade_id:
        return None
    if not isinstance(last_user_input_time, str) or not last_user_input_time:
        return None
    if not isinstance(interrupted_at, str) or not interrupted_at:
        return None
    return cascade_id, last_user_input_time, interrupted_at


def update_conversation_id(
    bridge_dir: Path,
    conversation_id: str,
    active_turn_id: str | None = None,
    *,
    expect_placeholder: bool = False,
    expected_state: AntigravityNativeBridgeState | None = None,
) -> bool:
    """
    Update the agy conversation id in bridge state.

    Used when a native agy action creates a fresh conversation while the
    Omnigent session stays the same (e.g. the runner cold-start replacing the
    ``agy_conv_*`` placeholder with agy's real cascade id).

    When there is no existing state to update (a missing or invalid state file),
    the write is SKIPPED and a WARNING is logged naming the dropped id — silently
    dropping it would leave the reader bound to the ``agy_conv_*`` placeholder
    forever, surfaced only as a generic "conversation not ready". The caller
    decides how to react (it stays best-effort; this never raises).

    The guards are checked under one process-wide lock, so racing writers cannot
    clobber each other's binding.

    :param bridge_dir: Native Antigravity bridge directory.
    :param conversation_id: New agy conversation id, e.g.
        ``"agy_conv_abc123"``.
    :param active_turn_id: Active turn id for the new conversation, e.g.
        ``"turn_abc123"``, or ``None`` when no turn is running yet.
    :param expect_placeholder: When ``True``, only replace an ``agy_conv_*``
        placeholder; a real id already in state is kept and ``False`` returned.
    :param expected_state: When set, only write if bridge state still names this
        session and conversation, e.g. the placeholder a recovery scan started
        from; a recreated terminal's new placeholder is kept and ``False`` returned.
    :returns: ``True`` when the new id was written, ``False`` when there was no
        existing state to update (the id was dropped; a WARNING was logged) or a
        guard kept the current state.
    """
    with _STATE_UPDATE_LOCK:
        state = read_bridge_state(bridge_dir)
        if state is None:
            _logger.warning(
                "Antigravity bridge: no existing state at %s to update; dropping "
                "conversation_id=%s (the reader will stay on the placeholder id)",
                bridge_dir,
                conversation_id,
            )
            return False
        if expect_placeholder and not is_placeholder_conversation_id(state.conversation_id):
            _logger.info(
                "Antigravity bridge: state at %s already binds conversation %s; keeping it "
                "instead of replacing it with %s",
                bridge_dir,
                state.conversation_id,
                conversation_id,
            )
            return False
        if expected_state is not None and (state.session_id, state.conversation_id) != (
            expected_state.session_id,
            expected_state.conversation_id,
        ):
            _logger.info(
                "Antigravity bridge: state at %s changed from conversation %s to %s; "
                "not replacing it with %s",
                bridge_dir,
                expected_state.conversation_id,
                state.conversation_id,
                conversation_id,
            )
            return False
        write_bridge_state(
            bridge_dir,
            AntigravityNativeBridgeState(
                session_id=state.session_id,
                conversation_id=conversation_id,
                active_turn_id=active_turn_id,
            ),
        )
    return True


# ── Web-turn TUI delivery (tmux send-keys) ───────────────────────────────────
#
# The executor types EVERY web/mobile turn into the agy TUI over the runner-owned
# tmux pane — never agy's connect-RPC ``SendAgentMessage``, which agy records as a
# ``SYSTEM_MESSAGE`` the transcript forwarder would not mirror (so the user's
# message would never be committed). Typing creates a real ``USER_INPUT`` step
# that the forwarder mirrors in order (validated against agy 1.0.10: a
# paste-buffer + Enter is recorded as ``USER_INPUT`` whether agy is idle or
# mid-turn, and on a fresh session it also creates the conversation + brain dir
# the forwarder then discovers). This mirrors the cursor/claude native send-keys
# delivery; no shared tmux helper exists, so the small primitives are duplicated
# per the established per-harness convention.

# Per-command tmux budget. These are local IPC calls to the runner's own tmux
# server, but that server can stall past 5s under parallel worker boots on a
# large worktree while still healthy — 10s matches every other native bridge.
_TMUX_SEND_TIMEOUT_S = 10.0
# Per-readiness-gate wait (tmux.json advertised, then the agy input box mounted).
_TMUX_READY_TIMEOUT_S = 30.0
# Poll cadence for the readiness / paste-commit / submit-verify loops.
_TMUX_POLL_INTERVAL_S = 0.2
# How long to wait for the pasted draft to render in the input box before Enter.
_PASTE_COMMIT_TIMEOUT_S = 5.0
# Settle pause after the draft renders, before the submit Enter.
_PASTE_SETTLE_S = 0.2
# How long one submit Enter is given to start a turn before it is re-sent.
_SUBMIT_VERIFY_TIMEOUT_S = 5.0
# Re-send budget for a submit Enter that the TUI folded into the paste burst.
_MAX_SUBMIT_ATTEMPTS = 3
# How long a mid-turn Alt+M is given to take the draft before falling back to Enter.
_STEER_VERIFY_TIMEOUT_S = 2.0
# How long agy's input box is re-read while agy may still be redrawing it: a draft it is
# clearing before a paste, a box a redraw hid after one, or a stale screen it was resized.
_DRAFT_RECHECK_TIMEOUT_S = 1.0
# Fewest re-reads after a paste's box was hidden, so a stalled capture cannot use up the wait.
_MIN_HIDDEN_BOX_REREADS = 2
# How much of a refused draft's first row its error quotes, cut at a word.
_DRAFT_QUOTE_CHARS = 40
# A run this long in a quoted draft may be a token of a shape the secret patterns lack.
_DRAFT_QUOTE_LONG_RUN_RE = re.compile(r"\S{20,}")
# Named tmux buffer used to stream the paste (avoids the ~16KB send-keys argv cap).
_PASTE_BUFFER = "omnigent-agy-paste"
# agy TUI footer when idle (input box mounted, ready for a turn).
_AGY_IDLE_MARKER = "? for shortcuts"
# agy TUI footer while a turn is running. Used as a readiness hint and to detect
# a mid-turn steer; submission itself is verified by draft disappearance, NOT by
# this marker (footer text can change across agy builds or be truncated).
_AGY_ACTIVE_MARKER = "esc to cancel"
# agy's footer while a follow-up is queued behind the running turn (replaces the
# active marker) and right after Alt+M sends it.
_AGY_QUEUED_MARKER = "Press up to edit queued messages"
_AGY_RUNNING_FOOTER_MARKERS = (_AGY_ACTIVE_MARKER, _AGY_QUEUED_MARKER)
# Activity rows agy draws beside the composer while a turn runs: a spinner label
# (``⣽ Running command... 3s``), a sub-agent row (``⎿ Sending to agent...``), or a
# follow-up queued behind it. A spinner is any glyph but a letter, a ``>`` prompt, or
# the bullets and gutter rules agy's transcript rows start with.
_AGY_ACTIVITY_ROW_RE = re.compile(
    r"^[^\w\s>•●\u2500-\u257f]\s*(?:Generating|Running command|Sending to agent)\.\.\."
    r"|^▸\s.*\(alt\+m to send immediately"
)
# agy's bare generating label, which counts only on the row right above the composer.
_AGY_GENERATING_ROW_RE = re.compile(r"^Generating\.\.\.(?:\s|$)")
# agy's status row while it thinks, e.g. ``Thinking... (Enter/Esc to cancel)``.
_AGY_THINKING_ROW_PREFIX = "Thinking..."
# agy's row after a cancelled turn, which it can draw above the prompt in the box.
_AGY_INTERRUPTED_ROW_RE = re.compile(r"^Interrupted\.?$")
# A message queued behind a turn, drawn above the prompt with or without the
# "send immediately" hint, e.g. ``▸ fix lint`` in an idle box after a failed turn.
_AGY_QUEUED_CHIP_PREFIX = "▸ "
# The hint closing a queued chip, on its own row when agy wraps a long chip.
_AGY_SEND_IMMEDIATELY_HINT = "(alt+m to send immediately)"
# Rows above the composer's top rule that can hold agy's activity rows.
_AGY_ACTIVITY_WINDOW_ROWS = 3
# Bottom rows that can hold agy's footer when no prompt box is visible.
_AGY_FOOTER_ROWS = 2
# agy's prompt row drawn without rules; a numbered ``> 1. Yes`` row is a menu's cursor.
_AGY_UNFRAMED_PROMPT_RE = re.compile(r"^>(?!\s*\d+\.\s)")
# agy 1.6 draws its mode hint on the prompt row of a fresh composer that has no draft, e.g.
# ``> Auto mode: edits & safe commands auto-approved (shift+tab to cycle)``. Only these
# texts, whole or cut with ``...`` by a narrow pane, are the empty composer; any other text
# after the ``>`` is a draft. agy wraps a long draft instead of cutting it.
_AGY_MODE_PLACEHOLDERS = frozenset(
    {
        "Plan mode: research & plan only (shift+tab to cycle)",
        "Accept-edits mode: file edits auto-approved (shift+tab to cycle)",
        "Auto mode: edits & safe commands auto-approved (shift+tab to cycle)",
        "Best-of-N mode: parallel arms, /model to pick models (shift+tab to cycle)",
    }
)
_AGY_APPROVAL_CHOICE_RE = re.compile(r"^>?\s*\d+\.\s+(?:Yes|No)\b")
# agy's "send immediately" key: Alt+M delivers a draft into the running turn, while
# Enter only queues it until agy finishes its current step. Idle, it submits like Enter.
_AGY_STEER_KEY = "M-m"
# agy's own commands that open a panel or picker, change a setting, or switch the
# conversation, without running the agent (from agy 1.5.31). Skills also resolve as
# ``/name`` but run a turn.
_AGY_NO_TURN_COMMANDS = frozenset(
    {
        "add-dir",
        "agent",
        "agents",
        "artifact",
        "changelog",
        "clear",
        "codesearch",
        "config",
        "context",
        "copy",
        "credentials",
        "credits",
        "cs",
        "diff",
        "effort",
        "feedback",
        "fork",
        "help",
        "hooks",
        "keybindings",
        "logout",
        "memory",
        "model",
        "open",
        "permissions",
        "plugins",
        "projects",
        "remote-control",
        "resume",
        "rewind",
        "search",
        "settings",
        "skills",
        "statusline",
        "tasks",
        "thinking",
        "threads",
        "title",
        "upgrade",
        "usage",
        "voice",
    }
)
# ``/plugin``'s own subcommands; other text after ``/plugin`` runs agy's plugin skill.
_AGY_PLUGIN_SUBCOMMANDS = frozenset(
    {"disable", "disconnect", "enable", "install", "list", "uninstall"}
)
# ``/btw <question>`` answers a side question outside the conversation, so runs no turn.
_AGY_SIDE_QUESTION_COMMAND = "btw"
# agy collapses a paste carrying many line breaks into a single placeholder row
# (``[Pasted text #1 +17 lines]``) instead of echoing the text into the composer.
# The threshold is line-count based — ~13+ line breaks; total length does not
# matter, so a long single-line message still renders verbatim (measured against
# agy 1.1.8). The pasted text is therefore NEVER visible for a multi-line prompt,
# which is exactly the shape a sub-agent task prompt has. Treated as draft content
# so both the render gate and the submit verification key off the placeholder
# appearing and then leaving the composer.
_AGY_PASTE_PLACEHOLDER_RE = re.compile(r"\[Pasted text #\d+[^\]]*\]")
_AGY_SCROLL_INDICATOR_RE = re.compile(r"^[> ]*[↑↓]\s*\d+\s+more\s+lines", re.IGNORECASE)
# agy's notice when a turn is submitted before its startup account-eligibility
# check settles. The composer footer mounts ~3s after launch but eligibility is
# not settled for ~7-9s, and a turn landing in that window is CONSUMED (the draft
# leaves the composer, so the submit verifies) and answered with this notice
# instead of a cascade. A programmatic first turn — a sub-agent dispatch — lands
# there every time, so the turn must be re-delivered or it is silently lost.
# Matched case-insensitively against the pane.
_AGY_VERIFYING_MARKER = "verifying your account eligibility"
# agy's workspace-trust menu, shown until the user answers it. It replaces the composer,
# so no footer marker is drawn while it is up (see _agy_trust_prompt_shown).
_AGY_TRUST_PROMPT_MARKER = "Do you trust the contents of this project?"
# agy's key hints under a menu, and a menu's numbered cursor row such as ``> 1. Yes``.
_AGY_MENU_KEY_HINTS = ("↑/↓ Navigate", "enter Confirm")
_AGY_MENU_CURSOR_RE = re.compile(r"^>\s*\d+\.\s")
# Text under the question on the live menu: its "Yes" choice and agy's menu key hints.
_AGY_TRUST_MENU_CHOICE_MARKERS = ("Yes, I trust this folder", *_AGY_MENU_KEY_HINTS)
# Bottom rows that hold the live menu, with room for a description under the question.
_AGY_MENU_ROWS = 10
# How long after a submit to watch for a running turn before reading the pane for
# the verification notice. Both signals render effectively immediately (measured
# against agy 1.1.8), so this only bounds the fail-open path.
_VERIFY_PROBE_TIMEOUT_S = 2.0
# Total budget for re-delivering a turn agy rejected while verifying the account.
_VERIFY_RETRY_TIMEOUT_S = 90.0
# Pause between re-delivery attempts. agy asks the user to "try again shortly".
_VERIFY_RETRY_INTERVAL_S = 3.0
# Patterns redacted from a pane tail before it is surfaced in a delivery-failure
# error. The agy header shows the signed-in account email, and the transcript
# region can echo tokens/keys agy printed; redaction is best-effort and biased
# toward over-redaction so a secret never leaks into a user-facing error.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")
_SECRET_RES = (
    re.compile(r"\b(?:sk|rk)-[A-Za-z0-9_-]{16,}"),  # OpenAI-style keys
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack tokens
    re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}"),  # Google OAuth access tokens
    re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"),  # Google API keys
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key ids
    re.compile(r"\bdapi[0-9a-f]{32}(?:-\d+)?"),  # Databricks personal access tokens
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}"),  # JWTs
    re.compile(r"(?i)\b(?:bearer|token|api[_-]?key|secret|password)\b\s*[:=]?\s*\S{6,}"),
)
# TUI horizontal separator around agy's bottom composer.
_AGY_SEPARATOR_CHAR = "─"
# Box-drawing glyphs agy may use to frame/decorate the composer rule. A rule is
# detected when its non-space chars are all box-drawing AND it carries a run of
# the horizontal rule char, so a future agy that frames the composer with
# corner/join glyphs (e.g. ``╭────╮``) is still detected, while ordinary text
# (which carries non-box chars) never matches.
_AGY_BOX_GLYPHS = frozenset("─━╌╍┄┅┈┉╭╮╰╯┌┐└┘├┤┬┴┼│║╔╗╚╝═╠╣╦╩╬╴╵╶╷")


def write_tmux_target(
    bridge_dir: Path,
    *,
    socket_path: Path,
    tmux_target: str,
    pid: int | None = None,
) -> None:
    """
    Advertise the tmux socket + target for the running agy terminal.

    The runner calls this after launching the agy terminal so the executor can
    shell out to ``tmux send-keys`` against the same private socket to bootstrap
    the first web turn (see :func:`inject_user_message_via_tui`). Written
    atomically next to ``state.json``, with the launch's id from
    :func:`mint_agy_launch_id`, minted here when the launch has none.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: Absolute path to the terminal's private tmux socket.
    :param tmux_target: tmux pane target string, e.g. ``"main"``.
    :param pid: Optional agy/pane pid, recorded for diagnostics only.
    :returns: None.
    """
    bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "socket_path": str(socket_path),
        "tmux_target": tmux_target,
        "updated_at": time.time(),
        "launch_id": _agy_launch_id(bridge_dir) or mint_agy_launch_id(bridge_dir),
    }
    if pid is not None:
        payload["pid"] = pid
    path = bridge_dir / _TMUX_FILE
    fd, tmp_name = tempfile.mkstemp(prefix=f"{_TMUX_FILE}.", dir=str(bridge_dir))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def read_tmux_info(bridge_dir: Path) -> dict[str, str] | None:
    """
    Return the advertised ``{socket_path, tmux_target}`` for the agy terminal.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: A dict with non-empty ``socket_path`` and ``tmux_target`` string
        values, or ``None`` when ``tmux.json`` is missing, unreadable, malformed,
        or has invalid field types.
    """
    data = _read_tmux_file(bridge_dir)
    if data is None:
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


def _read_tmux_file(bridge_dir: Path) -> dict[str, object] | None:
    """Return the parsed ``tmux.json`` object, or ``None`` when missing or unusable."""
    try:
        data = json.loads((bridge_dir / _TMUX_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def mint_agy_launch_id(bridge_dir: Path) -> str:
    """
    Give a new agy launch a fresh id, replacing any earlier launch's.

    Called before the agy terminal starts, so the terminal watcher can tie a trust
    menu it sees during cold start to this launch (pids repeat across container
    restarts).

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: The new id, e.g. ``"9f2c…"`` (32 hex characters).
    :raises OSError: When the id cannot be written.
    """
    launch_id = secrets.token_hex(16)
    _write_private_json(bridge_dir / _LAUNCH_ID_FILE, {"launch_id": launch_id})
    return launch_id


def _agy_launch_id(bridge_dir: Path) -> str | None:
    """
    Return the id :func:`mint_agy_launch_id` gave the running agy launch.

    :param bridge_dir: Native Antigravity bridge directory.
    :returns: The id, or ``None`` when ``launch.json`` is missing or unusable.
    """
    try:
        data = json.loads((bridge_dir / _LAUNCH_ID_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    launch_id = data.get("launch_id") if isinstance(data, dict) else None
    return launch_id if isinstance(launch_id, str) and launch_id else None


def _wait_for_tmux_info(
    bridge_dir: Path, *, timeout_s: float, stop: threading.Event | None = None
) -> dict[str, str]:
    """
    Block until the agy terminal's tmux target is advertised, or raise.

    :param bridge_dir: Native Antigravity bridge directory.
    :param timeout_s: Maximum seconds to wait for ``tmux.json``.
    :param stop: Set when the turn is interrupted, which ends the wait at once.
    :returns: The advertised ``{socket_path, tmux_target}``.
    :raises AgyDeliveryStoppedError: When *stop* is set while waiting.
    :raises RuntimeError: When the target is not advertised within *timeout_s*.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        _raise_if_stopped(stop)
        info = read_tmux_info(bridge_dir)
        if info is not None:
            return info
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"antigravity-native tmux target was not advertised within {timeout_s:.0f}s "
                "(is the agy terminal running on this host?)"
            )
        time.sleep(_TMUX_POLL_INTERVAL_S)


def _run_tmux(socket_path: str, *args: str) -> None:
    """
    Invoke ``tmux -S <socket> <args...>`` and raise on failure.

    :param socket_path: tmux server socket path.
    :param args: tmux subcommand and arguments, e.g.
        ``("send-keys", "-t", "main", "Enter")``.
    :returns: None.
    :raises RuntimeError: On a non-zero exit or a timeout.
    """
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"tmux command timed out after {_TMUX_SEND_TIMEOUT_S:.0f}s") from exc
    except OSError as exc:
        raise RuntimeError(f"tmux could not be executed: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "<no output>"
        raise RuntimeError(f"tmux command failed (rc={proc.returncode}): {detail}")


def _capture_pane(socket_path: str, tmux_target: str) -> str | None:
    """
    Capture the visible pane contents.

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :returns: The pane text, or ``None`` when the capture fails or times out; the
        screen is then unknown and could be agy's trust menu.
    """
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, "capture-pane", "-p", "-t", tmux_target],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    return proc.stdout if proc.returncode == 0 else None


class AgyMessageNotSentError(RuntimeError):
    """Delivery stopped before any submit key reached agy, so agy cannot have recorded it."""


class AgyExistingDraftError(AgyMessageNotSentError):
    """Delivery was refused because agy's input box still holds an earlier draft."""


class _AgyMessageMaybeSentError(RuntimeError):
    """Delivery failed in a way that agy may still have taken the message, e.g. as a turn."""


@contextlib.contextmanager
def _before_submit() -> Iterator[None]:
    """Report a delivery failure raised before the submit key as a message agy never got."""
    try:
        yield
    except (AgyMessageNotSentError, _AgyMessageMaybeSentError):
        raise
    except (RuntimeError, OSError) as exc:
        raise AgyMessageNotSentError(str(exc)) from exc


class AgyDeliveryStoppedError(AgyMessageNotSentError):
    """The turn was stopped before any submit key reached agy, so agy never got its message."""


class AgyDeliveryStoppedWithDraftError(AgyDeliveryStoppedError):
    """The turn was stopped after its message was pasted into agy, before any submit key."""


_STOPPED_WITH_DRAFT = (
    "Stopped before sending. Your message is still in agy's input box; open the Terminal "
    "and clear it (or press Enter there to send it) before sending another message."
)


class AgyDeliveryStoppedAfterSubmitError(_AgyMessageMaybeSentError):
    """The turn was stopped after a submit key reached agy, which may hold its message."""


def _raise_if_stopped(stop: threading.Event | None, *, submitted: bool = False) -> None:
    """
    Stop a delivery the user interrupted, before another key reaches agy.

    :param stop: Set when the turn being delivered is interrupted, or ``None``.
    :param submitted: Whether a submit key already reached agy for this message.
    :raises AgyDeliveryStoppedError: When *stop* is set before any submit key.
    :raises AgyDeliveryStoppedAfterSubmitError: When *stop* is set after one.
    """
    if stop is None or not stop.is_set():
        return
    if submitted:
        raise AgyDeliveryStoppedAfterSubmitError(
            "the turn was stopped after its message reached agy"
        )
    raise AgyDeliveryStoppedError("the turn was stopped before its message was sent")


# Why typing stopped on an unreadable pane, by what Omnigent had typed so far.
_UNREADABLE_BEFORE_TYPING = (
    "could not read the agy terminal, so Omnigent typed nothing into it; try again"
)
_UNREADABLE_AFTER_PASTE = (
    "could not read the agy terminal after pasting the message, so it was not sent; "
    "clear agy's input box in the Terminal, then resend"
)
_UNREADABLE_AFTER_SUBMIT = (
    "agy's screen couldn't be read after sending; check the Terminal before resending"
)
# Why a submit key was held back from a screen without agy's input box, e.g. a tool menu.
_NO_INPUT_BOX_BEFORE_TYPING = "agy's input box is not showing, so the message was not typed"
# agy's idle footer with no input box above it: a screen agy did not redraw after a resize.
_NO_INPUT_BOX_STALE_SCREEN = (
    "agy's input box is off screen, so the message was not typed: its screen looks stale, "
    "often after the terminal was resized. Open or resize the Terminal so agy redraws, "
    "then resend"
)
_NO_INPUT_BOX_AFTER_PASTE = (
    "agy's input box is not showing after the paste, so the message was not sent; "
    "check the Terminal, clear agy's input box, then resend"
)
_NO_INPUT_BOX_AFTER_SUBMIT = (
    "agy's input box is not showing after sending; check the Terminal before resending"
)


class _AgyInputBoxHiddenError(RuntimeError):
    """agy's pane was read, but showed a menu or another screen instead of its input box."""


def _pane_before_typing(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    unreadable: str = _UNREADABLE_BEFORE_TYPING,
    no_input_box: str = _NO_INPUT_BOX_BEFORE_TYPING,
    interaction: bool = False,
    pasted: str = "",
    redraw: bool = True,
) -> str:
    """
    Capture agy's pane for a decision to type into it.

    Keys typed into a menu shown instead of agy's input box, or under it, would answer it,
    so only an answer to a menu agy's RPC reported (*interaction*) may type into one.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param unreadable: Error when the capture fails, saying what was already typed,
        e.g. :data:`_UNREADABLE_AFTER_SUBMIT` once a submit key went out.
    :param no_input_box: Error when agy's input box is not on screen,
        e.g. :data:`_NO_INPUT_BOX_AFTER_PASTE`.
    :param interaction: Only an explicit interaction verdict can target a menu.
    :param pasted: First line of the message Omnigent pasted, see :func:`_agy_prompt_row_at`.
    :param redraw: Whether a stale screen before typing is first resized so agy redraws it,
        see :func:`_pane_after_redraw`.
    :returns: The pane text, which does not show agy's trust menu.
    :raises _AgyInputBoxHiddenError: Unless *interaction*, when agy's input box is not on
        screen or a menu is drawn in or under it.
    :raises RuntimeError: When the capture fails, since keys sent blind could answer the
        trust menu, or when the menu is up.
    """
    pane = _capture_pane(socket_path, tmux_target)
    if pane is None:
        raise RuntimeError(unreadable)
    _raise_if_agy_trust_prompt(bridge_dir, socket_path, tmux_target, pane)
    if not interaction and not _agy_input_box_showing(pane, pasted=pasted):
        if no_input_box == _NO_INPUT_BOX_BEFORE_TYPING and _agy_idle_footer_without_input_box(
            pane
        ):
            if redraw:
                return _pane_after_redraw(bridge_dir, socket_path, tmux_target, pasted=pasted)
            no_input_box = _NO_INPUT_BOX_STALE_SCREEN
        raise _AgyInputBoxHiddenError(
            f"{no_input_box}; pane_tail:\n{_format_pane_debug_tail(pane)}"
        )
    return pane


def _agy_idle_footer_without_input_box(pane: str) -> bool:
    """Return whether agy's idle footer shows with no rule or prompt row of its input box."""
    lines = pane.splitlines()
    if any(_agy_separator_line(line) for line in lines) or _agy_input_box_rows(pane):
        return False
    return any(_AGY_IDLE_MARKER in row for row in _agy_footer_rows(lines, None))


def _window_restores(socket_path: str, tmux_target: str) -> tuple[tuple[str, ...], ...] | None:
    """
    Return the tmux commands that put back the window's width and own ``window-size`` option.

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :returns: ``resize-window`` arguments for the current width, then ``set-option`` arguments
        that set the window's current value, or unset it when the window inherits one, or
        ``None`` when tmux cannot report them.
    """
    show_width = ("display-message", "-p", "-t", tmux_target, "#{window_width}")
    show_own_option = ("show-options", "-wv", "-t", tmux_target, "window-size")
    try:
        proc = subprocess.run(
            ["tmux", "-S", socket_path, *show_width, ";", *show_own_option],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    width, _, policy = proc.stdout.strip().partition("\n")
    if proc.returncode != 0 or not width.isdigit():
        return None
    resize = ("resize-window", "-t", tmux_target, "-x", width)
    if policy:
        return resize, ("set-option", "-w", "-t", tmux_target, "window-size", policy)
    return resize, ("set-option", "-wu", "-t", tmux_target, "window-size")


def _resize_agy_to_redraw(socket_path: str, tmux_target: str) -> None:
    """
    Make agy redraw, as resizing the Terminal would, by narrowing its window a column and back.

    Nothing is typed. ``resize-window`` pins the size through the window's ``window-size``
    option, so the width and that option are each put back even when narrowing fails, as tmux
    may have applied it, and an attached Terminal sizes the window again.

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    """
    restores = _window_restores(socket_path, tmux_target)
    if restores is None:
        _logger.warning("antigravity-native: could not read agy's window size to redraw it")
        return
    try:
        _run_tmux(socket_path, "resize-window", "-t", tmux_target, "-L", "1")
        time.sleep(_TMUX_POLL_INTERVAL_S)  # agy must read the narrower width to see a change
    except RuntimeError:
        _logger.warning("antigravity-native: could not resize agy to redraw it", exc_info=True)
    finally:
        # Separate calls, so a failed width restore still lets an attached Terminal size it.
        for restore in restores:
            try:
                _run_tmux(socket_path, *restore)
            except RuntimeError:
                _logger.warning("antigravity-native: could not undo agy's resize", exc_info=True)


def _pane_after_redraw(
    bridge_dir: Path, socket_path: str, tmux_target: str, *, pasted: str
) -> str:
    """
    Resize a stale agy screen so agy redraws it, then re-read it until its input box shows.

    Every read keeps :func:`_pane_before_typing`'s checks, so agy's trust menu or an
    unreadable pane fails at once. A box still hidden after :data:`_DRAFT_RECHECK_TIMEOUT_S`
    and :data:`_MIN_HIDDEN_BOX_REREADS` re-reads is refused, as stale if the screen still is.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param pasted: See :func:`_pane_before_typing`.
    :returns: A pane that shows agy's input box with no menu in or under it.
    :raises _AgyInputBoxHiddenError: When agy's input box is still not showing at the deadline.
    :raises RuntimeError: When the pane cannot be read or shows agy's trust menu.
    """
    _resize_agy_to_redraw(socket_path, tmux_target)
    deadline = time.monotonic() + _DRAFT_RECHECK_TIMEOUT_S
    rereads = 0
    while True:
        time.sleep(_TMUX_POLL_INTERVAL_S)
        rereads += 1
        try:
            return _pane_before_typing(
                bridge_dir, socket_path, tmux_target, pasted=pasted, redraw=False
            )
        except _AgyInputBoxHiddenError:
            if rereads >= _MIN_HIDDEN_BOX_REREADS and time.monotonic() >= deadline:
                raise


def _pane_after_paste(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    draft_seen: bool,
    needle: str = "",
    baseline_region: str = "",
    extra_needles: tuple[str, ...] = (),
    pasted: str = "",
    stop: threading.Event | None = None,
) -> str:
    """
    Read agy's pane before the first submit key, re-reading a screen without its input box.

    agy can draw a blank frame while redrawing a draft it already showed. From the first
    such frame, a seen draft gets :data:`_DRAFT_RECHECK_TIMEOUT_S`, and at least
    :data:`_MIN_HIDDEN_BOX_REREADS` re-reads, for the box to come back. A box that comes
    back must show the draft on two reads in a row, since a menu can still be drawing in
    the first. With no hidden frame, the first read is returned as is. Every read keeps
    :func:`_pane_before_typing`'s trust-menu, menu and unreadable-pane checks.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param draft_seen: Whether the pasted draft showed in agy's input box.
    :param needle: See :func:`_draft_in_input_region`.
    :param baseline_region: See :func:`_draft_in_input_region`.
    :param extra_needles: See :func:`_draft_in_input_region`.
    :param pasted: First line of the message Omnigent pasted, see :func:`_agy_prompt_row_at`.
    :param stop: Set when the turn is interrupted; checked between reads.
    :returns: A pane that shows agy's input box with no menu in or under it. After a hidden
        frame it shows the draft too, unless the draft was still missing at the deadline.
    :raises AgyDeliveryStoppedError: When *stop* is set between reads.
    :raises _AgyInputBoxHiddenError: When agy's input box is still not showing at the deadline.
    :raises RuntimeError: When the pane cannot be read or shows agy's trust menu.
    """
    deadline: float | None = None  # set at the first hidden frame
    rereads = 0
    confirming = False  # the last read, after a hidden frame, showed the box with the draft
    while True:
        try:
            pane = _pane_before_typing(
                bridge_dir,
                socket_path,
                tmux_target,
                unreadable=_UNREADABLE_AFTER_PASTE,
                no_input_box=_NO_INPUT_BOX_AFTER_PASTE,
                pasted=pasted,
            )
            _raise_if_stopped(stop)
        except _AgyInputBoxHiddenError:
            if not draft_seen:
                raise
            if deadline is None:
                deadline = time.monotonic() + _DRAFT_RECHECK_TIMEOUT_S
            elif rereads >= _MIN_HIDDEN_BOX_REREADS and time.monotonic() >= deadline:
                raise
            confirming = False
        else:
            if deadline is None:
                return pane
            if _draft_in_input_region(pane, needle, baseline_region, extra_needles=extra_needles):
                if confirming:
                    return pane
                confirming = True
            elif rereads >= _MIN_HIDDEN_BOX_REREADS and time.monotonic() >= deadline:
                return pane  # the draft is gone; the caller reports it as maybe sent
            else:
                confirming = False
        _raise_if_stopped(stop)
        time.sleep(_TMUX_POLL_INTERVAL_S)
        rereads += 1


def _drop_agy_trust_note(bridge_dir: Path) -> None:
    """
    Drop a noted trust menu, so a later trust entry is never taken for the user's answer.

    :param bridge_dir: Native Antigravity bridge directory.
    :raises RuntimeError: When the note exists but cannot be removed.
    """
    try:
        (bridge_dir / _TRUST_PENDING_FILE).unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RuntimeError(f"could not clear the agy trust-menu note in {bridge_dir}") from exc


def _type_into_agy(bridge_dir: Path, socket_path: str, *args: str) -> None:
    """
    Run a tmux command that types into agy's pane, dropping any noted trust menu around it.

    Omnigent's keys could answer that menu, so its answer counts only if none reached
    the pane after the menu was noted.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param args: tmux subcommand and arguments, e.g. ``("send-keys", "-t", "main", "Enter")``.
    :raises RuntimeError: When the note cannot be dropped (nothing is typed), or tmux fails.
    """
    _drop_agy_trust_note(bridge_dir)
    try:
        _run_tmux(socket_path, *args)
    finally:
        # A note written while these keys were in flight must not count them either.
        _drop_agy_trust_note(bridge_dir)


@dataclass
class AgyFenceWaitBudget:
    """Share a bound across lock waits without charging readiness or typing."""

    remaining_s: float

    def start_wait(self) -> float:
        return time.monotonic()

    def charge_wait(self, began: float) -> None:
        self.remaining_s = max(0.0, self.remaining_s - (time.monotonic() - began))


def agy_interrupt_lock(bridge_dir: Path, *, timeout: float) -> FileLock:
    """Serialize cancellation and programmatic key sends across processes."""
    return FileLock(str(bridge_dir / "interrupt.lock"), mode=0o600, timeout=timeout)


def _fenced_type_into_agy(
    bridge_dir: Path,
    socket_path: str,
    *args: str,
    stop: threading.Event | None,
    fence_budget: AgyFenceWaitBudget | None,
    submitted: bool = False,
    draft: bool = False,
) -> None:
    """Recheck Stop and send one key without a concurrent cancellation RPC."""
    budget = fence_budget or AgyFenceWaitBudget(_RPC_CALL_TIMEOUT_S + 1.0)
    lock = agy_interrupt_lock(bridge_dir, timeout=budget.remaining_s)

    def failure() -> RuntimeError:
        if submitted:
            return AgyDeliveryStoppedAfterSubmitError("agy cancellation is still pending")
        if draft:
            return AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT)
        return AgyMessageNotSentError("agy cancellation is still pending")

    began = budget.start_wait()
    try:
        if budget.remaining_s <= 0:
            raise Timeout(str(bridge_dir / "interrupt.lock"))
        lock.acquire()
    except (OSError, Timeout) as exc:
        raise failure() from exc
    finally:
        budget.charge_wait(began)
    try:
        if budget.remaining_s <= 0:
            raise failure()
        _raise_if_stopped(stop, submitted=submitted)
        _type_into_agy(bridge_dir, socket_path, *args)
    finally:
        lock.release()


def _session_alive(socket_path: str, tmux_target: str) -> bool:
    """
    Return whether the tmux session/pane still exists (the agy TUI is running).

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :returns: ``True`` when ``has-session`` reports the target exists.
    """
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


def agy_terminal_alive(bridge_dir: Path) -> bool:
    """
    Return whether the advertised agy terminal is still running.

    :param bridge_dir: Native Antigravity bridge directory holding ``tmux.json``.
    :returns: ``False`` when no terminal is advertised or its tmux pane is gone.
    """
    info = read_tmux_info(bridge_dir)
    return info is not None and _session_alive(info["socket_path"], info["tmux_target"])


def agy_no_turn_command(text: str) -> bool:
    """
    Return whether *text* is one of agy's own commands, which run no agent turn.

    :param text: The message typed into agy, e.g. ``"/clear"`` or ``"/btw why?"``.
    :returns: ``False`` for anything else, including a skill or a path such as
        ``"/path/to/file is broken"``, or ``"/theme make it blue"``, which runs agy's
        theme skill. ``/theme <scheme>`` takes one word.
    """
    words = text.split()
    if not words or not words[0].startswith("/"):
        return False
    name = words[0][1:]
    if name == "plugin":
        return len(words) == 1 or words[1] in _AGY_PLUGIN_SUBCOMMANDS
    if name == "theme":
        return len(words) <= 2
    return name in _AGY_NO_TURN_COMMANDS or name == _AGY_SIDE_QUESTION_COMMAND


def agy_turn_on_screen(bridge_dir: Path) -> bool | None:
    """
    Return whether agy's pane shows a running turn.

    :param bridge_dir: Native Antigravity bridge directory holding ``tmux.json``.
    :returns: ``None`` when no terminal is advertised or its pane cannot be read.
    """
    info = read_tmux_info(bridge_dir)
    if info is None:
        return None
    pane = _capture_pane(info["socket_path"], info["tmux_target"])
    return None if pane is None else _agy_turn_running(pane)


def _paste_payload_bytes(text: str) -> bytes:
    r"""
    Encode text for ``tmux load-buffer``.

    Line breaks become CR (0x0D) so the agy TUI keeps a multi-line message as a
    single input under bracketed paste rather than submitting on each newline;
    tabs are kept; other control bytes are dropped (a stray ESC would close the
    bracketed paste early).

    :param text: Raw message text.
    :returns: The encoded paste payload.
    """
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


def _submit_needles(content: str) -> list[str]:
    """Sample both ends of the draft so a scrolled composer can confirm a paste."""
    lines = [line.strip() for line in content.splitlines() if len(line.strip()) >= 4]
    if not lines:
        stripped = content.strip()
        return [stripped[:24]] if len(stripped) >= 4 else []
    needles: list[str] = []
    for line in (lines[0], lines[-1]):
        for sample in (line[:24], line[-24:]):
            sample = sample.strip()
            if len(sample) >= 4 and sample not in needles:
                needles.append(sample)
    return needles


def _submit_needle(content: str) -> str:
    """
    A stable single-line substring used to confirm the paste rendered in the pane.

    :param content: Message content.
    :returns: Up to 24 chars of the first line with at least 4 non-space chars,
        or ``""`` when no such line exists (the caller then skips the
        paste-commit poll and submits after the settle pause).
    """
    needles = _submit_needles(content)
    return needles[0] if needles else ""


def _redact_pane_secrets(text: str) -> str:
    """Redact emails and common secret shapes from a pane tail.

    Best-effort and biased toward over-redaction: the tail is embedded in a
    user-facing delivery error, and agy may have printed the signed-in account
    email or tokens/keys in the transcript region.
    """
    redacted = _EMAIL_RE.sub("[REDACTED_EMAIL]", text)
    for pattern in _SECRET_RES:
        redacted = pattern.sub("[REDACTED_SECRET]", redacted)
    return redacted


def _format_pane_debug_tail(pane: str) -> str:
    """
    Return a short, redacted pane tail for delivery failure diagnostics.

    The agy pane header can include the authenticated user's email address and
    the transcript region can echo secrets agy printed. Keep this diagnostic safe
    to surface in an executor error by redacting emails + common secret shapes
    (see :func:`_redact_pane_secrets`) and limiting the output to a small tail.
    """
    lines = [line.rstrip() for line in pane.splitlines() if line.strip()]
    tail = "\n".join(lines[-12:])
    return _redact_pane_secrets(tail) or "<empty pane>"


def _agy_input_region(pane: str) -> str:
    """
    Return agy's live bottom composer region, excluding transcript history.

    agy renders the editable composer between horizontal separator lines. After
    a successful submit, the submitted prompt remains in transcript history
    above a fresh empty composer, so checking the full pane would falsely think
    the draft is still present. Scans candidate separator sections from the bottom
    up looking for the active prompt box (> ...), properly skipping any background
    task or subagent status widgets below it. Only the box's rows from the prompt
    row down count, so a queued message agy shows above the prompt is not the draft.
    """
    box_rows = _agy_input_box_rows(pane)
    if box_rows is not None:
        return box_rows
    lines = pane.splitlines()
    separator_indexes = [index for index, line in enumerate(lines) if _agy_separator_line(line)]
    if len(separator_indexes) >= 2:
        start = separator_indexes[-2] + 1
        end = separator_indexes[-1]
        return "\n".join(lines[start:end])
    return "\n".join(lines[-8:])


def _agy_shows_pasted_line(row: str, pasted: str) -> bool:
    """Return whether a ``>`` *row* shows the first line Omnigent pasted, e.g. ``1. Yes``."""
    stripped = row.strip()
    shown = _collapse_ws(stripped[1:])
    return (
        stripped.startswith(">")
        and bool(shown and pasted)
        and (_collapse_ws(pasted).startswith(shown))
    )


def _agy_prompt_row_at(rows: list[str], index: int, *, opens_box: bool = False) -> bool:
    """
    Return whether ``rows[index]`` is agy's ``>`` prompt row.

    A numbered ``> 1. Yes`` row is a menu's cursor unless no menu key hints are drawn
    from it down and it opens agy's ruled box. A matching pasted line is not enough:
    an approval menu may replace the composer with the same text.

    :param rows: Screen rows.
    :param index: Row to check.
    :param opens_box: Whether the row is inside agy's ruled composer box.
    :returns: Whether the row is agy's prompt row.
    """
    stripped = rows[index].strip()
    if _AGY_UNFRAMED_PROMPT_RE.match(stripped):
        return True
    if not _AGY_MENU_CURSOR_RE.match(stripped) or any(
        hint in row for row in rows[index:] for hint in _AGY_MENU_KEY_HINTS
    ):
        return False
    return opens_box


def _agy_input_box_marker_at(rows: list[str], index: int, *, opens_box: bool = False) -> bool:
    """Return whether ``rows[index]`` is agy's prompt row, a paste placeholder or a scroll row."""
    line = rows[index]
    return bool(
        _agy_prompt_row_at(rows, index, opens_box=opens_box)
        or _AGY_PASTE_PLACEHOLDER_RE.search(line)
        or _AGY_SCROLL_INDICATOR_RE.match(line.strip())
    )


def _agy_composer_context_row(line: str) -> bool:
    """Recognize only agy's own status rows that can precede a composer prompt."""
    stripped = line.strip()
    return bool(
        _AGY_PASTE_PLACEHOLDER_RE.search(line)
        or _AGY_SCROLL_INDICATOR_RE.match(stripped)
        or stripped.startswith((_AGY_THINKING_ROW_PREFIX, _AGY_QUEUED_CHIP_PREFIX))
        or _AGY_GENERATING_ROW_RE.match(stripped)
        or _AGY_ACTIVITY_ROW_RE.match(stripped)
        or _AGY_INTERRUPTED_ROW_RE.match(stripped)
        or stripped.endswith(_AGY_SEND_IMMEDIATELY_HINT)
    )


def _agy_prompt_box(lines: list[str]) -> tuple[int, int, int] | None:
    """
    Find the bottom-most ruled box holding agy's ``>`` prompt.

    A tall draft can scroll the prompt row away, leaving its ``↑ 3 more lines`` row.

    :param lines: Screen rows.
    :returns: The indexes of the top rule, the bottom rule and the box's first prompt,
        placeholder or scroll row, or ``None`` when no composer is structurally visible
        (agy still booting, or a layout this detector does not know).
    """
    separator_indexes = [index for index, line in enumerate(lines) if _agy_separator_line(line)]
    for index in range(len(separator_indexes) - 2, -1, -1):
        top, bottom = separator_indexes[index], separator_indexes[index + 1]
        filled = [row for row in range(top + 1, bottom) if lines[row].strip()]
        for filled_index, row in enumerate(filled):
            earlier_rows = filled[:filled_index]
            opens_box = not earlier_rows or all(
                _agy_composer_context_row(lines[earlier]) for earlier in earlier_rows
            )
            if _agy_input_box_marker_at(lines, row, opens_box=opens_box):
                return top, bottom, row
    return None


def _agy_prompt_box_bounds(lines: list[str]) -> tuple[int, int] | None:
    """Return the indexes of the rules around the bottom-most box holding agy's ``>`` prompt."""
    box = _agy_prompt_box(lines)
    return None if box is None else (box[0], box[1])


def _agy_footer_rows(lines: list[str], box: tuple[int, int] | None) -> list[str]:
    """Return the stripped rows that can hold agy's footer.

    These are the rows under the prompt box, or the last few rows when no box is
    visible, so footer words in the transcript or a draft are never among them.
    """
    rows = [line.strip() for line in (lines if box is None else lines[box[1] + 1 :])]
    rows = [row for row in rows if row]
    return rows[-_AGY_FOOTER_ROWS:] if box is None else rows


def _agy_turn_running(pane: str) -> bool:
    """Return whether *pane* shows agy running a turn.

    The running footer (``esc to cancel`` or the queued-message hint) is the primary
    signal. Without it, an activity row beside the prompt box covers a footer that a
    narrow pane or status line hides, unless the idle footer shows. Both footers count
    only in agy's footer rows, so the transcript (e.g. agy reading this file) never does.
    Reading a turn as running is the cheap mistake: an idle Alt+M submits like Enter.
    """
    lines = pane.splitlines()
    box = _agy_prompt_box_bounds(lines)
    footer = _agy_footer_rows(lines, box)
    if any(marker in row for row in footer for marker in _AGY_RUNNING_FOOTER_MARKERS):
        return True
    if box is None or any(_AGY_IDLE_MARKER in row for row in footer):
        return False
    above = [line.strip() for line in lines[: box[0]] if line.strip()]
    above = above[-_AGY_ACTIVITY_WINDOW_ROWS:]
    # A bare label counts only right beside the composer, where no transcript is drawn.
    if (above and _AGY_GENERATING_ROW_RE.match(above[-1])) or (
        footer and _AGY_GENERATING_ROW_RE.match(footer[0])
    ):
        return True
    return any(_AGY_ACTIVITY_ROW_RE.match(row) for row in [*above, *footer])


def _agy_composer_ready(pane: str, *, pasted: str = "") -> bool:
    """Return whether agy's composer is mounted and can take a paste, idle or mid-turn.

    Accepts a structurally visible prompt box, so a footer replaced by a status line
    does not stall delivery, or the idle footer in agy's footer rows. A running footer
    counts only under an unframed ``>`` prompt row, never under a menu such as a tool
    approval. agy's trust menu is never ready, even when it is boxed like a composer.
    *pasted* is the first line Omnigent pasted, see :func:`_agy_prompt_row_at`.
    """
    if _agy_trust_prompt_shown(pane):
        return False
    lines = pane.splitlines()
    box = _agy_prompt_box_bounds(lines)
    if _agy_menu_on_screen(lines, box, pasted=pasted):
        return False
    if box is not None:
        return True
    rows = [line.strip() for line in lines if line.strip()]
    footer = rows[-_AGY_FOOTER_ROWS:]
    if any(_AGY_IDLE_MARKER in row for row in footer):
        return True
    for index in range(len(rows) - 1, len(rows) - 1 - len(footer), -1):
        if any(marker in rows[index] for marker in _AGY_RUNNING_FOOTER_MARKERS):
            return index > 0 and (
                _agy_prompt_row_at(rows, index - 1)
                or _agy_unframed_draft_row_at(rows, index - 1, pasted)
            )
    return False


def _agy_menu_on_screen(
    lines: list[str], box: tuple[int, int] | None, *, pasted: str = ""
) -> bool:
    """
    Return whether a menu that would take a submit key is drawn in or under agy's input box.

    A boxed approval shows ``> 1. Yes`` and ``2. No`` choices, and any menu can be drawn
    under a box still on screen, with a numbered cursor row or agy's key hints. Rows above
    the box are not read, since agy echoes earlier prompts there as ``> …`` rows.

    :param lines: Screen rows.
    :param box: Rules around agy's prompt box, or ``None`` when none is visible.
    :param pasted: First line of the message Omnigent pasted; a ``>`` row showing it is
        that message, not a menu's cursor.
    :returns: Whether such a menu is on screen.
    """
    bottom = lines[box[0] + 1 :] if box else lines[-_AGY_MENU_ROWS:]
    choices = [
        row
        for row in (line.strip() for line in bottom)
        if _AGY_APPROVAL_CHOICE_RE.match(row) and not _agy_shows_pasted_line(row, pasted)
    ]
    if len(choices) >= 2 and any(choice.startswith(">") for choice in choices):
        return True
    if box is not None:
        below = lines[box[1] + 1 :]
    else:
        prompt_rows = _agy_unframed_prompt_rows(lines, pasted=pasted)
        below = lines[prompt_rows[-1] + 1 :] if prompt_rows else []
    return any(
        _AGY_MENU_CURSOR_RE.match(row.strip()) or any(hint in row for hint in _AGY_MENU_KEY_HINTS)
        for row in below
    )


def _agy_input_box_showing(pane: str, *, pasted: str = "") -> bool:
    """Return whether agy's input box is on screen to type into, with no menu in or under it.

    *pasted* is the first line Omnigent pasted, see :func:`_agy_prompt_row_at`.
    """
    return (
        _agy_composer_ready(pane, pasted=pasted)
        and _agy_input_box_rows(pane, pasted=pasted) is not None
    )


def _agy_separator_line(line: str) -> bool:
    """Return whether *line* is one of agy's composer separator rules.

    Accepts a pure ``─`` rule (agy 1.0.14) and a box-decorated rule (corner/join
    glyphs) so a future agy that frames the composer is still detected, while an
    ordinary text/draft line (which carries non-box chars) never matches. A short
    dash run (< 8 rule chars) is not treated as a separator.
    """
    stripped = line.strip()
    if stripped.count(_AGY_SEPARATOR_CHAR) < 8:
        return False
    return all(char in _AGY_BOX_GLYPHS for char in stripped if not char.isspace())


def _collapse_ws(text: str) -> str:
    """Collapse all whitespace runs to single spaces for wrap-tolerant compares."""
    return " ".join(text.split())


def _needle_matches_candidates(needle: str, candidates: list[str]) -> bool:
    """Match one needle against composer lines, tolerating terminal word-wrap."""
    collapsed = _collapse_ws(needle)
    if not collapsed:
        return False
    for line in candidates:
        if needle in line or collapsed in _collapse_ws(line):
            return True
    joined_space = _collapse_ws(" ".join(candidates))
    joined_bare = _collapse_ws("".join(candidates))
    return bool(joined_space and collapsed in joined_space) or bool(
        joined_bare and collapsed in joined_bare
    )


def _draft_in_input_region(
    pane: str,
    needle: str,
    baseline_region: str,
    extra_needles: tuple[str, ...] = (),
) -> bool:
    """
    Return whether the pasted draft is still visible in agy's composer.

    The baseline region prevents matching the empty prompt or stale text that was
    already present before this paste. Candidate lines are normalized by removing
    agy's leading ``>`` prompt glyph.
    """
    region = _agy_input_region(pane)
    if region == baseline_region:
        return False
    candidates = _agy_draft_candidate_lines(region)
    if any(_AGY_PASTE_PLACEHOLDER_RE.search(line) for line in candidates):
        return True
    if any(_AGY_SCROLL_INDICATOR_RE.search(line) for line in candidates):
        return True
    needles = [needle.strip() if needle else "", *(n.strip() for n in extra_needles)]
    needles = [n for n in needles if n]
    if not needles:
        return bool(candidates)
    return any(_needle_matches_candidates(n, candidates) for n in needles)


def _is_agy_mode_placeholder(text: str) -> bool:
    """Whether *text* is one of agy's mode hints, whole or cut to fit a narrow pane."""
    shown = text.removesuffix("...")
    if shown == text:
        return text in _AGY_MODE_PLACEHOLDERS
    return " mode:" in shown and any(hint.startswith(shown) for hint in _AGY_MODE_PLACEHOLDERS)


def _agy_draft_candidate_lines(region: str) -> list[str]:
    """Return composer lines that can represent editable draft text.

    A line carrying agy's ``>`` prompt glyph is editable draft content and is
    kept verbatim (after the glyph is stripped), except agy's mode placeholder on an
    empty composer (:data:`_AGY_MODE_PLACEHOLDERS`), even when the user's own text
    contains a word like ``Generating`` or a footer phrase — otherwise a
    legitimate message would be filtered out and misread as "never rendered".
    Status/footer rows (idle/active/"Generating …") carry no ``>`` prompt, so the
    chrome filters apply only to those non-draft lines.
    """
    candidates: list[str] = []
    for raw_line in region.splitlines():
        line = raw_line.strip()
        if not line or line == ">":
            continue
        if line.startswith(">"):
            draft = line[1:].strip()
            if draft and not _is_agy_mode_placeholder(draft):
                candidates.append(draft)
            continue
        if _AGY_IDLE_MARKER in line or _agy_turn_running(line):
            continue
        if "Generating" in line:
            continue
        # A running turn's status rows can be drawn inside the box, e.g. a queued chip.
        if _AGY_ACTIVITY_ROW_RE.match(line) or line.startswith(_AGY_THINKING_ROW_PREFIX):
            continue
        candidates.append(line)
    return candidates


def _pane_identity(socket_path: str, tmux_target: str) -> tuple[str, str] | None:
    """
    Return the agy pane's process id and current directory, the workspace agy runs in.

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :returns: ``(pane_pid, workspace)``, e.g. ``("4242", "/Users/me/repo")``, or
        ``None`` when tmux cannot report them.
    """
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
                "#{pane_pid}\t#{pane_current_path}",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=_TMUX_SEND_TIMEOUT_S,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    pane_pid, _, workspace = proc.stdout.rstrip("\r\n").partition("\t")
    if not pane_pid.isdigit() or not workspace:
        return None
    return pane_pid, workspace


def _agy_trust_prompt_shown(pane: str) -> bool:
    """
    Return whether agy is waiting on its unanswered workspace-trust menu.

    The live menu replaces the composer at the bottom of the screen: the question,
    then its "Yes" choice or key hints, among the last rows. A composer box under the
    question, or a footer in agy's footer rows, means the transcript only quotes it.
    Footer words elsewhere, or a stale activity row above the menu, never hide it.

    :param pane: Captured pane text.
    :returns: ``True`` when the trust menu is the screen's live bottom rows.
    """
    lines = pane.splitlines()
    rows = [index for index, line in enumerate(lines) if line.strip()]
    rows = [index for index in rows if not _agy_separator_line(lines[index])]
    rows = rows[-_AGY_MENU_ROWS:]

    def text_from(start: int, end: int | None = None) -> str:
        return _collapse_ws(" ".join(lines[start:end]))

    # The last row where the question begins; it may wrap onto the rows after it.
    question = next(
        (index for index in reversed(rows) if _AGY_TRUST_PROMPT_MARKER in text_from(index)),
        None,
    )
    if question is None or not any(
        marker in text_from(question) for marker in _AGY_TRUST_MENU_CHOICE_MARKERS
    ):
        return False
    box = _agy_prompt_box_bounds(lines)
    if box is not None and box[1] < question:
        box = None  # an old box in the transcript above the menu
    if box is not None and box[0] > question:
        box_text = text_from(box[0] + 1, box[1])
        if not any(marker in box_text for marker in _AGY_TRUST_MENU_CHOICE_MARKERS):
            return False  # a composer under a quoted question
    footer = _agy_footer_rows(lines, box)
    footer_markers = (_AGY_IDLE_MARKER, *_AGY_RUNNING_FOOTER_MARKERS)
    return not any(marker in row for row in footer for marker in footer_markers)


def _note_if_agy_trust_prompt(
    bridge_dir: Path, socket_path: str, tmux_target: str, pane: str
) -> str | None:
    """
    Note agy's trust menu when *pane* shows it, so the user's answer can be recorded.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param pane: Pane text just captured.
    :returns: The folder the menu asks about (``"this workspace"`` when tmux cannot
        say), or ``None`` when the menu is not shown.
    """
    if not _agy_trust_prompt_shown(pane):
        return None
    identity = _pane_identity(socket_path, tmux_target)
    if identity is None:
        return "this workspace"
    pane_pid, workspace = identity
    _note_agy_trust_prompt(bridge_dir, workspace=workspace, pane_pid=pane_pid)
    return workspace


def _raise_if_agy_trust_prompt(
    bridge_dir: Path, socket_path: str, tmux_target: str, pane: str
) -> None:
    """
    Fail before sending keys that agy's trust menu would take as its answer.

    Notes the menu for the bridge so the user's own answer can be recorded later
    (see :func:`_record_observed_agy_trust_decision`).

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param pane: Pane text just captured.
    :returns: None.
    :raises RuntimeError: When agy is waiting on its workspace-trust menu.
    """
    workspace = _note_if_agy_trust_prompt(bridge_dir, socket_path, tmux_target, pane)
    if workspace is None:
        return
    raise RuntimeError(
        f"agy is asking whether to trust {workspace}; open this session's Terminal view "
        "and choose 'Yes, I trust this folder', then resend your message"
    )


def _wait_for_agy_prompt_ready(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    timeout_s: float,
    stop: threading.Event | None = None,
) -> None:
    """
    Best-effort wait until agy's input box is mounted.

    Polls ``capture-pane`` until :func:`_agy_composer_ready` holds: the idle
    footer, a running turn, or a structurally visible prompt box. Each means the
    input box can take a paste — agy accepts a mid-turn paste and the submit step
    sends it into the running turn — so neither a steer nor a footer replaced by a
    status line waits out the whole budget. Falls through after *timeout_s* rather
    than raising; the paste then re-reads the pane and refuses to type unless it
    shows agy's composer. The one exception is agy's workspace trust menu, which
    draws no footer; it is raised at once, not after the budget. A ready composer
    also settles a trust menu this bridge saw earlier. A failed capture is not ready.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param timeout_s: Maximum seconds to wait for a footer to render.
    :param stop: Set when the turn is interrupted, which ends the wait at once.
    :returns: None.
    :raises RuntimeError: When agy is waiting on its workspace-trust menu.
    """
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline and not (stop is not None and stop.is_set()):
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_stopped(stop)
        if pane is None:
            time.sleep(_TMUX_POLL_INTERVAL_S)
            continue
        _raise_if_agy_trust_prompt(bridge_dir, socket_path, tmux_target, pane)
        if _agy_composer_ready(pane):
            _record_observed_agy_trust_decision(bridge_dir, socket_path, tmux_target)
            return
        time.sleep(_TMUX_POLL_INTERVAL_S)


def _draft_left_composer(
    socket_path: str,
    tmux_target: str,
    *,
    needle: str,
    baseline_region: str,
    extra_needles: tuple[str, ...],
    timeout_s: float,
    stop: threading.Event | None = None,
) -> bool:
    """Poll until the submitted draft is gone from agy's composer, up to *timeout_s*."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        _raise_if_stopped(stop, submitted=True)
        pane = _capture_pane(socket_path, tmux_target)
        _raise_if_stopped(stop, submitted=True)
        if pane and not _draft_in_input_region(
            pane, needle, baseline_region, extra_needles=extra_needles
        ):
            return True
        time.sleep(_TMUX_POLL_INTERVAL_S)
    return False


def _type_first_submit_key(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    key: str,
    *,
    stop: threading.Event | None,
    fence_budget: AgyFenceWaitBudget | None = None,
) -> None:
    """
    Type the first submit key; a failure before tmux types it leaves the message unsent.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param key: The submit key, ``"Enter"`` or :data:`_AGY_STEER_KEY`.
    :param stop: Set when the turn is interrupted, or ``None``.
    :raises AgyMessageNotSentError: When the trust-menu note cannot be dropped first.
    :raises AgyDeliveryStoppedError: When *stop* is set before the key is typed.
    :raises RuntimeError: When tmux fails to type the key.
    """
    with _before_submit():
        _drop_agy_trust_note(bridge_dir)
        # Checked last, so a stop during any blocking probe before this key still counts.
        _raise_if_stopped(stop)
    _fenced_type_into_agy(
        bridge_dir,
        socket_path,
        "send-keys",
        "-t",
        tmux_target,
        key,
        stop=stop,
        fence_budget=fence_budget,
        draft=True,
    )


def _submit_and_verify(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    needle: str = "",
    baseline_region: str = "",
    draft_seen: bool = False,
    extra_needles: tuple[str, ...] = (),
    pasted: str = "",
    stop: threading.Event | None = None,
    fence_budget: AgyFenceWaitBudget | None = None,
) -> None:
    """
    Submit the pasted draft (Enter idle, Alt+M mid-turn), verifying by composer state.

    This mirrors the stronger Claude/Kiro native bridge contract. Footer text is
    only a readiness hint: it can change across agy builds, be truncated in narrow
    panes, or redraw independently from the editable draft. The reliable local
    submit signal is that the draft which was visible before Enter is no longer
    present in the live bottom composer region (for an empty needle this keys off
    the composer returning to the pre-paste baseline). If the same draft remains
    visible, Enter was likely folded into the paste burst and is re-sent within a
    bounded retry budget. ``inject_user_message_via_tui`` fails earlier when a
    text draft never renders into an idle composer.

    **Mid-turn steer.** When :func:`_agy_turn_running` sees a running turn, Enter
    would only queue the draft until agy finishes its current step, so
    :data:`_AGY_STEER_KEY` (Alt+M) sends it into the running turn instead.
    If a seen draft is still in the composer after :data:`_STEER_VERIFY_TIMEOUT_S`
    (an agy build without Alt+M), one Enter queues it as before. The function never
    re-sends beyond that or hard-fails — the forwarder is the system-of-record for
    whether the message registered as a ``USER_INPUT``.

    **Menus.** Every submit key needs agy's input box on screen, since a tool-approval
    menu in its place would take Enter as its highlighted choice. Enter also needs the
    draft on screen; a steer whose paste never showed gets only Alt+M. A seen draft's box
    is re-read for a short while first, since agy can draw a blank frame while redrawing.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param pasted: First line of the pasted message, see :func:`_agy_prompt_row_at`.
    :param stop: Set when the turn is interrupted; checked before each submit key.
    :returns: None.
    :raises AgyMessageNotSentError: When delivery stops before the first submit key.
    :raises AgyDeliveryStoppedError: When *stop* is set before the first submit key.
    :raises AgyDeliveryStoppedAfterSubmitError: When *stop* is set before a later one.
    :raises RuntimeError: When agy's trust menu or another screen without its input box
        is up or the pane cannot be read before a key, the agy TUI exits mid-submit, or
        the visible draft remains in the composer after :data:`_MAX_SUBMIT_ATTEMPTS`
        attempts.
    """
    with _before_submit():
        alive = _session_alive(socket_path, tmux_target)
        _raise_if_stopped(stop)
        if not alive:
            raise RuntimeError(
                "the agy terminal exited before the message could be submitted; "
                "restart the session"
            )
        # A submit key on agy's trust menu or a tool menu would answer its highlighted "Yes".
        pane = _pane_after_paste(
            bridge_dir,
            socket_path,
            tmux_target,
            draft_seen=draft_seen,
            needle=needle,
            baseline_region=baseline_region,
            extra_needles=extra_needles,
            pasted=pasted,
            stop=stop,
        )
        running = _agy_turn_running(pane)
        shown = _draft_in_input_region(pane, needle, baseline_region, extra_needles=extra_needles)
        if draft_seen and not shown:
            # The draft went without a key from Omnigent; something else on screen has the box.
            raise _AgyMessageMaybeSentError(
                "the pasted message left agy's input box before Omnigent sent it; "
                "check the Terminal before resending"
            )
        if not running and not shown:
            # A steer's paste never showed and the turn has ended; Enter needs the draft on screen.
            raise RuntimeError(
                "agy never showed the pasted message in its input box, so it was not sent; "
                "check the Terminal, clear agy's input box, then resend"
            )
    # Mid-turn steer: send the draft into the running turn with Alt+M (see the docstring).
    if running:
        _type_first_submit_key(
            bridge_dir,
            socket_path,
            tmux_target,
            _AGY_STEER_KEY,
            stop=stop,
            fence_budget=fence_budget,
        )
        if not draft_seen or _draft_left_composer(
            socket_path,
            tmux_target,
            needle=needle,
            baseline_region=baseline_region,
            extra_needles=extra_needles,
            timeout_s=_STEER_VERIFY_TIMEOUT_S,
            stop=stop,
        ):
            return
        # An agy build without Alt+M leaves the draft in place; Enter at least queues it.
        _raise_if_stopped(stop, submitted=True)
        pane = _pane_before_typing(
            bridge_dir,
            socket_path,
            tmux_target,
            unreadable=_UNREADABLE_AFTER_SUBMIT,
            no_input_box=_NO_INPUT_BOX_AFTER_SUBMIT,
            pasted=pasted,
        )
        _raise_if_stopped(stop, submitted=True)
        if _draft_in_input_region(pane, needle, baseline_region, extra_needles=extra_needles):
            _raise_if_stopped(stop, submitted=True)
            _fenced_type_into_agy(
                bridge_dir,
                socket_path,
                "send-keys",
                "-t",
                tmux_target,
                "Enter",
                stop=stop,
                fence_budget=fence_budget,
                submitted=True,
            )
        return
    # Only a screen read after the latest Enter shows what agy did with it.
    seen_after_enter: str | None = None
    for attempt in range(_MAX_SUBMIT_ATTEMPTS):
        # Re-check liveness each attempt: if the TUI exited between the paste and
        # now, every capture fails and the draft never clears — so fail
        # fast with the real cause instead of spinning the full budget and then
        # blaming paste-coalescing.
        alive = _session_alive(socket_path, tmux_target)
        _raise_if_stopped(stop, submitted=attempt > 0)
        if not alive:
            # Before the first Enter, agy cannot have recorded the message.
            exited = AgyMessageNotSentError if attempt == 0 else RuntimeError
            raise exited(
                "the agy terminal exited before the message could be submitted; "
                "restart the session"
            )
        if attempt:
            _raise_if_stopped(stop, submitted=True)
            pane = _pane_before_typing(
                bridge_dir,
                socket_path,
                tmux_target,
                unreadable=_UNREADABLE_AFTER_SUBMIT,
                no_input_box=_NO_INPUT_BOX_AFTER_SUBMIT,
                pasted=pasted,
            )
            _raise_if_stopped(stop, submitted=True)
            if not _draft_in_input_region(
                pane, needle, baseline_region, extra_needles=extra_needles
            ):
                return  # agy took the earlier Enter just after the last look
            _raise_if_stopped(stop, submitted=True)
            _fenced_type_into_agy(
                bridge_dir,
                socket_path,
                "send-keys",
                "-t",
                tmux_target,
                "Enter",
                stop=stop,
                fence_budget=fence_budget,
                submitted=True,
            )
        else:
            _type_first_submit_key(
                bridge_dir,
                socket_path,
                tmux_target,
                "Enter",
                stop=stop,
                fence_budget=fence_budget,
            )
        seen_after_enter = None
        deadline = time.monotonic() + _SUBMIT_VERIFY_TIMEOUT_S
        while time.monotonic() < deadline:
            alive = _session_alive(socket_path, tmux_target)
            _raise_if_stopped(stop, submitted=True)
            if not alive:
                raise RuntimeError(
                    "the agy terminal exited before the message could be submitted; "
                    "restart the session"
                )
            pane = _capture_pane(socket_path, tmux_target)
            _raise_if_stopped(stop, submitted=True)
            if pane:
                seen_after_enter = pane
                if not _draft_in_input_region(
                    pane, needle, baseline_region, extra_needles=extra_needles
                ):
                    return
            time.sleep(_TMUX_POLL_INTERVAL_S)
    if seen_after_enter is None:
        raise RuntimeError(_UNREADABLE_AFTER_SUBMIT)
    # agy may still read an Enter it was sent, so a draft on screen does not prove it unsent.
    raise RuntimeError(
        "agy did not accept the submitted message; the draft is still visible in the "
        "input box; check the Terminal before resending; "
        f"pane_tail:\n{_format_pane_debug_tail(seen_after_enter)}"
    )


def _account_verification_rejected(socket_path: str, tmux_target: str) -> bool:
    """
    Whether agy answered the submit with its account-verification notice.

    A verified submit only proves the draft left the composer, which is also true
    when agy swallows the turn during its startup eligibility check (see
    :data:`_AGY_VERIFYING_MARKER`). Distinguishes the two by watching for a
    running turn first, then requiring both the notice and the idle footer before
    retrying. The idle check prevents a stale notice from duplicating an accepted
    turn when agy's running footer is renamed or truncated.

    Fails open (returns ``False``) unless rejection is explicit within
    :data:`_VERIFY_PROBE_TIMEOUT_S`.

    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :returns: ``True`` when the turn was rejected and should be re-delivered.
    """
    deadline = time.monotonic() + _VERIFY_PROBE_TIMEOUT_S
    pane = ""
    while True:
        pane = _capture_pane(socket_path, tmux_target) or pane
        if _agy_turn_running(pane):
            return False
        if time.monotonic() >= deadline:
            return _AGY_VERIFYING_MARKER in pane.lower() and _AGY_IDLE_MARKER in pane
        time.sleep(_TMUX_POLL_INTERVAL_S)


@dataclass(frozen=True)
class _PastedDraft:
    """A draft pasted into agy's composer, with what :func:`_submit_and_verify` checks."""

    needle: str
    baseline_region: str
    draft_seen: bool
    extra_needles: tuple[str, ...]
    # The message's first line, which agy's prompt row shows, e.g. ``1. run the tests``.
    pasted: str


def _paste_and_submit(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    content: str,
    stop: threading.Event | None = None,
    fence_budget: AgyFenceWaitBudget | None = None,
) -> None:
    """
    Paste *content* into agy's empty input box through a tmux buffer, and submit it.

    One delivery attempt, factored out of :func:`inject_user_message_via_tui` so
    a turn agy rejected while verifying the account can be re-delivered verbatim.
    Re-reads the pane before typing, since the readiness wait may have given up or
    agy's trust menu may have appeared after it, and types only into agy's composer.

    :param bridge_dir: Native Antigravity bridge directory (holds the temp paste
        file).
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param content: User text to deliver. Must be non-empty.
    :param stop: Set when the turn is interrupted; checked before the paste, while it
        renders, and before each submit key. A stop after the paste leaves the draft in
        agy's input box.
    :returns: None.
    :raises AgyMessageNotSentError: When delivery stops before the submit key.
    :raises AgyDeliveryStoppedError: When *stop* is set before the paste.
    :raises AgyDeliveryStoppedWithDraftError: When *stop* is set after the paste was
        typed, before the submit.
    :raises RuntimeError: When the pane cannot be read, shows agy's workspace-trust
        menu or no composer, the TUI has exited, a tmux command fails, the pasted
        draft never renders, or the submit never starts a turn.
    """
    with _before_submit():
        _raise_if_stopped(stop)
        draft = _paste_draft(
            bridge_dir,
            socket_path,
            tmux_target,
            content=content,
            stop=stop,
            fence_budget=fence_budget,
        )
    try:
        _submit_and_verify(
            bridge_dir,
            socket_path,
            tmux_target,
            needle=draft.needle,
            baseline_region=draft.baseline_region,
            draft_seen=draft.draft_seen,
            extra_needles=draft.extra_needles,
            pasted=draft.pasted,
            stop=stop,
            fence_budget=fence_budget,
        )
    except AgyDeliveryStoppedError as exc:
        # The paste was typed, so a re-run would find this message in agy's input box.
        raise AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT) from exc


def _agy_unframed_draft_row_at(lines: list[str], index: int, pasted: str) -> bool:
    """
    Return whether ``lines[index]`` is agy's unframed prompt row showing a numbered *pasted* line.

    Without rules, ``> 1. run the tests`` reads like a menu's cursor row. It counts as the
    prompt row only when it shows the line Omnigent just pasted, is not shaped like an
    approval's ``1. Yes`` or ``1. No`` choice, and agy's footer follows it with nothing
    between but that line wrapped. Any other row, such as a menu's ``2. Always allow``,
    or a menu key hint below it, keeps it a menu's cursor.

    :param lines: Screen rows.
    :param index: Row to check.
    :param pasted: First line of the message Omnigent pasted, or ``""`` before a paste.
    :returns: Whether the row is agy's prompt row holding the pasted line.
    """
    stripped = lines[index].strip()
    if (
        not _AGY_MENU_CURSOR_RE.match(stripped)
        or _AGY_APPROVAL_CHOICE_RE.match(stripped)
        or not _agy_shows_pasted_line(stripped, pasted)
        or any(hint in row for row in lines[index:] for hint in _AGY_MENU_KEY_HINTS)
    ):
        return False
    footer_markers = (_AGY_IDLE_MARKER, *_AGY_RUNNING_FOOTER_MARKERS)
    shown = stripped[1:]
    for line in lines[index + 1 :]:
        row = line.strip()
        if any(marker in row for marker in footer_markers):
            return True
        shown = f"{shown} {row}"
        if row and not _collapse_ws(pasted).startswith(_collapse_ws(shown)):
            return False
    return False


def _agy_unframed_prompt_rows(lines: list[str], *, pasted: str = "") -> list[int]:
    """
    Return the indexes of agy's ``>`` prompt rows on a screen drawn without rules.

    :param lines: Screen rows.
    :param pasted: First line of the message Omnigent pasted, see
        :func:`_agy_unframed_draft_row_at`.
    :returns: The prompt rows' indexes, top to bottom.
    """
    return [
        index
        for index in range(len(lines))
        if _agy_prompt_row_at(lines, index) or _agy_unframed_draft_row_at(lines, index, pasted)
    ]


def _agy_input_box_rows(pane: str, *, pasted: str = "") -> str | None:
    """
    Return the rows of agy's input box that can hold a draft: its prompt row and below.

    In a framed box the rows start at the first prompt, paste-placeholder or scroll row,
    so status rows agy draws above the prompt, such as a queued message, are left out.

    :param pane: Pane text.
    :param pasted: First line of the message Omnigent pasted, see
        :func:`_agy_unframed_draft_row_at`.
    :returns: The box rows, or ``None`` when no prompt row is visible.
    """
    lines = pane.splitlines()
    box = _agy_prompt_box(lines)
    if box is not None:
        return "\n".join(lines[box[2] : box[1]])
    prompt_rows = _agy_unframed_prompt_rows(lines, pasted=pasted)
    if not prompt_rows:
        return None
    footer_markers = (_AGY_IDLE_MARKER, *_AGY_RUNNING_FOOTER_MARKERS)
    rows: list[str] = []
    for line in lines[prompt_rows[-1] :]:
        if any(marker in line for marker in footer_markers):
            break
        rows.append(line)
    return "\n".join(rows)


def _redact_wrapped_rows(rows: list[str]) -> list[str]:
    """
    Redact emails and secret shapes in *rows*, including ones agy wrapped onto the next row.

    A wrap can split a secret from its label or cut a token in two, so each pattern runs
    over the rows joined with spaces and joined without, and the matched characters are
    redacted in the rows they came from. Any run of 20 or more non-space characters
    counts as a secret too, since it may be a token of a shape the patterns lack.

    :param rows: Draft rows without agy's prompt glyph or indent.
    :returns: The rows, each run of secret characters replaced by ``[REDACTED]``.
    """
    secret = [[False] * len(row) for row in rows]
    for separator in (" ", ""):
        joined = ""
        origin: list[tuple[int, int] | None] = []
        for row_index, row in enumerate(rows):
            if row_index:
                joined += separator
                origin.extend([None] * len(separator))
            joined += row
            origin.extend((row_index, column) for column in range(len(row)))
        for pattern in (_EMAIL_RE, *_SECRET_RES, _DRAFT_QUOTE_LONG_RUN_RE):
            for match in pattern.finditer(joined):
                for position in range(match.start(), match.end()):
                    if (row_column := origin[position]) is not None:
                        secret[row_column[0]][row_column[1]] = True
    redacted: list[str] = []
    for row, flags in zip(rows, secret, strict=True):
        parts: list[str] = []
        for column, char in enumerate(row):
            if not flags[column]:
                parts.append(char)
            elif column == 0 or not flags[column - 1]:
                parts.append("[REDACTED]")
        redacted.append("".join(parts))
    return redacted


def _quote_draft_opening(rows: list[str]) -> str:
    """Quote a refused draft's opening words, redacted, so the person can find it."""
    first = _redact_wrapped_rows(rows)[0]
    if len(first) <= _DRAFT_QUOTE_CHARS:
        opening = first
    else:
        cut = first.rfind(" ", 0, _DRAFT_QUOTE_CHARS)
        opening = first[: cut if cut > 0 else _DRAFT_QUOTE_CHARS]
    return opening + ("…" if opening != first or len(rows) > 1 else "")


def _pane_with_empty_input_box(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    pane: str,
    *,
    stop: threading.Event | None = None,
) -> str:
    """
    Return agy's pane once its input box shows no draft, without typing anything.

    A draft is never cleared: agy would submit it with the message, and the clearing
    keys are bound to other actions, Ctrl+K to approving a waiting sub-agent's step.
    agy may still be redrawing a box it just emptied, so the box is read again for up
    to :data:`_DRAFT_RECHECK_TIMEOUT_S` before a draft still in it is refused.

    :param bridge_dir: Native Antigravity bridge directory.
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param pane: A pane :func:`_pane_before_typing` read, which shows agy's input box.
    :returns: The pane with an empty input box.
    :raises AgyMessageNotSentError: When a draft is still in agy's input box at the deadline.
    :raises RuntimeError: When the pane cannot be read, shows agy's trust menu, or no
        longer shows agy's input box.
    """
    deadline = time.monotonic() + _DRAFT_RECHECK_TIMEOUT_S
    while True:
        _raise_if_stopped(stop)
        draft_rows = _agy_draft_candidate_lines(_agy_input_box_rows(pane) or "")
        if not draft_rows:
            return pane
        if time.monotonic() >= deadline:
            raise AgyExistingDraftError(
                "agy's input box still holds an earlier draft; open the Terminal and clear it "
                "(or press Enter there to send it) before sending another message. "
                f"It shows: {_quote_draft_opening(draft_rows)}"
            )
        time.sleep(_TMUX_POLL_INTERVAL_S)
        pane = _pane_before_typing(bridge_dir, socket_path, tmux_target)
        _raise_if_stopped(stop)


def _paste_draft(
    bridge_dir: Path,
    socket_path: str,
    tmux_target: str,
    *,
    content: str,
    stop: threading.Event | None = None,
    fence_budget: AgyFenceWaitBudget | None = None,
) -> _PastedDraft:
    """
    Paste *content* into agy's empty input box through a tmux buffer, without submitting it.

    :param bridge_dir: Native Antigravity bridge directory (holds the temp paste file).
    :param socket_path: tmux server socket path.
    :param tmux_target: tmux pane target.
    :param content: User text to paste. Must be non-empty.
    :param stop: Set when the turn is interrupted; checked while the paste renders.
    :returns: The pasted draft.
    :raises AgyMessageNotSentError: When agy's input box still holds an earlier draft.
    :raises AgyDeliveryStoppedWithDraftError: When *stop* is set while the paste renders.
    :raises RuntimeError: When the pane cannot be read, shows agy's workspace-trust
        menu or no composer, a tmux command fails, or the pasted draft never renders.
    """
    pane = _pane_before_typing(bridge_dir, socket_path, tmux_target)
    _raise_if_stopped(stop)
    # No clearing keys: agy's chat view binds Ctrl+K to approving a waiting sub-agent's step.
    empty_pane = _pane_with_empty_input_box(bridge_dir, socket_path, tmux_target, pane, stop=stop)
    _raise_if_stopped(stop)
    baseline_region = _agy_input_region(empty_pane)
    # ``delete=False`` + name captured BEFORE the write, so a write failure still
    # leaves a path the finally can unlink (no leaked temp file in the bridge dir).
    paste_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=bridge_dir, prefix="paste_", suffix=".bin", delete=False
        ) as paste_file:
            paste_path = paste_file.name
            # Trailing newline absorbs any trailing backslash so it can't escape Enter.
            paste_file.write(_paste_payload_bytes(content + "\n"))
        _raise_if_stopped(stop)
        _run_tmux(socket_path, "load-buffer", "-b", _PASTE_BUFFER, paste_path)
        _raise_if_stopped(stop)
        _fenced_type_into_agy(
            bridge_dir,
            socket_path,
            "paste-buffer",
            "-p",  # bracketed-paste markers — the TUI keeps newlines as data
            "-d",  # drop the buffer after pasting (no stale copies server-side)
            "-b",
            _PASTE_BUFFER,
            "-t",
            tmux_target,
            stop=stop,
            fence_budget=fence_budget,
        )
    finally:
        if paste_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(paste_path)
    if stop is not None and stop.is_set():
        raise AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT)
    # Wait until the paste is visibly committed to the input box before Enter, so
    # the submit is not folded into the paste burst (see _submit_and_verify). This
    # runs for EVERY message — including short ones with no stable needle — so a
    # paste that never lands in the composer is caught rather than submitted blind
    # (``_draft_in_input_region`` keys off composer change when the needle is "").
    needles = _submit_needles(content)
    needle = needles[0] if needles else ""
    extra_needles = tuple(needles[1:]) if len(needles) > 1 else ()
    pasted = content.replace("\r\n", "\n").replace("\r", "\n").split("\n", 1)[0]
    # A mid-turn steer (agy already running a turn) is delivered best-effort: agy
    # may not surface the draft in the composer the same way an idle turn does,
    # so a non-render is NOT a swallowed message here.
    # The render hard-fail below is for the idle/sequential case, where a paste
    # that never lands in the composer (e.g. eaten by an unhooked modal such as
    # the first-run trust gate) must fail loudly instead of vanishing.
    mid_turn = _agy_turn_running(_capture_pane(socket_path, tmux_target) or "")
    if stop is not None and stop.is_set():
        raise AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT)
    draft_seen = False
    last_commit_pane = ""
    commit_deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
    while time.monotonic() < commit_deadline:
        if stop is not None and stop.is_set():
            # The paste was typed, so the message may sit in agy's box even if not yet shown.
            raise AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT)
        commit_pane = _capture_pane(socket_path, tmux_target)
        if stop is not None and stop.is_set():
            raise AgyDeliveryStoppedWithDraftError(_STOPPED_WITH_DRAFT)
        last_commit_pane = commit_pane or last_commit_pane
        if commit_pane is not None and _draft_in_input_region(
            commit_pane, needle, baseline_region, extra_needles=extra_needles
        ):
            draft_seen = True
            break
        time.sleep(_TMUX_POLL_INTERVAL_S)
    if not draft_seen and not mid_turn:
        if _agy_turn_running(last_commit_pane):
            # agy may have taken the paste itself as a submitted turn.
            raise _AgyMessageMaybeSentError(
                "agy started a turn without showing the pasted message in its input box; "
                "check the Terminal before resending"
            )
        raise RuntimeError(
            "agy did not render the pasted message in its input box before submit; "
            f"pane_tail:\n{_format_pane_debug_tail(last_commit_pane)}"
        )
    time.sleep(_PASTE_SETTLE_S)
    return _PastedDraft(needle, baseline_region, draft_seen, extra_needles, pasted)


def inject_user_message_via_tui(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = _TMUX_READY_TIMEOUT_S,
    stop: threading.Event | None = None,
    fence_budget: AgyFenceWaitBudget | None = None,
) -> None:
    """
    Deliver a user message into the agy TUI via a tmux bracketed paste + submit key.

    The executor's delivery path for EVERY web/mobile turn (sequential and
    mid-turn steer): a turn delivered over agy's connect-RPC ``SendAgentMessage``
    is recorded as a ``SYSTEM_MESSAGE`` the forwarder would not mirror, whereas
    typing into the TUI creates a real ``USER_INPUT`` step the forwarder mirrors
    in order. On a fresh session this also creates agy's conversation (agy mints
    its id only after processing a turn), which the forwarder then discovers.

    Steps: wait for the advertised tmux target and the agy input box (idle OR a
    running turn — agy accepts a mid-turn paste), then deliver via
    :func:`_paste_and_submit` (refuse a box that still holds a draft, stream the
    content through a named tmux buffer, wait for the draft to render, submit and
    verify it left the live composer).

    **Account-verification re-delivery.** A verified submit does not prove a turn
    started: agy also consumes a turn submitted before its startup eligibility
    check settles and answers with a notice instead (see
    :data:`_AGY_VERIFYING_MARKER`). Delivery therefore re-sends the message while
    that notice is agy's answer, bounded by :data:`_VERIFY_RETRY_TIMEOUT_S`, so a
    programmatic first turn is not silently lost.

    :param bridge_dir: Native Antigravity bridge directory holding ``tmux.json``.
    :param content: User text from the web UI. Must be non-empty.
    :param timeout_s: Total readiness budget, shared across the two gates
        (``tmux.json`` advertised, then the input box mounted) so the worst case
        is one ``timeout_s``, not two stacked. Does NOT cover the
        account-verification re-delivery budget.
    :param stop: Set when the turn is interrupted; checked while waiting for agy's input
        box, before each paste, each submit key, and each re-delivery, so a pending stop
        keeps the message unsent.
    :param fence_budget: Shared allowance for time spent waiting on delivery fences.
    :returns: None.
    :raises AgyMessageNotSentError: When delivery stops before any submit key reached
        agy, e.g. on its workspace-trust menu, so agy cannot have recorded the message.
    :raises AgyDeliveryStoppedError: When *stop* is set before a submit.
    :raises AgyDeliveryStoppedAfterSubmitError: When *stop* is set after one.
    :raises RuntimeError: When the tmux target is never advertised, the pane cannot be
        read or shows no composer, agy is waiting on its workspace-trust menu, the agy
        TUI has exited, a tmux command fails, the submit never starts a turn, or agy
        keeps rejecting the message while verifying the account.
    """
    if not content:
        raise RuntimeError("antigravity-native TUI injection requires non-empty content")
    if fence_budget is None:
        fence_budget = AgyFenceWaitBudget(_RPC_CALL_TIMEOUT_S + 1.0)
    # One shared deadline across both readiness gates: the prompt-ready gate gets
    # only the budget the tmux-target gate did not consume, capping total
    # readiness latency at timeout_s (the gates were previously each given a full
    # timeout_s, so a stuck launch cost 2x before delivery even began).
    deadline = time.monotonic() + timeout_s
    with _before_submit():
        info = _wait_for_tmux_info(bridge_dir, timeout_s=timeout_s, stop=stop)
        socket_path = info["socket_path"]
        tmux_target = info["tmux_target"]
        # Fast-fail if the TUI already exited: otherwise the readiness gate polls a
        # dead pane for the full timeout and the web message is silently lost. A clear
        # error lets the executor surface an ExecutorError so the UI can say "restart".
        if not _session_alive(socket_path, tmux_target):
            raise RuntimeError(
                "the agy terminal is no longer running (the TUI exited); restart the session"
            )
        _wait_for_agy_prompt_ready(
            bridge_dir,
            socket_path,
            tmux_target,
            timeout_s=max(0.0, deadline - time.monotonic()),
            stop=stop,
        )
    # Deliver, then re-deliver for as long as agy keeps answering with its
    # account-verification notice (see ``_account_verification_rejected``). The
    # happy path costs one extra pane capture: a started turn is detected on the
    # first poll and returns immediately.
    retry_deadline = time.monotonic() + _VERIFY_RETRY_TIMEOUT_S
    submitted = False
    while True:
        _raise_if_stopped(stop, submitted=submitted)
        try:
            _paste_and_submit(
                bridge_dir,
                socket_path,
                tmux_target,
                content=content,
                stop=stop,
                fence_budget=fence_budget,
            )
        except AgyMessageNotSentError as exc:
            if not submitted:
                raise
            # agy took an earlier submit while verifying and may have recorded it.
            _raise_if_stopped(stop, submitted=True)
            raise RuntimeError(str(exc)) from exc
        submitted = True
        if not _account_verification_rejected(socket_path, tmux_target):
            return
        if time.monotonic() >= retry_deadline:
            raise RuntimeError(
                "agy is still verifying the Antigravity account and rejected the message "
                f"for {_VERIFY_RETRY_TIMEOUT_S:.0f}s; the turn was not started"
            )
        _logger.info(
            "agy rejected the turn while verifying the account; re-delivering in %.0fs",
            _VERIFY_RETRY_INTERVAL_S,
        )
        (stop or threading.Event()).wait(_VERIFY_RETRY_INTERVAL_S)


def send_interaction_keys_via_tui(
    bridge_dir: Path,
    *keys: str,
) -> None:
    """
    Send raw key arguments to the agy TUI pane to answer its in-process prompt.

    RPC and terminal prompt state can diverge. Callers must confirm the same
    interaction is still waiting before sending post-RPC dismissal keys: a
    closed prompt would accept those keys as a new chat message. Clients whose
    trajectory is already DONE while their terminal prompt remains open need
    manual dismissal; the RPC state cannot safely distinguish that stale menu
    from an active composer.

    Each argument is a tmux ``send-keys`` key argument — a bare ``"1"`` / ``"4"``
    selects a numbered option, ``"Enter"`` confirms, ``"Escape"`` cancels — sent
    in order as ONE ``send-keys`` invocation so the digit and its Enter cannot be
    reordered or split across the pane's input handling. Keys are interpreted by
    tmux (no ``-l``), so named keys like ``Enter`` / ``Escape`` work.

    Refuses while agy's workspace-trust menu is up, or when the pane cannot be read
    to rule it out: ``("1", "Enter")`` would answer it "Yes, I trust this folder" on
    the user's behalf.

    :param bridge_dir: Native Antigravity bridge directory holding ``tmux.json``.
    :param keys: Ordered tmux key arguments, e.g. ``("1", "Enter")`` to approve.
    :returns: None.
    :raises RuntimeError: When the tmux target is not advertised, the agy TUI has
        exited, the pane cannot be read, agy is waiting on its workspace-trust menu,
        or the ``send-keys`` invocation fails.
    """
    if not keys:
        raise RuntimeError("antigravity-native TUI selection requires at least one key")
    info = read_tmux_info(bridge_dir)
    if info is None:
        raise RuntimeError(
            "antigravity-native tmux target not advertised (is the agy terminal running?)"
        )
    socket_path = info["socket_path"]
    tmux_target = info["tmux_target"]
    if not _session_alive(socket_path, tmux_target):
        raise RuntimeError(
            "the agy terminal is no longer running (the TUI exited); restart the session"
        )
    _pane_before_typing(bridge_dir, socket_path, tmux_target, interaction=True)
    _type_into_agy(bridge_dir, socket_path, "send-keys", "-t", tmux_target, *keys)


def interrupt_turn_via_tui(
    bridge_dir: Path,
    *,
    timeout_s: float = 2.0,
    should_send: Callable[[], bool] | None = None,
    interrupted_at: str | None = None,
    deadline: float | None = None,
    wait_for_running: bool = True,
) -> bool:
    """Cancel the bridge's running cascade over RPC, never through terminal keys.

    :param wait_for_running: Pass True only while a submitted turn may not have
        started yet. When False, an idle agy with nothing running confirms at once.
    """
    from omnigent.harnesses.antigravity_native.interrupt import stop_running_agy_turn

    return (
        stop_running_agy_turn(
            bridge_dir,
            deadline=deadline if deadline is not None else time.monotonic() + max(0.0, timeout_s),
            wait_for_running=wait_for_running,
            idle_stop_confirmed=not wait_for_running,
            interrupted_at=interrupted_at,
            should_cancel=should_send,
        )
        is not None
    )


def native_input_ready(session_id: str, instance: TerminalInstance) -> bool:
    """Provider ``input_ready_probe``: agy's composer is mounted (idle or mid-turn).

    Like the message-delivery readiness check, it notes agy's trust menu and records
    an answer the user gives in the attached terminal once the composer appears.

    :param session_id: Omnigent conversation id (unused; the pane is enough).
    :param instance: The live terminal; the watcher already captured its pane.
    """
    del session_id
    pane = instance.last_pane_text() or ""
    bridge_dir = _bridge_dir_from_agy_args(instance.args)
    socket_path = str(instance.socket_path)
    if bridge_dir is not None and _note_if_agy_trust_prompt(
        bridge_dir, socket_path, instance.tmux_target, pane
    ):
        return False
    if not _agy_composer_ready(pane):
        return False
    if bridge_dir is not None:
        _record_observed_agy_trust_decision(bridge_dir, socket_path, instance.tmux_target)
    return True


def _bridge_dir_from_agy_args(args: list[str]) -> Path | None:
    """Return the bridge directory named by an agy launch's leading ``--gemini_dir``."""
    for arg in args:
        if arg.startswith("--gemini_dir="):
            gemini_dir = Path(arg.partition("=")[2])
            bridge_dir = gemini_dir.parent.parent
            return bridge_dir if agy_gemini_dir(bridge_dir) == gemini_dir else None
    return None
