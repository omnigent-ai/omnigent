"""Persistent session settings with Cursor's chat store kept in the user's config root."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path

from omnigent._platform import link_directory
from omnigent.native.native_bridge_common import (
    bridge_dir_preparation_lock,
    native_bridge_data_dir,
)

_SHARED_CONFIG_FILES = ("permissions.json",)
_COPY_CONFIG_FILES = ("cli-config.json", "statsig-cache.json", "acp-config.json")


def cursor_config_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolve Cursor's config root, including explicit and XDG overrides."""
    environ = os.environ if env is None else env
    configured = environ.get("CURSOR_CONFIG_DIR", "")
    if configured.strip():
        return Path(os.path.abspath(configured))
    xdg_config = environ.get("XDG_CONFIG_HOME", "")
    if xdg_config.strip():
        return Path(os.path.abspath(xdg_config)) / "cursor"
    home = environ.get("USERPROFILE" if os.name == "nt" else "HOME") if env is not None else None
    return Path(home or Path.home()) / ".cursor"


def session_cursor_config_dir(session_id: str) -> Path:
    """Return the durable config path using the native Codex session-key convention."""
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    return native_bridge_data_dir() / "cursor-native" / digest / "cursor-config"


def _seed_file(source: Path, target: Path) -> None:
    """Publish a private seed atomically; callers hold the session preparation lock."""
    if target.exists() or target.is_symlink():
        return
    try:
        content = source.read_bytes()
    except FileNotFoundError:
        content = b"{}\n" if target.name == "cli-config.json" else None
    if content is None:
        return
    descriptor, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _link_chats(source: Path, target: Path) -> None:
    """Share the live SQLite tree, using a junction on Windows without symlink privileges."""
    source.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        try:
            shared = target.samefile(source)
        except OSError:
            shared = False
        if not shared:
            raise RuntimeError(f"Cursor chats must remain shared with {source}: {target}")
        return
    try:
        link_directory(target, source)
    except OSError as exc:
        raise RuntimeError(
            f"Cannot share Cursor chats at {target}; enable symlinks or junctions"
        ) from exc


def prepare_cursor_config_env(
    session_id: str, *, env: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Isolate model/effort settings without redirecting HOME, auth or CURSOR_DATA_DIR.

    An explicit CURSOR_CONFIG_DIR is the source, just as an explicit CODEX_HOME
    supplies native Codex's private homes. Existing session settings survive every
    preparation. Auth uses platform-specific paths independent of this directory.
    """
    from omnigent.inner.terminal import terminal_pane_environment

    # Auxiliary CLI probes get the same credential boundary as the native TUI.
    environ = terminal_pane_environment(inherit_env=env is None, env=env or {}, env_unset=())
    source = cursor_config_dir(environ)
    target = session_cursor_config_dir(session_id)
    # Nested launches can inherit an Omnigent session's config. Its chats link
    # leads back to the original user root, including custom/XDG config roots.
    if (
        source.name == "cursor-config"
        and source.parent.parent == target.parent.parent
        and (source / "chats").exists()
    ):
        source = (source / "chats").readlink().parent
    with bridge_dir_preparation_lock(target.parent):
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        os.chmod(target, 0o700)
        config = target / "cli-config.json"
        if config.is_symlink():
            raise RuntimeError(f"Cursor session settings must be a private file: {config}")
        _link_chats(source / "chats", target / "chats")
        # Cursor atomically replaces caches and ACP model choices, so seed them privately.
        for filename in _COPY_CONFIG_FILES:
            _seed_file(source / filename, target / filename)
        for filename in _SHARED_CONFIG_FILES:
            link = target / filename
            if link.exists() or link.is_symlink():
                continue
            try:
                link.symlink_to(source / filename)
            except OSError:
                # These are optional settings/caches, unlike the live chat tree.
                _seed_file(source / filename, link)
    environ["CURSOR_CONFIG_DIR"] = str(target)
    return environ
