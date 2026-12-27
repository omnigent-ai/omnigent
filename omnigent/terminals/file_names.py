"""Names and limits for files sent to a terminal's host and staged there.

The server refuses a display name that would need changing; the runner, which
builds the staged path, makes the same name safe again before it writes. Either
side refusing is enough, and the page's shell-word encoder refuses the same
characters once more before anything is typed.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import unquote_to_bytes

# One file crosses the runner tunnel as one base64 message, which the runner waits for only
# RUNNER_TUNNEL_SILENCE_TIMEOUT_S: 10 MiB arrives in time down to about 256 KiB/s.
TERMINAL_FILE_MAX_BYTES = 10 * 1024 * 1024
# What the page sends for one drop or paste, one file at a time.
TERMINAL_FILES_PER_GESTURE = 10
# Staged bytes one terminal, and the whole runner, may hold before staging refuses.
TERMINAL_STAGING_QUOTA_BYTES = 256 * 1024 * 1024
RUNNER_STAGING_QUOTA_BYTES = 1024 * 1024 * 1024
# The longest staged name, as most filesystems allow.
MAX_NAME_BYTES = 255
# The longest percent-encoded name the server reads from ``X-Omnigent-Filename``.
MAX_FILENAME_HEADER_BYTES = 1024

# Unicode's Default_Ignorable_Code_Point, from DerivedCoreProperties.txt. Python has no
# property lookup for it; categories alone miss the non-format ones such as U+034F and U+3164.
_DEFAULT_IGNORABLE_RANGES: tuple[tuple[int, int], ...] = (
    (0x00AD, 0x00AD),
    (0x034F, 0x034F),
    (0x061C, 0x061C),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x200B, 0x200F),
    (0x202A, 0x202E),
    (0x2060, 0x206F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0),
    (0xFFF0, 0xFFF8),
    (0x1BCA0, 0x1BCA3),
    (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
# Controls, surrogates, format characters (bidi controls and the interlinear annotations
# among them), and line and paragraph separators.
_REFUSED_CATEGORIES = frozenset({"Cc", "Cs", "Cf", "Zl", "Zp"})
# What encodeURIComponent leaves as is, plus percent escapes.
_PERCENT_ENCODED = re.compile(r"(?:[A-Za-z0-9\-_.!~*'()]|%[0-9A-Fa-f]{2})+")
_SEPARATORS = frozenset({"\0", "/", "\\"})


def is_refused_character(character: str) -> bool:
    """Whether *character* could hide text or act on a terminal in a name.

    :param character: One code point, e.g. ``"\\u202e"``.
    :returns: ``True`` for controls, format characters, line and paragraph
        separators, surrogates, and every default-ignorable code point.
    """
    if unicodedata.category(character) in _REFUSED_CATEGORIES:
        return True
    code = ord(character)
    return any(first <= code <= last for first, last in _DEFAULT_IGNORABLE_RANGES)


def _is_plain_name(name: str) -> bool:
    """Whether *name* is one path component that fits a filesystem's name limit."""
    if name in {"", ".", ".."} or any(character in _SEPARATORS for character in name):
        return False
    return len(name.encode("utf-8")) <= MAX_NAME_BYTES


def parse_filename_header(value: str) -> str | None:
    """Decode the server's ``X-Omnigent-Filename`` strictly, or refuse it.

    :param value: The header as sent, e.g. ``"shot%20one.png"``.
    :returns: The decoded name, or ``None`` when it isn't short ASCII
        percent-encoding of strict UTF-8, isn't one plain component of 1-255
        bytes, or contains a refused character.
    """
    if len(value) > MAX_FILENAME_HEADER_BYTES or _PERCENT_ENCODED.fullmatch(value) is None:
        return None
    try:
        name = unquote_to_bytes(value).decode("utf-8")
    except UnicodeDecodeError:
        return None
    if not _is_plain_name(name) or any(is_refused_character(character) for character in name):
        return None
    return name


def staged_file_name(name: str) -> str | None:
    """The name a staged file is written under, or ``None`` when *name* can't be one.

    Normalized to NFC, with each refused character replaced by ``_``.

    :param name: The display name the server passed on, e.g. ``"shot one.png"``.
    :returns: The staged name, e.g. ``"shot one.png"``, or ``None`` for an
        empty name, ``.``, ``..``, a name holding NUL, ``/`` or ``\\``, or one
        longer than 255 UTF-8 bytes.
    """
    if any(character in _SEPARATORS for character in name):
        return None
    normalized = unicodedata.normalize("NFC", name)
    safe = "".join(
        "_" if is_refused_character(character) else character for character in normalized
    )
    return safe if _is_plain_name(safe) else None
