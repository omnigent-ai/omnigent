"""The Factory seal's cache bound and expiry, and the size limit on the sealed form."""

from __future__ import annotations

import json
import random
import string

import pytest

from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.stores.project_store.factory_seal import _OpenedSettingsCache
from omnigent.stores.project_store.sqlalchemy_store import (
    _CONFIG_MAX_SERIALIZED_LEN,
    encode_config,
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
    cache.put("first", "aaaaa")
    cache.put("second", "bbbbb")
    assert cache.get("first") == "aaaaa"
    cache.put("third", "ccccc")
    assert cache.get("second") is None
    assert cache.get("first") == "aaaaa" and cache.get("third") == "ccccc"


def test_opened_cache_serves_an_entry_only_until_its_ttl_passes() -> None:
    """A revoked key stops being served once the entry expires, so it decrypts again."""
    clock = _Clock()
    cache = _OpenedSettingsCache(max_bytes=100, ttl_seconds=600.0, clock=clock)
    cache.put("digest", '{"mandate":"Ship."}')
    clock.now = 599.0
    assert cache.get("digest") == '{"mandate":"Ship."}'
    clock.now = 600.0
    assert cache.get("digest") is None


@pytest.mark.parametrize(
    ("text_length", "stored_within_limit"),
    # Both forms are measured against the limit, so a large random mandate
    # that fits as plain text can still be refused once its seal grows it.
    [(40_000, True), (60_000, False)],
)
def test_the_size_limit_applies_to_the_sealed_form_too(
    text_length: int, stored_within_limit: bool
) -> None:
    """A config that fits as plain text is refused if its seal is over the same limit."""
    rng = random.Random(3)
    alphabet = string.ascii_letters + string.digits + string.punctuation
    text = "".join(rng.choice(alphabet) for _ in range(text_length))
    config = {"factory": {"enabled": True, "instructions": text}}
    assert len(json.dumps(config, separators=(",", ":"))) <= _CONFIG_MAX_SERIALIZED_LEN
    set_envelope_cipher(_XorCipher(), domain=FACTORY_ENVELOPE_DOMAIN)
    try:
        if stored_within_limit:
            assert '"sealed_settings"' in encode_config(config)
        else:
            with pytest.raises(OmnigentError, match="project config too large") as caught:
                encode_config(config)
            assert caught.value.code == ErrorCode.INVALID_INPUT
    finally:
        set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
