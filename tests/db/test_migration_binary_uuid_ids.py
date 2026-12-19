"""The binary-uuid migration's id conversion keeps well-formed ids and remaps junk stably."""

from __future__ import annotations

import hashlib
import importlib
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

_HEX = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def migration() -> ModuleType:
    return importlib.import_module(
        "omnigent.db.migrations.versions.z7a2b3c4d5e6_convert_ids_to_binary_uuid"
    )


@pytest.mark.parametrize(
    "value",
    [_HEX, "01234567-89ab-cdef-0123-456789abcdef", f"conv_{_HEX}"],
    ids=["bare", "dashed", "prefixed"],
)
def test_well_formed_ids_decode_to_their_bytes(migration: ModuleType, value: str) -> None:
    assert migration._id_to_bytes(value) == bytes.fromhex(_HEX)


def test_junk_ids_remap_to_the_same_bytes_wherever_they_appear(migration: ModuleType) -> None:
    junk = "local-host-1"
    remapped = migration._id_to_bytes(junk)

    assert len(remapped) == 16
    assert remapped == hashlib.md5(junk.encode(), usedforsecurity=False).digest()
    # A column that references the junk id converts to the same bytes.
    assert migration._id_to_bytes(junk) == remapped
    assert migration._id_to_bytes("other-junk") != remapped


def test_junk_ids_convert_where_md5_is_restricted(
    migration: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A FIPS host refuses md5 unless the caller marks the use as non-security.
    def restricted_md5(data: bytes = b"", **kwargs: Any) -> Any:
        if kwargs.get("usedforsecurity") is not False:
            raise ValueError("[digital envelope routines] unsupported")
        return hashlib.md5(data, usedforsecurity=False)

    monkeypatch.setattr(migration, "hashlib", SimpleNamespace(md5=restricted_md5))

    assert (
        migration._id_to_bytes("local-host-1")
        == hashlib.md5(b"local-host-1", usedforsecurity=False).digest()
    )
