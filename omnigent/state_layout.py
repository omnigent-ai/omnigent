"""Where Omnigent keeps its per-user files.

Two layouts exist:

* **Single tree:** everything under one directory. Used when
  ``OMNIGENT_DATA_DIR`` is set, and for installs that already have
  ``~/.omnigent``.
* **XDG:** config, data, state and cache in their own base directories. Used
  for installs that start without ``~/.omnigent``.

This module only imports the standard library and ``omnigent._platform`` so any
other module can use it without an import cycle. The desktop app, the VS Code
extension, the Slack integration, the terminal UI SDK and the shell scripts
carry their own copy of these rules; change them together.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from omnigent._platform import IS_POSIX

DATA_DIR_ENV_VAR = "OMNIGENT_DATA_DIR"
_APP_DIR_NAME = "omnigent"
_LEGACY_DIR_NAME = ".omnigent"
# The CLI moves these to ``~/.omnigent`` on first run, so they select that layout too.
_PRE_RENAME_DIR_NAMES = (".omnigents", ".omniagents")


def _xdg_dir(
    variable: str,
    *default: str,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return Omnigent's directory below one XDG base directory.

    The specification says to ignore a base directory that is not absolute.
    """
    value = (os.environ if environ is None else environ).get(variable, "")
    base = Path(value) if os.path.isabs(value) else (home or Path.home()).joinpath(*default)
    return base / _APP_DIR_NAME


def _xdg_config_dir(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    return _xdg_dir("XDG_CONFIG_HOME", ".config", environ=environ, home=home)


def _xdg_data_dir(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    return _xdg_dir("XDG_DATA_HOME", ".local", "share", environ=environ, home=home)


def legacy_dir() -> Path:
    """Return ``~/.omnigent``, whether or not it exists."""
    return Path.home() / _LEGACY_DIR_NAME


def _has_xdg_data(environ: Mapping[str, str] | None, home: Path | None) -> bool:
    """Return whether the XDG data directory shows an XDG install.

    It does not when ``OMNIGENT_DATA_DIR`` points at it: an older install can be
    set up that way while its config is still in ``~/.omnigent``.
    """
    data = _xdg_data_dir(environ, home)
    override = (os.environ if environ is None else environ).get(DATA_DIR_ENV_VAR)
    return os.path.isdir(data) and not (override and Path(override).expanduser() == data)


def uses_legacy_layout(environ: Mapping[str, str] | None = None, home: Path | None = None) -> bool:
    """Return whether the default location is ``~/.omnigent``.

    An existing XDG install wins over ``~/.omnigent``. Project config and
    uploads are written to ``<cwd>/.omnigent``, so working in the home directory
    can create that directory later, and it must not hide the XDG files.
    The config and cache directories alone do not count as an XDG install:
    ``~/.config/omnigent/azure-devops`` and ``~/.cache/omnigent`` also exist
    next to ``~/.omnigent``.

    :param environ: Another process's environment; ``None`` uses this one's.
    :param home: That process's home directory; ``None`` uses this one's.
    """
    if not IS_POSIX:
        return True
    if _has_xdg_data(environ, home) or os.path.isfile(
        _xdg_config_dir(environ, home) / "config.yaml"
    ):
        return False
    home = home or Path.home()
    # Decided before the directory exists, or config would move once the first
    # process creates it.
    override = (os.environ if environ is None else environ).get(DATA_DIR_ENV_VAR)
    if override and Path(override).expanduser() == home / _LEGACY_DIR_NAME:
        return True
    return any(os.path.isdir(home / name) for name in (_LEGACY_DIR_NAME, *_PRE_RENAME_DIR_NAMES))


def single_tree() -> Path | None:
    """Return the directory holding everything, or ``None`` for the XDG layout."""
    if override := os.environ.get(DATA_DIR_ENV_VAR):
        return Path(override).expanduser()
    return legacy_dir() if uses_legacy_layout() else None


def default_config_dir() -> Path:
    """Return the config directory used when ``OMNIGENT_CONFIG_HOME`` is unset.

    ``OMNIGENT_DATA_DIR`` does not move config.
    """
    return legacy_dir() if uses_legacy_layout() else _xdg_config_dir()


def default_data_dir(environ: Mapping[str, str] | None = None, home: Path | None = None) -> Path:
    """Return the data directory used when ``OMNIGENT_DATA_DIR`` is unset.

    Takes the same optional arguments as :func:`uses_legacy_layout`.
    """
    if uses_legacy_layout(environ, home):
        return (home or Path.home()) / _LEGACY_DIR_NAME
    return _xdg_data_dir(environ, home)


def data_dir() -> Path:
    """Return the directory for the database, credentials and session files."""
    return single_tree() or _xdg_data_dir()


def state_dir() -> Path:
    """Return the directory for logs, crash reports and other diagnostics."""
    return single_tree() or _xdg_dir("XDG_STATE_HOME", ".local", "state")


def cache_dir() -> Path:
    """Return the directory for files Omnigent can rebuild on its own."""
    tree = single_tree()
    return tree / "cache" if tree else _xdg_dir("XDG_CACHE_HOME", ".cache")


def layout_env() -> dict[str, str]:
    """Return variables that make a child process resolve the same directories.

    For children started with a filtered or changed environment.
    """
    tree = single_tree()
    if tree is not None:
        return {DATA_DIR_ENV_VAR: os.path.abspath(tree)}
    return {
        "XDG_CONFIG_HOME": str(_xdg_config_dir().parent),
        "XDG_DATA_HOME": str(_xdg_data_dir().parent),
        "XDG_STATE_HOME": str(state_dir().parent),
        "XDG_CACHE_HOME": str(cache_dir().parent),
    }
