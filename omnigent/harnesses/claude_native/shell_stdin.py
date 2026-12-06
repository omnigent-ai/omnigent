"""Give a native Claude session's Bash commands an empty stdin.

Claude Code runs a Bash command as ``eval '<command>' < /dev/null`` unless the
command holds a heredoc. A command with a heredoc inherits the shell's stdin, an
open socket that never reaches end of file, so a stray read (a bare ``cat``, a
``grep`` with no file, or zsh's ``$NULLCMD`` behind a bare redirection) waits
until the Bash tool times out, which can be hours. Claude Code takes its shell from
``CLAUDE_CODE_SHELL``, so the session points that at a wrapper that runs the real
shell with stdin from ``/dev/null``. Hooks don't run through that shell, so they
still read their payload from stdin.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
from collections.abc import Mapping
from pathlib import Path

_logger = logging.getLogger(__name__)

CLAUDE_SHELL_ENV = "CLAUDE_CODE_SHELL"
# Runs a bare redirection such as ``$UNSET 2>/dev/null`` as ``:`` rather than ``cat``.
ZSH_NULLCMD_ENV = {"NULLCMD": ":"}
_WRAPPER_DIR_NAME = "empty-stdin-shell"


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
            and Path(candidate).parent.name != _WRAPPER_DIR_NAME
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    preferred = ("bash", "zsh") if "bash" in environ.get("SHELL", "") else ("zsh", "bash")
    for name in preferred:
        found = shutil.which(name, path=environ.get("PATH"))
        if found:
            return found
    return None


def claude_empty_stdin_env(
    bridge_dir: Path, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """
    Write the session's shell wrapper and return the environment that selects it.

    :param bridge_dir: The session's claude-native bridge directory, e.g.
        ``Path("/tmp/omnigent-1000/claude-native/abc")``.
    :param environ: The environment Claude Code starts with; the runner's by default.
    :returns: ``CLAUDE_CODE_SHELL`` naming the wrapper, plus ``NULLCMD=:``. Only
        ``NULLCMD`` when no bash or zsh is found or the wrapper can't be written.
    """
    real = _real_shell(os.environ if environ is None else environ)
    if real is None:
        return dict(ZSH_NULLCMD_ENV)
    # Claude Code tells zsh from bash by the path, so the wrapper keeps the shell's name.
    wrapper = bridge_dir / _WRAPPER_DIR_NAME / Path(real).name
    staged = wrapper.with_name(f".{wrapper.name}.tmp")
    try:
        wrapper.parent.mkdir(parents=True, exist_ok=True)
        staged.write_text(f'#!/bin/sh\nexec {shlex.quote(real)} "$@" < /dev/null\n')
        staged.chmod(0o755)
        staged.replace(wrapper)
    except OSError:
        _logger.warning(
            "Could not write the empty-stdin shell wrapper at %s", wrapper, exc_info=True
        )
        return dict(ZSH_NULLCMD_ENV)
    return {CLAUDE_SHELL_ENV: str(wrapper), **ZSH_NULLCMD_ENV}
