"""Tests for the storage envelope of encryptable columns."""

from __future__ import annotations

import json
import random
import string
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
import zstandard
from sqlalchemy.dialects import mysql, postgresql, sqlite
from sqlalchemy.schema import CreateTable

from omnigent.db import envelope
from omnigent.db.compression import encode
from omnigent.db.envelope import (
    ENVELOPE_FORMAT,
    EnvelopeCipherUnavailableError,
    EnvelopedJSON,
    EnvelopedText,
    open_envelope,
    open_text,
    seal,
    seal_text,
    set_envelope_cipher,
)


class _XorCipher:
    """A stand-in cipher: reversible, and visibly not plaintext."""

    def __init__(self, key_id: str = "k1") -> None:
        self.key_id = key_id

    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        return {"algorithm": "test-xor", "key_id": self.key_id}, bytes(b ^ 0x5A for b in plaintext)

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        assert metadata == {"algorithm": "test-xor", "key_id": self.key_id}
        return bytes(b ^ 0x5A for b in ciphertext)


@pytest.fixture(autouse=True)
def _no_cipher() -> Iterator[None]:
    set_envelope_cipher(None)
    set_envelope_cipher(None, domain="factory")
    yield
    set_envelope_cipher(None)
    set_envelope_cipher(None, domain="factory")


def test_plaintext_round_trip_names_its_variant_up_front() -> None:
    value = {"title": "Ramp up", "links": [{"ref": "https://example.com"}], "n": 1}

    stored = seal(value)

    assert stored[:2] == bytes((ENVELOPE_FORMAT, 0x00))
    assert open_envelope(stored) == value


def test_long_values_are_compressed() -> None:
    value = {"body_md": "repeat " * 2000}

    assert len(seal(value)) < 200
    assert open_envelope(seal(value)) == value


def test_ciphertext_carries_its_metadata_and_needs_the_cipher() -> None:
    set_envelope_cipher(_XorCipher())
    stored = seal({"title": "secret"})
    assert stored[:2] == bytes((ENVELOPE_FORMAT, 0x01))
    assert b"secret" not in stored
    assert open_envelope(stored) == {"title": "secret"}

    set_envelope_cipher(None)
    with pytest.raises(EnvelopeCipherUnavailableError):
        open_envelope(stored)


def test_readers_handle_both_variants_once_a_cipher_is_configured() -> None:
    plaintext = seal(["a"])
    set_envelope_cipher(_XorCipher())

    assert open_envelope(plaintext) == ["a"]
    assert open_envelope(seal(["b"])) == ["b"]


@pytest.mark.parametrize(
    "stored",
    [
        b"",
        b"\x01",
        b"\x02\x00{}",
        b"\x01\x09{}",
        b"\x01\x01\x00",
        b"\x01\x00",
        bytes((ENVELOPE_FORMAT, 0x00)) + (encode("") or b""),
        b"\x01\x01\x00\x09{}",
        b"\x01\x01\x00\x02\xff\xfeciphertext",
        b"\x01\x01\x00\x02[]ciphertext",
        b"\x01\x01\x00\x02{}",
    ],
    ids=[
        "empty",
        "no-variant",
        "unknown-format",
        "unknown-variant",
        "truncated-metadata",
        "header-only-plaintext",
        "empty-plaintext",
        "metadata-past-the-end",
        "metadata-not-utf8",
        "metadata-not-an-object",
        "no-ciphertext",
    ],
)
def test_unknown_or_truncated_envelopes_are_rejected(stored: bytes) -> None:
    # A ValueError, so malformed input never passes for an encrypted value
    # (EnvelopeCipherUnavailableError is a RuntimeError).
    with pytest.raises(ValueError):
        open_envelope(stored)


