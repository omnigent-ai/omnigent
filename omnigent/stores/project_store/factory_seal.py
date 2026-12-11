"""Seals the Factory settings in ``projects.config`` under the Factory envelope cipher.

With a Factory cipher registered, ``config["factory"]`` is stored as
``{"enabled": <bool>, "sealed_settings": <base64 envelope>}``. ``enabled`` stays in
plain text so gates never need a key call. Everything else is opened on demand
through a per-process cache keyed by the SHA-256 of the sealed bytes, so a warm read
calls no key service. An edit writes new ciphertext, so another replica's entry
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
from collections.abc import Callable, Mapping
from typing import Any

from omnigent.db.envelope import (
    FACTORY_ENVELOPE_DOMAIN,
    EnvelopeDecodeError,
    get_envelope_cipher,
    open_envelope,
    seal,
)

#: Key under ``config["factory"]`` that holds the base64 envelope of the other settings.
SEALED_SETTINGS_KEY = "sealed_settings"
#: Settings that stay in plain text, so gates and deletion never need a key call.
#: ``files_deleting`` is set while a project's files are removed.
PLAIN_SETTINGS_KEYS = frozenset({"enabled", "files_deleting"})
#: Most opened settings kept per process, counted as UTF-8 JSON text. Least recently
#: used entries go first. A project's settings are at most 64 KiB of JSON.
OPENED_CACHE_MAX_BYTES = 64 * 1024 * 1024
#: Seconds an opened value is served before it is decrypted again, so a revoked key
#: stops being served within this window.
OPENED_CACHE_TTL_SECONDS = 600.0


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
        self._entries: OrderedDict[str, tuple[float, str, int]] = OrderedDict()
        self._total_bytes = 0

    def get(self, digest: str) -> str | None:
        with self._lock:
            entry = self._entries.get(digest)
            if entry is None:
                return None
            expires_at, text, _ = entry
            if self._clock() >= expires_at:
                self._remove(digest)
                return None
            self._entries.move_to_end(digest)
            return text

    def put(self, digest: str, text: str) -> None:
        size = len(text.encode("utf-8"))
        if size > self._max_bytes:
            return
        with self._lock:
            if digest in self._entries:
                self._remove(digest)
            self._entries[digest] = (self._clock() + self._ttl_seconds, text, size)
            self._total_bytes += size
            while self._total_bytes > self._max_bytes:
                self._remove(next(iter(self._entries)))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def _remove(self, digest: str) -> None:
        _, _, size = self._entries.pop(digest)
        self._total_bytes -= size


_opened_settings = _OpenedSettingsCache(
    max_bytes=OPENED_CACHE_MAX_BYTES, ttl_seconds=OPENED_CACHE_TTL_SECONDS
)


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
    _opened_settings.put(
        hashlib.sha256(sealed).hexdigest(),
        json.dumps(plain, separators=(",", ":"), ensure_ascii=False),
    )
    stored: dict[str, Any] = {key: settings[key] for key in PLAIN_SETTINGS_KEYS if key in settings}
    stored[SEALED_SETTINGS_KEY] = base64.b64encode(sealed).decode("ascii")
    return stored


def open_factory_settings(stored: Mapping[str, Any]) -> dict[str, Any]:
    """The plain Factory settings in a stored ``config["factory"]`` value.

    A value without a sealed part is legacy plain text and is returned as it is.

    :raises EnvelopeCipherUnavailableError: If it is sealed and no cipher is registered.
    :raises EnvelopeDecodeError: If the sealed part is damaged.
    """
    sealed_text = stored.get(SEALED_SETTINGS_KEY)
    if sealed_text is None:
        return dict(stored)
    if not isinstance(sealed_text, str):
        raise EnvelopeDecodeError("sealed Factory settings are not text")
    try:
        sealed = base64.b64decode(sealed_text, validate=True)
    except binascii.Error as exc:
        raise EnvelopeDecodeError("sealed Factory settings are not base64") from exc
    digest = hashlib.sha256(sealed).hexdigest()
    text = _opened_settings.get(digest)
    if text is None:
        opened = open_envelope(sealed, domain=FACTORY_ENVELOPE_DOMAIN)
        if not isinstance(opened, dict):
            raise EnvelopeDecodeError("sealed Factory settings are not an object")
        text = json.dumps(opened, separators=(",", ":"), ensure_ascii=False)
        _opened_settings.put(digest, text)
    settings: dict[str, Any] = json.loads(text)
    settings.update({key: stored[key] for key in PLAIN_SETTINGS_KEYS if key in stored})
    return settings
