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
_VOICE_CONTEXT_DELIMITER_RE = re.compile(
    r"<\s*/?\s*(?:omnigent_session_brief|coding_agent_output|"
    r"untrusted_coding_agent_output|operator_style_preferences)\b[^>]*>"
    r"|\[(?:system\s+notice|omnigent_event)\]",
    re.IGNORECASE,
)
_OPAQUE_TOKEN_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])"
)
_HEX_TOKEN_RE = re.compile(r"^[0-9a-fA-F]{32,}$")
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s|$)")
_SAFE_TAG_RE = re.compile(r"[^A-Za-z0-9_-]+")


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


def _is_high_entropy_token(token: str) -> bool:
    """Return whether a 32+ char token looks like an opaque secret, hash, or base64 blob."""
    if len(token) < 32:
        return False
    if _HEX_TOKEN_RE.fullmatch(token):
        return True
    has_lower = any("a" <= ch <= "z" for ch in token)
    has_upper = any("A" <= ch <= "Z" for ch in token)
    has_digit = any("0" <= ch <= "9" for ch in token)
    if (has_lower or has_upper) and has_digit:
        return True
    has_b64_sym = any(ch in "+/=" for ch in token)
    if (
        has_lower
        and has_upper
        and (has_b64_sym or sum(1 for ch in token if "A" <= ch <= "Z") >= 4)
    ):
        return True
    return False


def _strip_pattern_repeatedly(pattern: re.Pattern[str], text: str) -> str:
    cleaned = text
    while True:
        updated = pattern.sub("", cleaned)
        if updated == cleaned:
            return updated
        cleaned = updated


def _truncate_cleanly(text: str, max_chars: int) -> str:
    """Truncate *text* within *max_chars* on a sentence or word boundary when possible."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    min_sentence_cut = max(1, max_chars // 2)
    last_sentence_end: int | None = None
    for match in _SENTENCE_END_RE.finditer(text[: max_chars + 1]):
        end_pos = match.start() + 1
        if min_sentence_cut <= end_pos <= max_chars:
            last_sentence_end = end_pos
    if last_sentence_end is not None:
        return text[:last_sentence_end].strip()

    if max_chars == 1:
        return text[:1]
    budget = max_chars - 1
    trimmed = text[:budget]
    last_space = max(trimmed.rfind(" "), trimmed.rfind("\n"))
    if last_space >= max(1, budget // 3):
        candidate = trimmed[:last_space].rstrip(" ,;:-")
        if candidate:
            return f"{candidate}…"
    return f"{trimmed.rstrip()}…"


def _truncate_head_and_tail(text: str, max_chars: int) -> str:
    """Keep both the opening headline and closing decision/question within *max_chars*."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    sep = " … "
    if max_chars < 80:
        return _truncate_cleanly(text, max_chars)
    available = max_chars - len(sep)
    head_budget = int(available * 0.45)
    tail_budget = available - head_budget
    head = _truncate_cleanly(text, head_budget).rstrip("…").rstrip()
    tail_raw = text[-tail_budget:]
    # Trim leading partial word/sentence fragment so the tail starts cleanly.
    first_break = -1
    for match in _SENTENCE_END_RE.finditer(tail_raw[: max(1, tail_budget // 3)]):
        first_break = match.end()
        break
    if first_break > 0 and len(tail_raw) - first_break >= tail_budget // 2:
        tail = tail_raw[first_break:].lstrip()
    else:
        first_space = tail_raw.find(" ")
        tail = (
            tail_raw[first_space + 1 :].lstrip()
            if 0 < first_space < tail_budget // 4
            else tail_raw.lstrip()
        )
    combined = f"{head}{sep}{tail}"
    if len(combined) <= max_chars:
        return combined
    return _truncate_cleanly(combined, max_chars)


def sanitize_for_voice_context(
    text: str, *, max_chars: int = 400, preserve_tail: bool = False
) -> str:
    """Sanitize untrusted session text for bounded Live Voice context injection.

    Applies speech sanitization and log secret redaction, strips spotlight/control
    delimiter spoofs, redacts 32+ char high-entropy opaque tokens, and truncates
    cleanly within *max_chars*. When *preserve_tail* is True, keeps both the
    opening summary and the closing recommendation/question of long replies.
    """
    if not text or max_chars <= 0:
        return ""
    cleaned = sanitize_text_for_speech(text)
    cleaned = _strip_pattern_repeatedly(_VOICE_CONTEXT_DELIMITER_RE, cleaned)
    cleaned = _OPAQUE_TOKEN_CANDIDATE_RE.sub(
        lambda m: "[redacted]" if _is_high_entropy_token(m.group(0)) else m.group(0),
        cleaned,
    )
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _MULTI_NEWLINE_RE.sub("\n\n", cleaned).strip()
    if preserve_tail:
        return _truncate_head_and_tail(cleaned, max_chars)
    return _truncate_cleanly(cleaned, max_chars)


def wrap_untrusted_voice_data(tag: str, body: str) -> str:
    """Wrap *body* in ``<{tag}>...</{tag}>`` after stripping any matching tags inside *body*."""
    safe_tag = _SAFE_TAG_RE.sub("", tag).strip()
    if not safe_tag:
        raise ValueError("Spotlight tag must contain at least one safe identifier character.")
    tag_re = re.compile(rf"<\s*/?\s*{re.escape(safe_tag)}\b[^>]*>", re.IGNORECASE)
    cleaned_body = _strip_pattern_repeatedly(tag_re, body).strip()
    if not cleaned_body:
        return f"<{safe_tag}></{safe_tag}>"
    return f"<{safe_tag}>\n{cleaned_body}\n</{safe_tag}>"