def test_column_type_round_trips_and_bounds_the_stored_size() -> None:
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    table = sa.Table(
        "t",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("value", EnvelopedJSON(max_stored_bytes=64)),
    )
    metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(table.insert(), {"id": 1, "value": {"a": [1, 2]}})
        raw = conn.execute(sa.text("SELECT value FROM t")).scalar_one()
        assert bytes(raw)[:2] == bytes((ENVELOPE_FORMAT, 0x00))
        assert conn.execute(sa.select(table.c.value)).scalar_one() == {"a": [1, 2]}
    with pytest.raises(sa.exc.StatementError) as caught, engine.begin() as conn:
        # Random text compresses poorly, so the envelope exceeds 64 bytes.
        noise = random.Random(0).randbytes(64).hex()
        conn.execute(table.insert(), {"id": 2, "value": {"a": noise}})
    assert isinstance(caught.value.orig, ValueError)
    # This value fits in plaintext; only the complete encrypted envelope exceeds the cap.
    set_envelope_cipher(_OverheadCipher())
    with pytest.raises(sa.exc.StatementError) as encrypted, engine.begin() as conn:
        conn.execute(table.insert(), {"id": 3, "value": {"a": [1, 2]}})
    assert isinstance(encrypted.value.orig, ValueError)
    assert "exceeds 64 bytes" in str(encrypted.value.orig)


def test_differently_bounded_columns_keep_their_own_bound_on_one_engine() -> None:
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    narrow = sa.Table(
        "narrow",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("value", EnvelopedJSON(max_stored_bytes=64)),
    )
    wide = sa.Table(
        "wide",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("value", EnvelopedJSON(max_stored_bytes=4096)),
    )
    metadata.create_all(engine)
    noise = random.Random(1).randbytes(64).hex()
    # The wide column takes the value first, so a shared cached bind
    # processor would let the narrow column take it too.
    with engine.begin() as conn:
        conn.execute(wide.insert(), {"id": 1, "value": {"a": noise}})
    with pytest.raises(sa.exc.StatementError) as caught, engine.begin() as conn:
        conn.execute(narrow.insert(), {"id": 1, "value": {"a": noise}})
    assert isinstance(caught.value.orig, ValueError)


def test_values_readers_would_refuse_are_not_written() -> None:
    # The JSON text of {"a": "..."} is 8 bytes plus the string.
    at_limit = {"a": "x" * (envelope._MAX_DECODED_BYTES - 8)}
    assert open_envelope(seal(at_limit)) == at_limit

    over = {"a": "x" * (envelope._MAX_DECODED_BYTES - 7)}
    with pytest.raises(ValueError, match="exceeds"):
        seal(over)


# ── Text ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    ["", "Prefers tabs", "é" * 40, "".join(random.Random(0).choices(string.printable, k=5_000))],
    ids=["empty", "short", "multibyte", "long"],
)
def test_text_round_trips_behind_its_variant_bytes(text: str) -> None:
    stored = seal_text(text)

    assert stored[:2] == bytes((ENVELOPE_FORMAT, 0x00))
    assert stored[2:] == encode(text)
    assert open_text(stored, max_decoded_bytes=16_383) == text
    assert open_text(memoryview(stored), max_decoded_bytes=16_383) == text


def test_encrypted_text_needs_the_cipher() -> None:
    set_envelope_cipher(_XorCipher())
    stored = seal_text("secret note")
    assert stored[:2] == bytes((ENVELOPE_FORMAT, 0x01))
    assert b"secret" not in stored
    assert open_text(stored, max_decoded_bytes=100) == "secret note"

    set_envelope_cipher(None)
    with pytest.raises(EnvelopeCipherUnavailableError):
        open_text(stored, max_decoded_bytes=100)


@pytest.mark.parametrize(
    "stored",
    [
        b"\x00\x00\x00plain",
        b"\x01\x00plain",
        b"\x01\x00",
        b"\x01\x00\x00\x01not zstd",
        b"\x01\x01\x00\x02{}",
    ],
    ids=["bare-frame", "unframed-plaintext", "no-frame", "corrupt-frame", "no-ciphertext"],
)
def test_unreadable_text_envelopes_are_rejected(stored: bytes) -> None:
    with pytest.raises(ValueError):
        open_text(stored, max_decoded_bytes=16_383)


