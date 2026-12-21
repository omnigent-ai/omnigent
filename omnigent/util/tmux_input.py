"""Shared tmux argv for delivering input to a managed terminal pane."""

from __future__ import annotations

from collections.abc import Sequence


def leave_pane_mode_before_send_keys(args: Sequence[str]) -> tuple[str, ...]:
    """Prefix a ``send-keys`` command with ``copy-mode -q`` on its target pane.

    A pane in copy mode (scrolled back, or holding a mouse selection) hands
    sent keys to the copy-mode key table instead of the program. Both commands
    run in one tmux invocation, so the pane cannot enter a mode between the
    exit and the send. ``copy-mode -q`` needs tmux 3.1a+ and is a no-op on a
    pane that is not in a mode.

    :param args: Tmux command and arguments after ``tmux -S <socket>``, e.g.
        ``("send-keys", "-t", "main", "Enter")``.
    :returns: The argv to run, e.g. ``("copy-mode", "-q", "-t", "main", ";",
        "send-keys", "-t", "main", "Enter")``; other commands are unchanged.
    """
    if args and args[0] == "send-keys" and "-t" in args:
        target = args[args.index("-t") + 1]
        return ("copy-mode", "-q", "-t", target, ";", *args)
    return tuple(args)
