"""Claude-compatible config paths without provider or settings imports."""

from __future__ import annotations

import os
from pathlib import Path


def claude_joined_path(cwd: Path | None, directory: str, name: str) -> Path:
    """Join a Claude config path lexically before filesystem symlinks are followed."""
    joined = os.path.normpath(os.path.join(directory, name))
    if os.path.isabs(joined):
        return Path(joined)
    return (cwd if cwd is not None else Path.cwd()) / joined


def claude_account_home_dir() -> Path:
    """Resolve the account home Claude uses when its launch environment has no HOME."""
    try:
        import pwd  # noqa: FlagLocalImports - POSIX-only module

        return Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):
        return Path.home()


_CLAUDE_PROJECT_NAME_LIMIT = 200


def claude_project_folder_name(path: str) -> str:
    """
    Return the folder name Claude Code keeps the project at *path* under.

    Mirrors the CLI's rule, also in ``claude_agent_sdk._internal.sessions._sanitize_path``:
    each non-alphanumeric UTF-16 code unit becomes ``-``, and a name over 200
    characters keeps its first 200 and gains ``-`` and a base-36 hash of *path*.

    :param path: Claude's absolute launch cwd, e.g. ``"/home/me/repo"``.
    :returns: The folder name, e.g. ``"-home-me-repo"``.
    """
    encoded = path.encode("utf-16-le", "surrogatepass")
    units = [
        int.from_bytes(encoded[index : index + 2], "little") for index in range(0, len(encoded), 2)
    ]
    name = "".join(chr(unit) if unit < 128 and chr(unit).isalnum() else "-" for unit in units)
    if len(name) <= _CLAUDE_PROJECT_NAME_LIMIT:
        return name
    # JavaScript's ``hash = (hash << 5) - hash + charCode | 0``, then ``Math.abs``.
    value = 0
    for unit in units:
        value = ((value << 5) - value + unit) & 0xFFFFFFFF
    magnitude = abs(value - (1 << 32) if value >= 1 << 31 else value)
    digits = ""
    while True:
        magnitude, remainder = divmod(magnitude, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[remainder] + digits
        if magnitude == 0:
            break
    return f"{name[:_CLAUDE_PROJECT_NAME_LIMIT]}-{digits}"