def test_text_decompression_is_bounded() -> None:
    bomb = bytes((ENVELOPE_FORMAT, 0x00, 0x00, 0x01)) + zstandard.ZstdCompressor().compress(
        b"x" * 100_000
    )

    with pytest.raises(ValueError):
        open_text(bomb, max_decoded_bytes=16_383)


@pytest.mark.parametrize(
    "value",
    [
        "x" * 10,
        # Short random text is still framed with zstd but barely shrinks.
        "".join(random.Random(1).choices(string.printable, k=100)),
    ],
    ids=["raw", "zstd"],
)
def test_text_writes_are_bounded_including_the_envelope(value: str) -> None:
    stored = len(seal_text(value))
    assert stored >= len(value.encode())

    assert EnvelopedText(stored).process_bind_param(value, sqlite.dialect()) == seal_text(value)
    with pytest.raises(ValueError, match="exceeds"):
        EnvelopedText(stored - 1).process_bind_param(value, sqlite.dialect())


@pytest.mark.parametrize("limit", [16_383, 2_100])
def test_text_that_compresses_well_is_still_bounded_so_it_stays_readable(limit: int) -> None:
    column = EnvelopedText(limit)

    at_limit = column.process_bind_param("x" * limit, sqlite.dialect())
    assert at_limit is not None
    assert column.process_result_value(at_limit, sqlite.dialect()) == "x" * limit
    with pytest.raises(ValueError, match="exceeds"):
        column.process_bind_param("x" * (limit + 1), sqlite.dialect())


def test_a_text_bound_above_the_column_admits_compressible_text() -> None:
    column = EnvelopedText(2_000, max_text_bytes=8_000)

    stored = column.process_bind_param("x" * 8_000, sqlite.dialect())
    assert stored is not None and len(stored) <= 2_000
    assert column.process_result_value(stored, sqlite.dialect()) == "x" * 8_000
    with pytest.raises(ValueError, match="text exceeds 8000"):
        column.process_bind_param("x" * 8_001, sqlite.dialect())
    noise = "".join(random.Random(2).choices(string.printable, k=4_000))
    with pytest.raises(ValueError, match="stored value exceeds 2000"):
        column.process_bind_param(noise, sqlite.dialect())


def test_text_none_round_trips_as_null() -> None:
    column = EnvelopedText(100)

    assert column.process_bind_param(None, sqlite.dialect()) is None
    assert column.process_result_value(None, sqlite.dialect()) is None


def test_the_text_column_declares_its_bound_where_the_engine_can() -> None:
    table = sa.Table("t", sa.MetaData(), sa.Column("body", EnvelopedText(16_383)))

    def ddl(dialect: sa.Dialect) -> str:
        return str(CreateTable(table).compile(dialect=dialect))

    assert "body VARBINARY(16383)" in ddl(mysql.dialect())
    assert "body BYTEA" in ddl(postgresql.dialect())
    assert "body BLOB" in ddl(sqlite.dialect())


class _BatchCipher(_XorCipher):
    def __init__(self, key_id: str = "k1") -> None:
        super().__init__(key_id)
        self.calls: list[tuple[str, int, int]] = []
        self.damage: int | None = None
        self.failure: str | None = None

    def encrypt_many(
        self, workspace_id: int, plaintexts: list[bytes]
    ) -> list[tuple[dict[str, str], bytes]]:
        self.calls.append(("encrypt", workspace_id, len(plaintexts)))
        if self.failure == "encrypt":
            raise RuntimeError("key service unavailable")
        result = [super(_BatchCipher, self).encrypt(value) for value in plaintexts]
        return result[:-1] if self.failure == "count" else result

    def decrypt_many(
        self, workspace_id: int, items: list[tuple[dict[str, str], bytes]]
    ) -> list[bytes | envelope.EnvelopeDecodeError]:
        self.calls.append(("decrypt", workspace_id, len(items)))
        if self.failure == "decrypt":
            raise RuntimeError("key service unavailable")
        result: list[bytes | envelope.EnvelopeDecodeError] = [
            super(_BatchCipher, self).decrypt(*item) for item in items
        ]
        if self.damage is not None:
            result[self.damage] = envelope.EnvelopeDecodeError("damaged item")
        if self.failure == "count":
            return result[:-1]
        return result


