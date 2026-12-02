"""Render command strings and TOML values that programs on the local host parse.

Commands for remote POSIX sandboxes are parsed by the sandbox's shell, not the host's; build those
with :mod:`shlex` directly.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from typing import Literal, get_args

CommandConsumer = Literal["shell", "terminal", "popup"]
"""Which program parses the string.

``"shell"``: a POSIX shell or hook runner (``sh -c``, agent hook commands, generated scripts).
``"terminal"``: the user's interactive shell (printed commands, terminal pane commands).
``"popup"``: the terminal multiplexer's popup command (``tmux display-popup``).
"""

_CONSUMERS = frozenset(get_args(CommandConsumer))


def _require_consumer(consumer: str) -> None:
    if consumer not in _CONSUMERS:
        raise ValueError(f"unknown command consumer {consumer!r}")


def join_command(argv: Sequence[str], *, consumer: CommandConsumer = "shell") -> str:
    """Return ``argv`` as one command string for ``consumer``.

    :param argv: Program and arguments.
    :param consumer: The program that parses the string.
    :returns: The command string; identical to ``shlex.join(argv)`` on POSIX hosts.
    :raises ValueError: When ``consumer`` is not a known consumer.
    """
    _require_consumer(consumer)
    return shlex.join(argv)


def quote_argument(value: str, *, consumer: CommandConsumer = "shell") -> str:
    """Return ``value`` quoted as one argument for ``consumer``.

    :param value: The argument.
    :param consumer: The program that parses the string.
    :returns: The quoted argument; identical to ``shlex.quote(value)`` on POSIX hosts.
    :raises ValueError: When ``consumer`` is not a known consumer.
    """
    _require_consumer(consumer)
    return shlex.quote(value)


def split_command(command: str, *, consumer: CommandConsumer = "shell") -> list[str]:
    """Split a command string written for ``consumer`` into argv.

    :param command: The command string.
    :param consumer: The program the string was written for.
    :returns: The argv; identical to ``shlex.split(command)`` on POSIX hosts.
    :raises ValueError: When the string has unbalanced quotes or ``consumer`` is unknown.
    """
    _require_consumer(consumer)
    return shlex.split(command)


_TOML_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def toml_basic_string(value: str) -> str:
    """Return ``value`` as a TOML 1.0 basic string, including the surrounding quotes.

    Escapes ``"``, ``\\``, the C0 controls and U+007F. Every other character, including characters
    outside the Basic Multilingual Plane, is written literally; ``json.dumps`` is not a TOML
    encoder because it emits UTF-16 surrogate escapes, which TOML rejects.

    :param value: Any string.
    :returns: A quoted TOML basic string that parses back to ``value``.
    """
    out = []
    for char in value:
        if char in _TOML_ESCAPES:
            out.append(_TOML_ESCAPES[char])
        elif ord(char) < 0x20 or ord(char) == 0x7F:
            out.append(f"\\u{ord(char):04X}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'
