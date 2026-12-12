"""An outside key service for Factory's sealed settings, for tests that open them."""

from __future__ import annotations

import asyncio
import os
import threading
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import pytest

from omnigent.db import envelope
from omnigent.db.envelope import (
    DEFAULT_ENVELOPE_DOMAIN,
    FACTORY_ENVELOPE_DOMAIN,
    set_envelope_cipher,
)
from omnigent.stores.project_store import factory_seal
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
        self.batch_sizes: list[int] = []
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
        self.batch_sizes.append(len(items))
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


class FactoryDecryptAudit:
    """Envelope decrypts during one test, split by whether sealed project settings opened them."""

    def __init__(self) -> None:
        self.calls = 0
        self.ciphertexts = 0
        self.sealed_loop_stacks: list[str] = []
        self.other_loop_sites: list[str] = []
        self._sealed_open = threading.local()

    def enter_sealed_open(self) -> None:
        self._sealed_open.depth = getattr(self._sealed_open, "depth", 0) + 1

    def exit_sealed_open(self) -> None:
        self._sealed_open.depth -= 1

    def record(self, ciphertexts: int) -> None:
        self.calls += 1
        self.ciphertexts += ciphertexts
        if not _on_event_loop():
            return
        if getattr(self._sealed_open, "depth", 0):
            self.sealed_loop_stacks.append("".join(traceback.format_stack(limit=30)))
        else:
            self.other_loop_sites.append(_caller_site())


def _caller_site() -> str:
    """The nearest frame in omnigent/ outside its db package, as ``file:line function``."""
    for frame in reversed(traceback.extract_stack()):
        if "/omnigent/" in frame.filename and "/omnigent/db/" not in frame.filename:
            relative = frame.filename.split("/omnigent/", 1)[1]
            return f"omnigent/{relative}:{frame.lineno} {frame.name}"
    return "unknown"


class _RecordingCipher:
    """Wraps a registered cipher, recording each decrypt and passing other calls through."""

    def __init__(self, cipher: Any, audit: FactoryDecryptAudit) -> None:
        self._cipher = cipher
        self._audit = audit

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._cipher, name)
        if name == "decrypt":

            def decrypt(metadata: dict[str, str], ciphertext: bytes) -> bytes:
                self._audit.record(1)
                return attribute(metadata, ciphertext)

            return decrypt
        if name == "decrypt_many":

            def decrypt_many(workspace_id: int, items: list[Any]) -> list[Any]:
                self._audit.record(len(items))
                return attribute(workspace_id, items)

            return decrypt_many
        return attribute


def _marking_sealed_open(
    original: Callable[..., Any], audit: FactoryDecryptAudit
) -> Callable[..., Any]:
    """Wrap one of factory_seal's envelope opens, so decrypts it runs are marked as sealed."""

    def opened(*args: Any, **kwargs: Any) -> Any:
        audit.enter_sealed_open()
        try:
            return original(*args, **kwargs)
        finally:
            audit.exit_sealed_open()

    return opened


@contextmanager
def audit_factory_decrypts() -> Iterator[FactoryDecryptAudit]:
    """Record every envelope decrypt for the block, and which ones are sealed project settings."""
    audit = FactoryDecryptAudit()
    lookup = envelope.get_envelope_cipher

    def recording_lookup(*, domain: str = DEFAULT_ENVELOPE_DOMAIN) -> Any:
        cipher = lookup(domain=domain)
        return None if cipher is None else _RecordingCipher(cipher, audit)

    with (
        mock.patch.object(envelope, "get_envelope_cipher", recording_lookup),
        mock.patch.object(
            factory_seal,
            "open_envelope",
            _marking_sealed_open(factory_seal.open_envelope, audit),
        ),
        mock.patch.object(
            factory_seal,
            "open_envelope_values",
            _marking_sealed_open(factory_seal.open_envelope_values, audit),
        ),
    ):
        yield audit


def run_factory_decrypt_audit(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fixture body: fail on any sealed-settings decrypt on an event loop; record the rest.

    Other envelope decrypts on the loop are reported in the test's user properties and do not
    fail it: ticket and identity row opens still run on the loop on main, outside this audit.
    """
    with audit_factory_decrypts() as audit:
        yield
    properties = request.node.user_properties
    properties.append(("factory_decrypt_calls", audit.calls))
    properties.append(("factory_decrypt_ciphertexts", audit.ciphertexts))
    properties.append(("factory_sealed_loop_decrypts", len(audit.sealed_loop_stacks)))
    properties.extend(("factory_other_loop_site", site) for site in audit.other_loop_sites)
    assert not audit.sealed_loop_stacks, (
        "Sealed Factory settings decrypted on an event loop:\n"
        + "\n".join(audit.sealed_loop_stacks)
    )
