"""Names and limits for files staged on a terminal's host."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

from omnigent.terminals.file_names import (
    MAX_FILENAME_HEADER_BYTES,
    TERMINAL_FILE_MAX_BYTES,
    is_refused_character,
    parse_filename_header,
    staged_file_name,
)
from omnigent.util.tunnel_limits import (
    RUNNER_TUNNEL_MAX_MESSAGE_BYTES,
    RUNNER_TUNNEL_SILENCE_TIMEOUT_S,
)

_REPO = Path(__file__).resolve().parents[2]
_ENCODER = _REPO / "web" / "src" / "lib" / "terminalPathWord.ts"

# One of each refused class: C0, DEL, C1, a format control, bidi controls, an interlinear
# annotation, line and paragraph separators, and non-format default-ignorables.
_REFUSED = [
    "\x01",
    "\x1b",
    "\x7f",
    "\x85",
    "​",
    "‎",
    "‮",
    "⁦",
    "￹",
    " ",
    " ",
    "͏",
    "ㅤ",
    "️",
    "\U000e0001",
]


def _encode(name: str) -> str:
    return quote(name, safe="-_.!~*'()")


@pytest.mark.parametrize(
    "name", ["shot one.png", "it's (1).png", "café.txt", "日本語.pdf", "📁 notes", ".env", "-rf"]
)
def test_parse_filename_header_decodes_a_plain_name(name: str) -> None:
    assert parse_filename_header(_encode(name)) == name


@pytest.mark.parametrize(
    ("label", "header"),
    [
        ("empty", ""),
        ("dot", "."),
        ("dot dot", ".."),
        ("a slash", "a%2Fb"),
        ("a backslash", "a%5Cb"),
        ("NUL", "a%00b"),
        ("invalid UTF-8", "a%FFb"),
        ("a truncated sequence", "a%E2%82"),
        ("an overlong encoding", "%C0%AF"),
        ("a raw space", "a b"),
        ("raw non-ASCII", "café"),
        ("a bad escape", "a%zz"),
        ("a reserved character", "a;b"),
        ("over 255 bytes", "a" * 256),
        ("over 1,024 header bytes", "%41" * 342),
    ],
)
def test_parse_filename_header_refuses(label: str, header: str) -> None:
    assert parse_filename_header(header) is None, label


@pytest.mark.parametrize("character", _REFUSED)
def test_parse_filename_header_refuses_each_refused_class(character: str) -> None:
    assert parse_filename_header(_encode(f"a{character}b")) is None


def test_parse_filename_header_accepts_255_bytes_and_the_header_limit() -> None:
    name = "é" * 127 + "a"
    assert len(name.encode()) == 255
    assert len(_encode(name)) <= MAX_FILENAME_HEADER_BYTES
    assert parse_filename_header(_encode(name)) == name


@pytest.mark.parametrize("character", _REFUSED)
def test_staged_file_name_replaces_each_refused_class(character: str) -> None:
    assert staged_file_name(f"a{character}b.png") == "a_b.png"


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a\0b", "a" * 256])
def test_staged_file_name_refuses(name: str) -> None:
    assert staged_file_name(name) is None


def test_staged_file_name_normalizes_to_nfc() -> None:
    assert staged_file_name("café.txt") == "café.txt"


def test_staged_file_name_keeps_case_and_everything_else() -> None:
    assert staged_file_name("A.png") == "A.png"
    assert staged_file_name("a.png") == "a.png"
    assert staged_file_name("it's $HOME;(x).png") == "it's $HOME;(x).png"


def test_one_capped_file_fits_one_tunnel_frame() -> None:
    envelope_budget = 64 * 1024
    assert -(-TERMINAL_FILE_MAX_BYTES // 3) * 4 + envelope_budget < RUNNER_TUNNEL_MAX_MESSAGE_BYTES


def test_a_capped_file_reaches_the_runner_within_its_silence_deadline_on_a_slow_link() -> None:
    # The file is one tunnel message, and the runner waits for a whole message only this long.
    slow_link_bytes_per_s = 256 * 1024
    wire_bytes = -(-TERMINAL_FILE_MAX_BYTES // 3) * 4
    assert wire_bytes / slow_link_bytes_per_s < RUNNER_TUNNEL_SILENCE_TIMEOUT_S


@pytest.mark.skipif(shutil.which("node") is None, reason="needs node to evaluate the page's regex")
def test_refuses_every_code_point_the_page_refuses() -> None:
    """The runner refuses at least what the page's encoder refuses, for every code point."""
    source = _ENCODER.read_text(encoding="utf-8")
    start = source.index("const REFUSED =")
    pattern = source[source.index("/", start) : source.index("/u;", start) + 2]
    script = (
        f"const re = {pattern};"
        "const out = [];"
        "for (let c = 0; c <= 0x10ffff; c++) {"
        "  const s = c >= 0xd800 && c <= 0xdfff"
        "    ? String.fromCharCode(c) : String.fromCodePoint(c);"
        "  if (re.test(s)) out.push(c);"
        "}"
        "process.stdout.write(JSON.stringify(out));"
    )
    result = subprocess.run(
        ["node", "-e", script], capture_output=True, check=True, text=True, timeout=120
    )
    refused_by_page = json.loads(result.stdout)
    assert len(refused_by_page) > 4000
    missed = [code for code in refused_by_page if not is_refused_character(chr(code))]
    assert missed == [], [hex(code) for code in missed[:20]]
    assert sys.maxunicode == 0x10FFFF
