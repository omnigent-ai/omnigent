"""Speech-safe text sanitization for read-aloud synthesis.

Strips fenced and indented code blocks, markdown tables, links/URLs, formatting
punctuation, and credential/secret patterns so spoken output stays concise and
never reads secrets aloud.
"""

from __future__ import annotations

import re

from omnigent.process_logging import redact_log_text

TRUNCATION_NOTICE = "... reply truncated for read-aloud"

_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_QUOTE_PREFIX_RE = re.compile(r"^(?: {0,3}>[ \t]?)+")
_LIST_PREFIX_RE = re.compile(r"^[ \t]*(?:(?:[-+*]|[0-9]{1,9}[.)])[ \t]+)+")
_CLI_SECRET_RE = re.compile(
    r"""(?i)(?<![\w-])--[\w-]*(?:password|passwd|token|secret|api[_-]?key|credential)[ \t]+"""
    r"""(?:(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)|(?:'[^'\n]*'|"(?:\\.|[^"\\\n])*"|\\[^\n]|[^\s'"`\\])+)"""
)
_CODE_SECRET_RE = re.compile(
    r"""(?i)(?<![\w.-])[\w.-]*(?:token|api(?:[_-]|[ \t]+)?key|secret|password|credential)"""
    r"""\b["']?\s*[:=]\s*(`+)(?!`)[\s\S]*?(?<!`)\1(?!`)"""
)
_FORMATTED_LABEL_RE = re.compile(r"(\*\*|__)([\w .-]+)([:=]?)\1")
_SPEECH_AUTHORIZATION_RE = re.compile(
    r"""(?i)\bauthorization\b["']?\s*[:=]\s*(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\r\n]+)"""
)
_INDENTED_CODE_RE = re.compile(r"(?m)^(?:(?: {4}|\t)[^\n]*(?:\n|$))+")
_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"(?:"
    r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b"
    r"|\bsk_[A-Za-z0-9_-]{8,}\b"
    r"|\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"
    r"|\bgithub_pat_[A-Za-z0-9_]{20,}\b"
    r"|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[baprs]-[A-Za-z0-9-]{12,}\b"
    r"|\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"
    r"|(?i:\bBearer\s+[A-Za-z0-9._~+/=-]{16,})"
    r")"
)
_MARKDOWN_LINK_RE = re.compile(r"\[([^\]]+)\]\(([a-zA-Z][a-zA-Z0-9+.-]*://[^)\s]+)\)")
_BARE_URL_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s<>\"']+")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_HEADING_PREFIX_RE = re.compile(r"(^|\n)[ \t]*#{1,6}[ \t]+")
_BLOCKQUOTE_PREFIX_RE = re.compile(r"(^|\n)[ \t]*>[ \t]?")
_LIST_BULLET_RE = re.compile(r"(^|\n)[ \t]*[-*+][ \t]+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*$")
_EMPHASIS_RE = re.compile(r"(\*\*|__|\*|~~)")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _omit_markdown_blocks(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    idx = 0
    fence = ""
    fence_depth = 0
    list_indent = 0
    while idx < len(lines):
        line = lines[idx]
        prefix = _QUOTE_PREFIX_RE.match(line)
        depth = prefix[0].count(">") if prefix else 0
        content = (line[prefix.end() :] if prefix else line).expandtabs(4)
        if depth < fence_depth or (
            fence
            and depth == fence_depth
            and list_indent
            and content.strip()
            and len(content) - len(content.lstrip(" ")) < list_indent
        ):
            fence = ""
        list_prefix = _LIST_PREFIX_RE.match(content) if not fence else None
        marker = _FENCE_RE.match(content[list_prefix.end() :] if list_prefix else content)
        if fence:
            if (
                depth == fence_depth
                and marker
                and marker[1].startswith(fence)
                and not marker[2].strip()
            ):
                fence = ""
            idx += 1
            continue
        if marker:
            fence = marker[1]
            fence_depth = depth
            list_indent = list_prefix.end() if list_prefix else 0
            out.append("Code block omitted.")
            idx += 1
            continue
        if idx + 1 < len(lines) and "|" in lines[idx] and _TABLE_SEP_RE.match(lines[idx + 1]):
            idx += 2
            while idx < len(lines) and "|" in lines[idx] and lines[idx].strip():
                idx += 1
            out.append("Table omitted.")
            continue
        out.append(lines[idx])
        idx += 1
    return "\n".join(out)


def sanitize_text_for_speech(text: str) -> str:
    """Return speech-safe prose before applying the provider length limit."""
    cleaned = _PRIVATE_KEY_RE.sub("Redacted private key.", text)
    cleaned = _omit_markdown_blocks(cleaned)
    cleaned = _FORMATTED_LABEL_RE.sub(r"\2\3", cleaned)
    cleaned = _CODE_SECRET_RE.sub("redacted secret", cleaned)
    cleaned = _CLI_SECRET_RE.sub("redacted secret", cleaned)
    cleaned = _SPEECH_AUTHORIZATION_RE.sub("redacted secret", cleaned)
    cleaned = _MARKDOWN_LINK_RE.sub(r"\1", cleaned)
    cleaned = _BARE_URL_RE.sub("link", cleaned)
    cleaned = _SECRET_TOKEN_RE.sub("redacted secret", cleaned)
    cleaned = redact_log_text(cleaned).replace("[REDACTED]", "redacted secret")
    cleaned = _INDENTED_CODE_RE.sub("Code block omitted.\n", cleaned)
    cleaned = _INLINE_CODE_RE.sub(
        lambda m: (
            m.group(1) if len(m.group(1)) <= 48 and "/" not in m.group(1) else "code snippet"
        ),
        cleaned,
    )
    cleaned = _HEADING_PREFIX_RE.sub(r"\1", cleaned)
    cleaned = _BLOCKQUOTE_PREFIX_RE.sub(r"\1", cleaned)
    cleaned = _LIST_BULLET_RE.sub(r"\1", cleaned)
    cleaned = _EMPHASIS_RE.sub("", cleaned)

    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned)
    return cleaned.strip()