@pytest.mark.parametrize("workspace", [0, 27])
@pytest.mark.parametrize("batched", [False, True])
def test_batch_helpers_preserve_mixed_types_order_bounds_and_domains(
    workspace: int, batched: bool
) -> None:
    from omnigent.db.db_models import workspace_scope

    factory = _BatchCipher("factory") if batched else _XorCipher("factory")
    default = _BatchCipher("default") if batched else _XorCipher("default")
    set_envelope_cipher(factory, domain="factory")
    set_envelope_cipher(default)
    text_column = EnvelopedText(1024, domain="factory")
    json_column = EnvelopedJSON(128, domain="factory")
    values = [
        ("123", text_column),
        ({"title": "other"}, EnvelopedJSON(256)),
        (123, json_column),
        ("", text_column),
    ]
    with workspace_scope(workspace):
        stored = envelope.seal_envelope_values(workspace, values)
        assert all(item[:2] == b"\x01\x01" for item in stored)
        assert envelope.open_envelope_values(
            workspace, [(item, column) for item, (_, column) in zip(stored, values, strict=True)]
        ) == [value for value, _ in values]
        assert envelope.open_text(stored[0], max_decoded_bytes=1024, domain="factory") == "123"
        assert envelope.get_envelope_cipher(domain="factory") is factory
        if isinstance(factory, _BatchCipher) and isinstance(default, _BatchCipher):
            assert factory.calls == [("encrypt", workspace, 3), ("decrypt", workspace, 3)]
            assert default.calls == [("encrypt", workspace, 1), ("decrypt", workspace, 1)]


def test_factory_registration_does_not_change_default_columns_or_legacy_reads(
    caplog: pytest.LogCaptureFixture,
) -> None:
    legacy = seal({"legacy": True})
    before = envelope.PLAINTEXT_READS["factory"]
    cipher = _BatchCipher()
    set_envelope_cipher(cipher, domain="factory")
    assert seal({"default": True})[:2] == b"\x01\x00"
    assert open_envelope(legacy, domain="factory") == {"legacy": True}
    assert envelope.PLAINTEXT_READS["factory"] == before + 1
    assert "legacy" not in caplog.text
    assert "factory" in caplog.text
    set_envelope_cipher(None, domain="factory")
    assert envelope.get_envelope_cipher(domain="factory") is None
    assert envelope.get_envelope_cipher() is None


@pytest.mark.parametrize("text", [False, True])
def test_batch_size_bounds_match_column_types(text: bool) -> None:
    from omnigent.db.db_models import current_workspace_id

    workspace = current_workspace_id()
    seal_many = envelope.seal_text_envelopes if text else envelope.seal_envelopes
    open_many = envelope.open_text_envelopes if text else envelope.open_envelopes
    value = "compressible " * 2000
    kwargs = {"max_stored_bytes": 16383, "domain": "default"}
    if text:
        with pytest.raises(envelope.EnvelopeSizeError):
            seal_many(workspace, [value], **kwargs)
        with pytest.raises(envelope.EnvelopeDecodeError):
            open_many(workspace, [seal_text(value)], **kwargs)
    else:
        stored = seal_many(workspace, [value], **kwargs)
        assert open_many(workspace, stored, **kwargs) == [value]
    with pytest.raises(envelope.EnvelopeSizeError):
        seal_many(workspace, ["abcd"], max_stored_bytes=1, domain="default")
    with pytest.raises(envelope.EnvelopeDecodeError):
        raw = seal_text("abcd") if text else seal("abcd")
        open_many(workspace, [raw], max_stored_bytes=1, domain="default")
    set_envelope_cipher(_BatchCipher())
    raw = seal_text("abcd") if text else seal("abcd")
    bound = len(raw)
    assert seal_many(workspace, ["abcd"], max_stored_bytes=bound, domain="default") == [raw]
    assert open_many(workspace, [raw], max_stored_bytes=bound, domain="default") == ["abcd"]
    with pytest.raises(envelope.EnvelopeSizeError):
        seal_many(workspace, ["abcd"], max_stored_bytes=bound - 1, domain="default")
    with pytest.raises(envelope.EnvelopeDecodeError):
        open_many(workspace, [raw], max_stored_bytes=bound - 1, domain="default")


