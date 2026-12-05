"""Comment iterators for the project lints.

Python comments come from the tokenizer, so a marker inside a string is not a
comment. JS and TS use a small scanner that understands line comments, block
comments, and strings, including ``${}`` inside template literals.
"""

from __future__ import annotations

import io
import tokenize

from dev.lint._framework import _DISABLE_RE, disabled_rules_by_line

_PY_SUFFIXES = frozenset({".py", ".pyi"})
_JS_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"})


def scanned_suffixes() -> frozenset[str]:
    """Suffixes the comment-based lints know how to scan."""
    return _PY_SUFFIXES | _JS_SUFFIXES


def iter_comments(source: str, suffix: str) -> list[tuple[int, str]]:
    """Return ``(start_line, text)`` for each comment.

    ``start_line`` is 1-indexed. Block comments are one entry whose text
    contains the embedded newlines. Unreadable Python yields no comments.
    """
    if suffix in _PY_SUFFIXES:
        return _python_comments(source)
    if suffix in _JS_SUFFIXES:
        return _js_comments(source)
    return []


def suppressed_lines(source: str, suffix: str) -> dict[int, set[str]]:
    """Map a line to the custom-lint rule ids suppressed on it."""
    if suffix in _PY_SUFFIXES:
        return disabled_rules_by_line(source)
    disabled: dict[int, set[str]] = {}
    for line, text in _js_comments(source):
        # A block comment can carry the marker on a later line than it starts.
        for offset, part in enumerate(text.splitlines() or [text]):
            _apply_marker(disabled, line + offset, part)
    return disabled


def _apply_marker(disabled: dict[int, set[str]], line: int, text: str) -> None:
    match = _DISABLE_RE.search(text)
    if match is None:
        return
    target = line + 1 if match.group(1) else line
    rules = {rule.strip() for rule in match.group(2).split(",")}
    disabled.setdefault(target, set()).update(rules)


def _python_comments(source: str) -> list[tuple[int, str]]:
    comments: list[tuple[int, str]] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.COMMENT:
                comments.append((token.start[0], token.string))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return comments
    return comments


def _js_comments(source: str) -> list[tuple[int, str]]:
    """Scan JS/TS comments, ignoring comment-like text inside strings."""
    comments: list[tuple[int, str]] = []
    index = 0
    line = 1
    length = len(source)
    # Stack of modes. ``code`` may sit above ``tmpl`` while a ${} expression is open.
    stack: list[str] = ["code"]
    brace = 0
    buf: list[str] = []
    buf_line = 1

    def push_comment() -> None:
        comments.append((buf_line, "".join(buf)))

    while index < length:
        char = source[index]
        nxt = source[index + 1] if index + 1 < length else ""
        mode = stack[-1]
        if mode == "line":
            if char == "\n":
                push_comment()
                buf = []
                stack.pop()
                line += 1
            else:
                buf.append(char)
            index += 1
            continue
        if mode == "block":
            buf.append(char)
            if char == "\n":
                line += 1
            if char == "*" and nxt == "/":
                buf.append("/")
                push_comment()
                buf = []
                stack.pop()
                index += 2
                continue
            index += 1
            continue
        if mode in {"sq", "dq", "tmpl"}:
            if char == "\n":
                line += 1
            if char == "\\":
                index += 2
                continue
            if mode == "tmpl" and char == "$" and nxt == "{":
                stack.append("code")
                brace = 1
                index += 2
                continue
            quote = {"sq": "'", "dq": '"', "tmpl": "`"}[mode]
            if char == quote:
                stack.pop()
            index += 1
            continue
        # code
        if char == "\n":
            line += 1
            index += 1
            continue
        if char == "/" and nxt == "/":
            stack.append("line")
            buf_line = line
            buf = ["/", "/"]
            index += 2
            continue
        if char == "/" and nxt == "*":
            stack.append("block")
            buf_line = line
            buf = ["/", "*"]
            index += 2
            continue
        if char == "'":
            stack.append("sq")
            index += 1
            continue
        if char == '"':
            stack.append("dq")
            index += 1
            continue
        if char == "`":
            stack.append("tmpl")
            index += 1
            continue
        if char == "{":
            if len(stack) >= 2 and stack[-2] == "tmpl":
                brace += 1
            index += 1
            continue
        if char == "}":
            if len(stack) >= 2 and stack[-2] == "tmpl":
                brace -= 1
                if brace == 0:
                    stack.pop()
            index += 1
            continue
        index += 1
    if stack and stack[-1] == "line" and buf:
        push_comment()
    return comments
