"""An outside key service for Factory's sealed settings, for tests that open them."""

from __future__ import annotations

import asyncio
import os
import threading

from omnigent.db.envelope import FACTORY_ENVELOPE_DOMAIN, set_envelope_cipher
from omnigent.stores.project_store.factory_seal import clear_opened_settings_cache


def _xor(data: bytes, key: bytes) -> bytes:
    return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))


def _on_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class CountingKeyService:
    """Counts single and batch decrypts, and records where each ran.

    Each ciphertext gets a new nonce. ``fail_decrypt`` makes every decrypt raise, as a key
    outage does. ``loop_decrypts`` counts decrypts that ran on an event loop's thread.
    """

    def __init__(self) -> None:
        self.fail_decrypt = False
        self.threads: list[int] = []
        self.reset()

    def reset(self) -> None:
        self.encrypts = 0
        self.decrypts = 0
        self.batch_calls = 0
        self.loop_decrypts = 0

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        self.encrypts += 1
        nonce = os.urandom(16)
        return {"algorithm": "test-xor", "nonce": nonce.hex()}, _xor(plaintext, nonce)

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        self.decrypts += 1
        self._record()
        if self.fail_decrypt:
            raise RuntimeError("key service offline")
        return _xor(ciphertext, bytes.fromhex(metadata["nonce"]))

    def decrypt_many(
        self, workspace_id: int, items: list[tuple[dict[str, str], bytes]]
    ) -> list[bytes]:
        self.batch_calls += 1
        self._record()
        if self.fail_decrypt:
            raise RuntimeError("key service offline")
        return [
            _xor(ciphertext, bytes.fromhex(metadata["nonce"])) for metadata, ciphertext in items
        ]

    def _record(self) -> None:
        self.threads.append(threading.get_ident())
        if _on_event_loop():
            self.loop_decrypts += 1


def register_key_service(service: CountingKeyService) -> None:
    """Make *service* the Factory cipher and forget any opened settings from before."""
    set_envelope_cipher(service, domain=FACTORY_ENVELOPE_DOMAIN)
    clear_opened_settings_cache()


def unregister_key_service() -> None:
    set_envelope_cipher(None, domain=FACTORY_ENVELOPE_DOMAIN)
    clear_opened_settings_cache()
