"""JSON serialization helpers for UTF-8 transport boundaries."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping
from itertools import islice
from typing import TypeVar, cast


def json_dumps_transport_safe(value: object) -> str:
    """Serialize readable Unicode while escaping lone surrogate code points."""
    serialized = json.dumps(value, ensure_ascii=False)
    return serialized.encode("utf-8", errors="backslashreplace").decode("utf-8")


_LONE_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_WALK_DONE = object()
_JsonValueT = TypeVar("_JsonValueT")


class UnsendableJsonError(ValueError):
    """A JSON value that cannot be sent without changing what the receiver sees."""


def json_value_is_unencodable(value: object) -> bool:
    """Return whether ``httpx`` could not send *value* as a JSON body.

    Mirrors httpx's ``encode_json`` (``allow_nan=False``, UTF-8).

    :param value: A parsed JSON value, e.g. ``{"tool_input": {"command": "ls"}}``.
    :returns: ``True`` for a lone surrogate such as ``"\\ud800"``, a non-finite
        number such as ``NaN``, nesting too deep to serialize, or a value JSON
        has no form for.
    """
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (UnicodeEncodeError, ValueError, RecursionError, TypeError):
        return True
    return False


def _transport_safe_scalar(value: object) -> object:
    if isinstance(value, str):
        if value.isascii() or _LONE_SURROGATE_RE.search(value) is None:
            return value
        return _LONE_SURROGATE_RE.sub("�", value)
    if isinstance(value, float) and not math.isfinite(value):
        raise UnsendableJsonError(f"non-finite number {value!r}")
    return value


class _Frame:
    """One container being walked; ``out`` is its copy once something in it changed."""

    __slots__ = ("children", "index", "key", "out", "source")

    def __init__(
        self, source: Mapping[object, object] | list[object] | tuple[object, ...]
    ) -> None:
        self.source = source
        self.children: Iterator[object] = iter(
            source.items() if isinstance(source, Mapping) else source
        )
        self.index = 0
        self.key: object = None
        self.out: dict[object, object] | list[object] | None = None

    def copy_prefix(self) -> None:
        """Start the copy with the children already walked, all of them unchanged."""
        if isinstance(self.source, Mapping):
            self.out = dict(islice(self.source.items(), self.index))
        else:
            self.out = list(self.source[: self.index])

    def add(self, item: object) -> None:
        if isinstance(self.out, dict):
            self.out[self.key] = item
        elif self.out is not None:
            self.out.append(item)
        self.index += 1

    def result(self) -> object:
        if self.out is None:
            return self.source
        if isinstance(self.out, dict) and len(self.out) != len(
            cast(Mapping[object, object], self.source)
        ):
            raise UnsendableJsonError("replacing a lone surrogate would merge two object keys")
        return self.out


def json_value_transport_safe(value: _JsonValueT) -> _JsonValueT:
    """Return *value* with every lone surrogate code point replaced by U+FFFD.

    ``json.loads`` keeps an unpaired ``\\ud800`` escape as a lone surrogate,
    which UTF-8 cannot encode, so posting it with ``httpx`` ``json=`` raises
    before the request is sent. Replacing it keeps the request encodable and
    lets the receiver still evaluate the rest of the content.

    A value httpx can already send comes back as the same object after one
    C-speed serialization check. Otherwise the walk is iterative, so any depth
    ``json.loads`` produces is accepted, and only containers holding a
    replaced string are copied (as a ``dict`` or ``list``).

    :param value: A parsed JSON value.
    :returns: *value*, or a copy with its lone surrogates replaced.
    :raises UnsendableJsonError: When *value* holds a non-finite number, which
        JSON cannot carry, or when a replacement would turn two object keys
        into one and drop a value.
    """
    if not json_value_is_unencodable(value):
        return value
    if not isinstance(value, (Mapping, list, tuple)):
        return cast(_JsonValueT, _transport_safe_scalar(value))
    stack = [_Frame(value)]
    while True:
        frame = stack[-1]
        entry = next(frame.children, _WALK_DONE)
        if entry is _WALK_DONE:
            stack.pop()
            produced = frame.result()
            if not stack:
                return cast(_JsonValueT, produced)
            parent = stack[-1]
            if produced is not frame.source and parent.out is None:
                parent.copy_prefix()
            parent.add(produced)
            continue
        if isinstance(frame.source, Mapping):
            key, item = cast(tuple[object, object], entry)
            frame.key = _transport_safe_scalar(key) if isinstance(key, str) else key
            key_changed = frame.key is not key
        else:
            item, key_changed = entry, False
        if key_changed and frame.out is None:
            frame.copy_prefix()
        if isinstance(item, (Mapping, list, tuple)):
            stack.append(_Frame(item))
            continue
        safe_item = _transport_safe_scalar(item)
        if safe_item is not item and frame.out is None:
            frame.copy_prefix()
        frame.add(safe_item)
