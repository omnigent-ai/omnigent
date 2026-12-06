"""Give a native Claude session's Bash commands an empty stdin.

Claude Code runs a Bash command as ``eval '<command>' < /dev/null`` unless the
command holds a heredoc. A command with a heredoc inherits the shell's stdin, an
open socket that never reaches end of file, so a stray read (a bare ``cat``, a
``grep`` with no file, or zsh's ``$NULLCMD`` behind a bare redirection) waits
until the Bash tool times out, which can be hours. Claude Code takes its shell from
``CLAUDE_CODE_SHELL``, so the session points that at a wrapper that runs the real
shell with stdin from ``/dev/null``. Hooks don't run through that shell, so they
still read their payload from stdin.

Claude Code also sets ``SHELL`` to that wrapper for its commands, so the wrapper
sets it back to the real shell. Otherwise anything a command starts that runs
``$SHELL -c``, such as tmux for each pane, would give its commands no terminal.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shlex
import shutil
import tempfile
from collections.abc import Mapping
from pathlib import Path

_logger = logging.getLogger(__name__)

CLAUDE_SHELL_ENV = "CLAUDE_CODE_SHELL"
# Runs a bare redirection such as ``$UNSET 2>/dev/null`` as ``:`` rather than ``cat``.
ZSH_NULLCMD_ENV = {"NULLCMD": ":"}
_WRAPPER_DIR_NAME = "claude-empty-stdin-shell"


def _real_shell(environ: Mapping[str, str]) -> str | None:
    """
    The shell Claude Code would pick: its override, the login shell, else zsh or bash.

    Claude Code accepts only a bash or zsh path, so a candidate must name one.

    :param environ: The environment Claude Code starts with.
    :returns: An executable shell path, e.g. ``"/usr/bin/zsh"``, or ``None``.
    """
    for candidate in (environ.get(CLAUDE_SHELL_ENV), environ.get("SHELL")):
        if (
            candidate
            and ("bash" in candidate or "zsh" in candidate)
            # A runner started from inside another session inherits its wrapper.
            and _WRAPPER_DIR_NAME not in Path(candidate).parts
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    preferred = ("bash", "zsh") if "bash" in environ.get("SHELL", "") else ("zsh", "bash")
    for name in preferred:
        found = shutil.which(name, path=environ.get("PATH"))
        if found:
            return found
    return None


def claude_empty_stdin_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """
    Write the shell wrapper and return the environment that selects it.

    The wrapper lives in an owner-only directory under the data directory, not in
    a session's bridge directory, which can be removed while Claude Code still
    runs: its shell must outlast that. Its content depends only on the real
    shell's path, so every launch may rewrite it.

    :param environ: The environment Claude Code starts with; the runner's by default.
    :returns: ``CLAUDE_CODE_SHELL`` naming the wrapper, plus ``NULLCMD=:``. Only
        ``NULLCMD`` when no bash or zsh is found or the wrapper can't be written.
    """
    from omnigent.harnesses.claude_native.bridge import _ensure_private_dir
    from omnigent.process_logging import data_dir

    real = _real_shell(os.environ if environ is None else environ)
    if real is None:
        return dict(ZSH_NULLCMD_ENV)
    root = data_dir() / _WRAPPER_DIR_NAME
    # One directory per real shell; the file keeps the shell's name, which Claude
    # Code reads to tell zsh from bash.
    directory = root / hashlib.sha256(real.encode()).hexdigest()[:16]
    wrapper = directory / Path(real).name
    uid = os.getuid() if hasattr(os, "getuid") else None
    try:
        root.parent.mkdir(parents=True, exist_ok=True)
        _ensure_private_dir(root, uid)
        _ensure_private_dir(directory, uid)
        with tempfile.NamedTemporaryFile(
            "w", dir=directory, prefix=f".{wrapper.name}.", delete=False
        ) as staged:
            quoted = shlex.quote(real)
            staged.write(
                f'#!/bin/sh\nSHELL={quoted}; export SHELL\nexec {quoted} "$@" < /dev/null\n'
            )
        os.chmod(staged.name, 0o700)
        os.replace(staged.name, wrapper)
    except (OSError, RuntimeError):
        _logger.warning(
            "Could not write the empty-stdin shell wrapper at %s", wrapper, exc_info=True
        )
        return dict(ZSH_NULLCMD_ENV)
    return {CLAUDE_SHELL_ENV: str(wrapper), **ZSH_NULLCMD_ENV}
