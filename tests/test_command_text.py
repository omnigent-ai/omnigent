"""Tests for the host command-string and TOML value helpers."""

from __future__ import annotations

import shlex
import tomllib

import pytest

from omnigent.command_text import (
    CommandConsumer,
    join_command,
    quote_argument,
    split_command,
    toml_basic_string,
)

_CONSUMERS: tuple[CommandConsumer, ...] = ("shell", "terminal", "popup")

_HOSTILE_ARGUMENTS = [
    "",
    "plain",
    "with space",
    "it's",
    'say "hi"',
    "back\\slash",
    "$HOME `id` $(id)",
    "line\nbreak",
    "--leading-dash",
    "café 日本語 😀",
]

_TOML_CORPUS = [
    *_HOSTILE_ARGUMENTS,
    *(chr(code) for code in range(0x20)),
    "\x7f",
    '"',
    "\\",
    "😀",
]


@pytest.mark.parametrize("consumer", _CONSUMERS)
def test_join_quote_split_match_shlex_for_every_consumer(consumer: CommandConsumer) -> None:
    """On POSIX hosts every consumer renders exactly what ``shlex`` renders.

    :param consumer: Command consumer under test.
    """
    assert join_command(_HOSTILE_ARGUMENTS, consumer=consumer) == shlex.join(_HOSTILE_ARGUMENTS)
    for argument in _HOSTILE_ARGUMENTS:
        assert quote_argument(argument, consumer=consumer) == shlex.quote(argument)
    command = shlex.join(_HOSTILE_ARGUMENTS)
    assert split_command(command, consumer=consumer) == shlex.split(command)


@pytest.mark.parametrize("consumer", _CONSUMERS)
def test_split_inverts_join(consumer: CommandConsumer) -> None:
    """A joined command splits back into the original argv.

    :param consumer: Command consumer under test.
    """
    joined = join_command(_HOSTILE_ARGUMENTS, consumer=consumer)
    assert split_command(joined, consumer=consumer) == _HOSTILE_ARGUMENTS


@pytest.mark.parametrize("value", _TOML_CORPUS)
def test_toml_basic_string_round_trips(value: str) -> None:
    """Every value parses back from TOML to the original string.

    :param value: String to encode.
    """
    assert tomllib.loads("v = " + toml_basic_string(value))["v"] == value


def test_toml_basic_string_escapes_only_what_toml_requires() -> None:
    """Text outside the escaped set stays literal, including non-BMP characters."""
    assert toml_basic_string("café 日本語 😀 /tmp/it's") == '"café 日本語 😀 /tmp/it\'s"'
    assert toml_basic_string('a"b\\c\n\x7f') == '"a\\"b\\\\c\\n\\u007F"'


def test_unknown_consumer_is_rejected() -> None:
    """A misspelled consumer fails instead of being accepted silently."""
    with pytest.raises(ValueError, match="unknown command consumer"):
        join_command(["a"], consumer="shel")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown command consumer"):
        quote_argument("a", consumer="shel")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown command consumer"):
        split_command("a", consumer="shel")  # type: ignore[arg-type]
