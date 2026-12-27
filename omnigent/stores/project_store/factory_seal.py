"""Seals the Factory settings in ``projects.config`` under the Factory envelope cipher.

With a Factory cipher registered, ``config["factory"]`` is stored as
``{"enabled": <bool>, "sealed_settings": <base64 envelope>}``. ``enabled`` stays in
plain text so gates never need a key call. Everything else is opened on demand
through a per-process cache keyed by the SHA-256 of the sealed bytes, so a warm read
calls no key service. The key includes the active workspace, so a workspace never
reads another's entry. An edit writes new ciphertext, so another replica's entry
misses and decrypts the new value once.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from omnigent.db.db_models import current_workspace_id
from omnigent.db.envelope import (
    FACTORY_ENVELOPE_DOMAIN,
    EnvelopeCipherUnavailableError,
    EnvelopeDecodeError,
    EnvelopedJSON,
    get_envelope_cipher,
    open_envelope,
    open_envelope_values,
    seal,
)
from omnigent.stores.project_store import PROJECT_SESSION_CLEANUP_STARTED

#: Key under ``config["factory"]`` that holds the base64 envelope of the other settings.
SEALED_SETTINGS_KEY = "sealed_settings"
#: Plain integer: the JSON length of the sealed settings, so size checks need no key call.
SEALED_LENGTH_KEY = "sealed_length"
FACTORY_KEY = "factory"
#: Settings that stay in plain text, so gates and deletion never need a key call.
#: ``files_deleting`` is set while a project's files are removed.
PLAIN_SETTINGS_KEYS = frozenset({"enabled", "files_deleting", PROJECT_SESSION_CLEANUP_STARTED})
#: A cache entry's key: the workspace id, then the SHA-256 of the sealed bytes.
_OpenedKey = tuple[int, str]
#: Most opened settings kept per process, counted as UTF-8 JSON text. Least recently
#: used entries go first. A project's settings are at most 64 KiB of JSON.
OPENED_CACHE_MAX_BYTES = 64 * 1024 * 1024
#: Seconds an opened value is served before it is decrypted again, so a revoked key
#: stops being served within this window.
OPENED_CACHE_TTL_SECONDS = 600.0
#: Stored-size bound for a batch open. The decoded JSON is bounded the same way as a single open.
_OPENED_ENVELOPE_MAX_STORED_BYTES = 4 * 1024 * 1024
#: Cold entries opened per key call. Equal to the project list's page bound, so a paged list
#: makes one call and the unpaged list makes one call per page-sized chunk.
OPEN_BATCH_MAX_ENTRIES = 200


class _OpenedSettingsCache:
    """A byte-bounded LRU of opened settings, each with an expiry time."""

    def __init__(
        self,
        *,
        max_bytes: int,
        ttl_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_bytes = max_bytes
        self._ttl_seconds = ttl_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[_OpenedKey, tuple[float, str, int]] = OrderedDict()
        self._total_bytes = 0

    def get(self, key: _OpenedKey) -> str | None:
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, text, _ = entry
            if self._clock() >= expires_at:
                self._remove(key)
                return None
            self._entries.move_to_end(key)
            return text

    def put(self, key: _OpenedKey, text: str) -> None:
        size = len(text.encode("utf-8"))
        if size > self._max_bytes:
            return
        with self._lock:
            if key in self._entries:
                self._remove(key)
            self._entries[key] = (self._clock() + self._ttl_seconds, text, size)
            self._total_bytes += size
            while self._total_bytes > self._max_bytes:
                self._remove(next(iter(self._entries)))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def _remove(self, key: _OpenedKey) -> None:
        _, _, size = self._entries.pop(key)
        self._total_bytes -= size


_opened_settings = _OpenedSettingsCache(
    max_bytes=OPENED_CACHE_MAX_BYTES, ttl_seconds=OPENED_CACHE_TTL_SECONDS
)


def _opened_key(sealed: bytes) -> _OpenedKey:
    """The cache key: the active workspace and the digest of the sealed bytes."""
    return (current_workspace_id(), hashlib.sha256(sealed).hexdigest())


def clear_opened_settings_cache() -> None:
    """Forget every opened value, as a replica that has never read them would."""
    _opened_settings.clear()


def stored_factory_settings(settings: Mapping[str, Any]) -> Mapping[str, Any]:
    """The stored form of plain Factory *settings*: sealed when a cipher is registered.

    Returns *settings* unchanged when no cipher is registered or when it is already
    sealed, so an unchanged config keeps its ciphertext and its cache entry.

    :raises EnvelopeCipherUnavailableError: If the cipher fails to encrypt.
    """
    if (
        SEALED_SETTINGS_KEY in settings
        or get_envelope_cipher(domain=FACTORY_ENVELOPE_DOMAIN) is None
    ):
        return settings
    plain = {key: value for key, value in settings.items() if key not in PLAIN_SETTINGS_KEYS}
    sealed = seal(plain, domain=FACTORY_ENVELOPE_DOMAIN)
    plain_text = json.dumps(plain, separators=(",", ":"), ensure_ascii=False)
    _opened_settings.put(_opened_key(sealed), plain_text)
    stored: dict[str, Any] = {key: settings[key] for key in PLAIN_SETTINGS_KEYS if key in settings}
    stored[SEALED_SETTINGS_KEY] = base64.b64encode(sealed).decode("ascii")
    stored[SEALED_LENGTH_KEY] = len(json.dumps(plain, separators=(",", ":")))
    return stored


def plain_factory_length(stored: Mapping[str, Any]) -> int:
    """The exact JSON length of the opened settings, without opening the seal.

    Opened settings are the sealed part plus the plain flags, so the length is the
    sealed part's length plus each flag's entry. Matches ``json.dumps`` in ``encode_config``.
    """
    if SEALED_SETTINGS_KEY not in stored:
        return len(json.dumps(stored, separators=(",", ":")))
    if SEALED_LENGTH_KEY not in stored:
        # Written before the length was stored, so it can only be measured by opening.
        opened = open_factory_settings(stored)
        return len(json.dumps(opened, separators=(",", ":")))
    base = int(stored[SEALED_LENGTH_KEY])
    entries = [
        json.dumps(key) + ":" + json.dumps(stored[key], separators=(",", ":"))
        for key in sorted(PLAIN_SETTINGS_KEYS)
        if key in stored
    ]
    if base == len("{}"):
        return base + sum(len(entry) for entry in entries) + max(0, len(entries) - 1)
    return base + sum(1 + len(entry) for entry in entries)


def plain_config_length(config: Mapping[str, Any]) -> int:
    """The exact JSON length of *config* as plain text, opening no seal."""
    factory = config.get(FACTORY_KEY)
    if not isinstance(factory, dict) or SEALED_SETTINGS_KEY not in factory:
        return len(json.dumps(config, separators=(",", ":")))
    rest = {**config, FACTORY_KEY: {}}
    return len(json.dumps(rest, separators=(",", ":"))) - len("{}") + plain_factory_length(factory)


def _sealed_bytes(stored: Mapping[str, Any]) -> bytes | None:
    """The sealed part of a stored ``config["factory"]`` value, or ``None`` for legacy plain text.

    :raises EnvelopeDecodeError: If the sealed part is damaged or sits beside plain edits.
    """
    sealed_text = stored.get(SEALED_SETTINGS_KEY)
    if sealed_text is None:
        return None
    if not isinstance(sealed_text, str):
        raise EnvelopeDecodeError("sealed Factory settings are not text")
    if set(stored) - {*PLAIN_SETTINGS_KEYS, SEALED_SETTINGS_KEY, SEALED_LENGTH_KEY}:
        # An older server wrote plain settings beside the seal. Refuse, rather than drop them.
        raise EnvelopeDecodeError("Factory settings hold both sealed and plain edits")
    try:
        return base64.b64decode(sealed_text, validate=True)
    except binascii.Error as exc:
        raise EnvelopeDecodeError("sealed Factory settings are not base64") from exc


def _plain_settings(text: str, stored: Mapping[str, Any]) -> dict[str, Any]:
    """The opened JSON *text* with the plain flags of *stored* applied over it."""
    settings: dict[str, Any] = json.loads(text)
    settings.update({key: stored[key] for key in PLAIN_SETTINGS_KEYS if key in stored})
    return settings


def open_factory_settings(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The plain Factory settings in a stored ``config["factory"]`` value.

    A value without a sealed part is legacy plain text and is returned as it is.

    :raises EnvelopeCipherUnavailableError: If it is sealed and no cipher is registered.
    :raises EnvelopeDecodeError: If the sealed part is damaged.
    """
    sealed = _sealed_bytes(stored)
    if sealed is None:
        return dict(stored)
    key = _opened_key(sealed)
    text = _opened_settings.get(key)
    if text is None:
        opened = open_envelope(sealed, domain=FACTORY_ENVELOPE_DOMAIN)
        if not isinstance(opened, dict):
            raise EnvelopeDecodeError("sealed Factory settings are not an object")
        text = json.dumps(opened, separators=(",", ":"), ensure_ascii=False)
        _opened_settings.put(key, text)
    return _plain_settings(text, stored)


