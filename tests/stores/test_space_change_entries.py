"""Change entries name their record and version from v3 on; older entries stay readable."""

from __future__ import annotations

from pathlib import Path

from omnigent.spaces.changes import (
    CURSOR_PREFIX_V2,
    CURSOR_PREFIX_V3,
    ChangeEntry,
    ChangeLog,
    decode_cursor,
    encode_cursor,
)
from omnigent.stores.space_store.local import LocalSpaceFiles

SPACE = "a" * 32


def _log(tmp_path: Path) -> ChangeLog:
    root = tmp_path / "scope"
    temporary = tmp_path / "tmp"
    root.mkdir()
    temporary.mkdir()
    return ChangeLog(LocalSpaceFiles(root, temporary), "data")


def test_a_note_with_its_record_reads_back_with_the_record_and_version(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("cards", record_id="r1", version="v9", deleted=True)

    batch = log.read(ChangeLog.current_bucket())

    assert batch.entries == (ChangeEntry("cards", id="r1", version="v9", deleted=True),)
    assert batch.collections == frozenset({"cards"})


def test_a_plain_note_reads_back_without_an_id(tmp_path: Path) -> None:
    log = _log(tmp_path)
    log.note("cards")

    assert log.read(ChangeLog.current_bucket()).entries == (ChangeEntry("cards"),)


def test_the_cursor_prefix_v2_stays_the_polling_default_and_v3_is_accepted() -> None:
    assert encode_cursor(SPACE, 1, 2).startswith(f"{CURSOR_PREFIX_V2}.")
    v3 = encode_cursor(SPACE, 1, 2, prefix=CURSOR_PREFIX_V3)

    assert v3 == f"c3.{SPACE}.1.2"
    assert decode_cursor(v3, SPACE) == (1, 2)
    assert decode_cursor(f"c3.{'b' * 32}.1.2", SPACE) is None