@pytest.mark.parametrize("failure", ["encrypt", "decrypt", "count", "damage", "header", "scope"])
def test_batch_failure_kinds_and_workspace_checks(failure: str) -> None:
    from omnigent.db.db_models import current_workspace_id

    workspace = current_workspace_id()
    cipher = _BatchCipher()
    set_envelope_cipher(cipher, domain="factory")
    kwargs = {"max_stored_bytes": 1024, "domain": "factory"}
    values = [{"n": 0}, {"n": 1}, {"n": 2}]
    stored = envelope.seal_envelopes(workspace, values, **kwargs)
    if failure == "scope":
        cipher.calls.clear()
        assert not issubclass(envelope.EnvelopeWorkspaceError, ValueError)
        with pytest.raises(envelope.EnvelopeWorkspaceError):
            envelope.open_envelopes(workspace + 1, stored, **kwargs)
        with pytest.raises(envelope.EnvelopeWorkspaceError):
            envelope.seal_envelopes(workspace + 1, values, **kwargs)
        assert cipher.calls == []
    elif failure in ("damage", "header"):
        if failure == "damage":
            cipher.damage = 1
        else:
            stored[1] = b"broken"
        opened = envelope.open_json_envelope_page(workspace, stored, **kwargs)
        assert opened[0] == values[0] and opened[2] == values[2]
        assert isinstance(opened[1], envelope.EnvelopeDecodeError)
        with pytest.raises(envelope.EnvelopeDecodeError):
            envelope.open_envelopes(workspace, stored, **kwargs)
    else:
        cipher.failure = failure
        if failure in ("encrypt", "count"):
            with pytest.raises(EnvelopeCipherUnavailableError):
                envelope.seal_envelopes(workspace, values, **kwargs)
        if failure in ("decrypt", "count"):
            with pytest.raises(EnvelopeCipherUnavailableError):
                envelope.open_envelopes(workspace, stored, **kwargs)


def test_column_domain_is_part_of_the_sqlalchemy_type_cache() -> None:
    assert (
        EnvelopedText(1024, domain="factory")._static_cache_key
        != EnvelopedText(1024)._static_cache_key
    )
    assert (
        EnvelopedJSON(1024, domain="factory")._static_cache_key
        != EnvelopedJSON(1024)._static_cache_key
    )


@pytest.mark.parametrize("damage", [False, True])
def test_single_value_cipher_fallback_preserves_damage_slots(
    monkeypatch: pytest.MonkeyPatch,
    damage: bool,
) -> None:
    from omnigent.db.db_models import current_workspace_id

    cipher = _XorCipher()
    set_envelope_cipher(cipher)
    workspace = current_workspace_id()
    bounds = {"max_stored_bytes": 1024, "domain": "default"}
    stored = envelope.seal_envelopes(workspace, [0, 1, 2], **bounds)
    decrypt = cipher.decrypt
    calls = 0

    def fail_one(metadata: dict[str, str], ciphertext: bytes) -> bytes:
        nonlocal calls
        calls += 1
        if calls == 2:
            if damage:
                raise envelope.EnvelopeDecodeError("damaged")
            raise RuntimeError("unavailable")
        return decrypt(metadata, ciphertext)

    monkeypatch.setattr(cipher, "decrypt", fail_one)
    if damage:
        opened = envelope.open_json_envelope_page(workspace, stored, **bounds)
        assert opened[0] == 0 and opened[2] == 2
        assert isinstance(opened[1], envelope.EnvelopeDecodeError)
    else:
        with pytest.raises(EnvelopeCipherUnavailableError):
            envelope.open_json_envelope_page(workspace, stored, **bounds)


