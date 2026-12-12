"""The Factory seal's cache bound and expiry, and the size limit on the sealed form."""

from __future__ import annotations

import json
import random
import string
from typing import Any

import pytest

from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.project_store.factory_seal import (
    _OpenedSettingsCache,
    clear_opened_settings_cache,
    open_factory_settings,
    open_factory_settings_batch,
    plain_config_length,
    stored_factory_settings,
)
from omnigent.stores.project_store.sqlalchemy_store import (
    _CONFIG_MAX_SERIALIZED_LEN,
    encode_config,
)
from tests._helpers.factory_key import (
    CountingKeyService,
    register_key_service,
    unregister_key_service,
)
from tests.db.test_envelope import _XorCipher


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_opened_cache_evicts_the_least_recently_used_entry_past_its_byte_bound() -> None:
    """Eviction keeps memory bounded, and a read keeps an entry from being the next to go."""
    cache = _OpenedSettingsCache(max_bytes=10, ttl_seconds=100.0, clock=_Clock())
    cache.put((0, "first"), "aaaaa")
    cache.put((0, "second"), "bbbbb")
    assert cache.get((0, "first")) == "aaaaa"
    cache.put((0, "third"), "ccccc")
    assert cache.get((0, "second")) is None
    assert cache.get((0, "first")) == "aaaaa" and cache.get((0, "third")) == "ccccc"


def test_opened_cache_serves_an_entry_only_until_its_ttl_passes() -> None:
    """A revoked key stops being served once the entry expires, so it decrypts again."""
    clock = _Clock()
    cache = _OpenedSettingsCache(max_bytes=100, ttl_seconds=600.0, clock=clock)
    cache.put((0, "digest"), '{"mandate":"Ship."}')
    clock.now = 599.0
    assert cache.get((0, "digest")) == '{"mandate":"Ship."}'
    clock.now = 600.0
    assert cache.get((0, "digest")) is None


@pytest.mark.parametrize(
    ("text_length", "stored_within_limit"),
    # Both forms are measured against the limit, so a large random mandate
    # that fits as plain text can still be refused once its seal grows it.
    # 58,000 is just under the ceiling this cipher allows for these instructions.
    [(40_000, True), (58_000, True), (60_000, False)],
)
def test_the_size_limit_applies_to_the_sealed_form_too(
    text_length: int, stored_within_limit: bool
) -> None:
    """A config that fits as plain text is refused if its seal is over the same limit."""
    rng = random.Random(3)
    alphabet = string.ascii_letters + string.digits + string.punctuation
    text = "".join(rng.choice(alphabet) for _ in range(text_length))
    config = {"factory": {"enabled": True, "instructions": text}}
    plain_length = len(json.dumps(config, separators=(",", ":")))
    assert plain_length <= _CONFIG_MAX_SERIALIZED_LEN
    set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        if stored_within_limit:
            assert '"sealed_settings"' in encode_config(config)
        else:
            with pytest.raises(OmnigentError) as caught:
                encode_config(config)
            assert caught.value.code == ErrorCode.INVALID_INPUT
            assert str(caught.value) == (
                f"project config too large: {plain_length:,} bytes of settings as plain text, "
                f"which is over the {_CONFIG_MAX_SERIALIZED_LEN:,}-byte limit once encrypted"
            )
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)


@pytest.mark.parametrize(
    "settings",
    [
        {"enabled": True, "mandate": 'Ünïcode 🚀 `*_` and "quotes"'},
        {"enabled": False},
        {"files_deleting": True, "mandate": "x"},
        {"enabled": True},
        {},
    ],
)
def test_plain_length_matches_the_opened_json_without_opening_the_seal(
    settings: dict[str, Any],
) -> None:
    """The size check measures the opened config exactly, including flag-only and empty parts."""
    set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        config = {"host_type": "managed", "factory": settings}
        stored = {**config, "factory": stored_factory_settings(settings)}
        opened = {**config, "factory": open_factory_settings(stored["factory"])}
        assert plain_config_length(stored) == len(json.dumps(opened, separators=(",", ":")))
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)


def test_plain_length_of_a_row_without_a_stored_length_opens_it_once() -> None:
    """A seal written before its length was stored is measured by opening it."""
    set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        settings = {"enabled": True, "mandate": "Written before the length was stored."}
        stored_factory = stored_factory_settings(settings)
        del stored_factory["sealed_length"]
        config = {"host_type": "managed", "factory": stored_factory}
        opened = {**config, "factory": open_factory_settings(stored_factory)}
        assert plain_config_length(config) == len(json.dumps(opened, separators=(",", ":")))
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)


def test_a_batch_open_reads_a_null_seal_as_plain_settings_without_a_key_call() -> None:
    """A null seal is legacy plain text, as the single open reads it, so a page holding one
    makes no key call and lists its settings."""
    set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        stored = {"enabled": True, "sealed_settings": None, "mandate": "Legacy plain text."}
        assert open_factory_settings_batch([stored]) == {}
        assert open_factory_settings(stored)["mandate"] == "Legacy plain text."
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)


def _sealed_mandates(count: int) -> tuple[list[dict[str, Any]], list[str]]:
    mandates = [f"Page mandate {number}." for number in range(count)]
    stored_values = [
        stored_factory_settings({"enabled": True, "mandate": mandate}) for mandate in mandates
    ]
    return stored_values, mandates


@pytest.mark.parametrize(
    ("count", "chunk_sizes"),
    # A page at the bound opens in one call; past it, each call carries at most the bound.
    [(200, [200]), (201, [200, 1]), (401, [200, 200, 1])],
)
def test_a_cold_batch_opens_in_chunks_of_the_page_bound(
    count: int, chunk_sizes: list[int]
) -> None:
    """A cold batch makes one key call per page-sized chunk, none larger than the bound."""
    key_service = CountingKeyService()
    register_key_service(key_service)
    try:
        stored_values, mandates = _sealed_mandates(count)
        clear_opened_settings_cache()
        key_service.reset()
        opened = open_factory_settings_batch(stored_values)
        assert [opened[index]["mandate"] for index in range(count)] == mandates
        assert key_service.batch_sizes == chunk_sizes and key_service.decrypts == 0
    finally:
        unregister_key_service()


def test_a_key_outage_on_a_cold_batch_stops_after_its_first_call() -> None:
    """After one failed chunk, the batch's remaining cold entries fail without another call."""
    key_service = CountingKeyService()
    register_key_service(key_service)
    try:
        stored_values, _ = _sealed_mandates(401)
        clear_opened_settings_cache()
        key_service.reset()
        key_service.fail_decrypt = True
        opened = open_factory_settings_batch(stored_values)
        assert key_service.batch_sizes == [200]
        assert len(opened) == 401
        assert all(isinstance(result, Exception) for result in opened.values())
    finally:
        unregister_key_service()