def open_factory_settings_batch(
    stored_values: Sequence[Any],
) -> dict[int, dict[str, Any] | Exception]:
    """Open the sealed settings among *stored_values*, one key call per chunk, and cache them.

    Returns each sealed entry's plain settings by its index, or the error that kept it from
    opening. Entries that are not sealed are absent. Warm entries make no call. A cipher
    failure fails every remaining cold entry without another call, so an outage costs one
    failing call; a damaged entry fails alone.

    :raises EnvelopeWorkspaceError: If the current workspace scope is refused.
    """
    results: dict[int, dict[str, Any] | Exception] = {}
    cold: list[tuple[int, Mapping[str, Any], bytes, _OpenedKey]] = []
    for index, stored in enumerate(stored_values):
        if not isinstance(stored, dict):
            continue
        try:
            sealed = _sealed_bytes(stored)
        except EnvelopeDecodeError as exc:
            results[index] = exc
            continue
        if sealed is None:
            continue
        key = _opened_key(sealed)
        text = _opened_settings.get(key)
        if text is None:
            cold.append((index, stored, sealed, key))
        else:
            results[index] = _plain_settings(text, stored)
    if not cold:
        return results
    column = EnvelopedJSON(_OPENED_ENVELOPE_MAX_STORED_BYTES, domain=FACTORY_ENVELOPE_DOMAIN)
    workspace_id = current_workspace_id()
    for start in range(0, len(cold), OPEN_BATCH_MAX_ENTRIES):
        chunk = cold[start : start + OPEN_BATCH_MAX_ENTRIES]
        # The managed cipher's client splits a chunk further on its own byte budget.
        try:
            opened = open_envelope_values(
                workspace_id, [(sealed, column) for _, _, sealed, _ in chunk]
            )
        except EnvelopeCipherUnavailableError as exc:
            for index, _, _, _ in cold[start:]:
                results[index] = exc
            break
        for (index, stored, _, key), value in zip(chunk, opened, strict=True):
            if isinstance(value, EnvelopeDecodeError):
                results[index] = value
            elif not isinstance(value, dict):
                results[index] = EnvelopeDecodeError("sealed Factory settings are not an object")
            else:
                text = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
                _opened_settings.put(key, text)
                results[index] = _plain_settings(text, stored)
    return results