class _OverheadCipher:
    def encrypt(self, plaintext: bytes) -> tuple[dict[str, str], bytes]:
        # Empty metadata and the envelope header use six bytes of the budget.
        return {}, b"x" * (envelope.ENVELOPE_CIPHER_OVERHEAD_MAX - 6) + plaintext

    def decrypt(self, metadata: dict[str, str], ciphertext: bytes) -> bytes:
        assert metadata == {}
        return ciphertext[envelope.ENVELOPE_CIPHER_OVERHEAD_MAX - 6 :]


def _factory_capacity_cases() -> dict[tuple[str, str], Any]:
    from omnigent.db import beta_factory_models, db_models
    from omnigent.factory import identity_store, tickets

    rng = random.Random(1)

    def text(length: int) -> str:
        return "".join(chr(rng.randrange(0x10000, 0x110000)) for _ in range(length))

    values = {
        ("project_tickets", "title"): text(tickets.TITLE_MAX_CHARS),
        ("project_tickets", "description"): text(tickets.DESCRIPTION_MAX_CHARS),
        # Label collections are byte-bounded: all 20 labels at their character limits
        # do not fit even without encryption. Cover one maximal label here.
        ("project_tickets", "tags"): [
            {
                "key": text(tickets.LABEL_KEY_MAX_CHARS),
                "value": text(tickets.LABEL_VALUE_MAX_CHARS),
            }
        ],
        ("project_tickets", "latest_update"): text(tickets.LATEST_UPDATE_MAX_CHARS),
        ("project_ticket_events", "payload"): {"text": text(tickets.COMMENT_MAX_CHARS)},
        ("project_ticket_sessions", "involvement"): text(tickets.INVOLVEMENT_MAX_CHARS),
        ("project_identities", "name"): text(identity_store.IDENTITY_NAME_MAX_CHARS),
        ("project_identities", "instructions"): text(
            identity_store.IDENTITY_INSTRUCTIONS_MAX_BYTES // 4
        ),
    }
    # The feature board's summaries and plan, and the identity scope, are bounded like the rest.
    ticket_table = db_models.SqlProjectTicket.__table__
    for column_name in ("completion_summary", "plan", "review_summary"):
        budget = (
            ticket_table.c[column_name].type.max_stored_bytes
            - envelope.ENVELOPE_CIPHER_OVERHEAD_MAX
            - 32
        )
        values[ticket_table.name, column_name] = text(budget // 4)
    scope_column = db_models.SqlProjectIdentity.__table__.c.scope.type
    scope_budget = scope_column.max_stored_bytes - envelope.ENVELOPE_CIPHER_OVERHEAD_MAX - 32
    values["project_identities", "scope"] = {"owns": [text(scope_budget // 4)]}
    for model in (
        beta_factory_models.SqlBetaFactoryDoc,
        beta_factory_models.SqlBetaFactoryEvent,
        beta_factory_models.SqlBetaFactoryQueue,
    ):
        # Versioned beta documents have a stored-byte cap, not a character cap.
        column = model.__table__.c.payload.type
        budget = column.max_stored_bytes - envelope.ENVELOPE_CIPHER_OVERHEAD_MAX - 32
        values[model.__tablename__, "payload"] = {"v": 1, "text": text(budget // 4)}
    return values


_FACTORY_CAPACITY_CASES = _factory_capacity_cases()


@pytest.mark.parametrize(
    "table_name,column_name,value",
    [
        pytest.param(*key, value, id="-".join(key))
        for key, value in _FACTORY_CAPACITY_CASES.items()
    ],
)
def test_factory_column_capacity_includes_cipher_overhead(
    table_name: str,
    column_name: str,
    value: Any,
) -> None:
    from omnigent.db import beta_factory_models, db_models

    models = [
        db_models.SqlProjectTicket,
        db_models.SqlProjectTicketEvent,
        db_models.SqlProjectTicketSession,
        db_models.SqlProjectIdentity,
        beta_factory_models.SqlBetaFactoryDoc,
        beta_factory_models.SqlBetaFactoryEvent,
        beta_factory_models.SqlBetaFactoryQueue,
    ]
    columns = {
        (model.__tablename__, col.name): col.type
        for model in models
        for col in model.__table__.columns
        if isinstance(col.type, EnvelopedJSON | EnvelopedText)
    }
    assert columns.keys() == _FACTORY_CAPACITY_CASES.keys(), (
        "every Factory envelope column needs an executed capacity case"
    )
    column = columns[table_name, column_name]
    assert column.domain == envelope.FACTORY_ENVELOPE_DOMAIN
    set_envelope_cipher(_OverheadCipher(), domain=envelope.FACTORY_ENVELOPE_DOMAIN)
    stored = column.process_bind_param(value, sqlite.dialect())
    assert stored is not None and len(stored) <= column.max_stored_bytes
    raw = (
        value
        if isinstance(column, EnvelopedText)
        else json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    )
    assert len(stored) == len(encode(raw)) + envelope.ENVELOPE_CIPHER_OVERHEAD_MAX
    assert column.process_result_value(stored, sqlite.dialect()) == value


@pytest.mark.parametrize("batched", [False, True])
@pytest.mark.parametrize("operation", ["encrypt", "decrypt"])
def test_cipher_workspace_errors_are_never_reclassified(
    monkeypatch: pytest.MonkeyPatch,
    batched: bool,
    operation: str,
) -> None:
    from omnigent.db.db_models import current_workspace_id

    cipher = _BatchCipher() if batched else _XorCipher()
    set_envelope_cipher(cipher)
    workspace = current_workspace_id()
    bounds = {"max_stored_bytes": 1024, "domain": "default"}
    stored = envelope.seal_envelopes(workspace, ["value"], **bounds)
    failure = envelope.EnvelopeWorkspaceError("wrong workspace")

    def mismatch(*_args):
        raise failure

    monkeypatch.setattr(cipher, operation + ("_many" if batched else ""), mismatch)
    with pytest.raises(envelope.EnvelopeWorkspaceError) as caught:
        if operation == "encrypt":
            envelope.seal_envelopes(workspace, ["value"], **bounds)
        else:
            envelope.open_envelopes(workspace, stored, **bounds)
    assert caught.value is failure
    if operation == "decrypt" and not batched:
        with pytest.raises(envelope.EnvelopeWorkspaceError) as scalar:
            envelope.open_envelope(stored[0])
        assert scalar.value is failure


@pytest.mark.parametrize("text", [False, True])
def test_legacy_ciphertext_is_compatible_when_domains_share_the_legacy_cipher(text: bool) -> None:
    cipher = _BatchCipher()
    set_envelope_cipher(cipher)
    value = "Legacy text" if text else {"legacy": [1, "value"]}
    seal_value = seal_text if text else seal
    open_value = open_text if text else open_envelope
    bounds = {"max_decoded_bytes": 1024} if text else {}
    legacy = seal_value(value)
    set_envelope_cipher(cipher, domain=envelope.FACTORY_ENVELOPE_DOMAIN)
    assert open_value(legacy, domain=envelope.FACTORY_ENVELOPE_DOMAIN, **bounds) == value
    updated = seal_value(value, domain=envelope.FACTORY_ENVELOPE_DOMAIN)
    assert open_value(updated, **bounds) == value
