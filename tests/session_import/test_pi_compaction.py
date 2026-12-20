"""Pi import compaction boundaries and their lookup cost."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.session_import import local as local_import
from omnigent.session_import.models import SessionImportNotFoundError


def _write_pi_session(root: Path, entries: list[dict[str, object]]) -> Path:
    path = root / "sessions" / "repo" / "pi-session.jsonl"
    path.parent.mkdir(parents=True)
    records = [{"type": "session", "version": 3, "id": "pi-session"}, *entries]
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    return path


def test_pi_import_rejects_empty_active_branch(tmp_path: Path) -> None:
    _write_pi_session(tmp_path, [])

    with pytest.raises(SessionImportNotFoundError, match="has no importable history"):
        local_import.load_pi_session("pi-session", pi_home=tmp_path)


@pytest.mark.parametrize("summary", ["", " \n\t"])
def test_pi_import_ignores_empty_compaction_summary(tmp_path: Path, summary: str) -> None:
    _write_pi_session(
        tmp_path,
        [
            {"type": "message", "id": "first", "message": {"role": "user", "content": "Kept"}},
            {
                "type": "compaction",
                "id": "checkpoint",
                "firstKeptEntryId": "first",
                "summary": summary,
            },
        ],
    )

    imported = local_import.load_pi_session("pi-session", pi_home=tmp_path)

    assert [item.type for item in imported.items] == ["message"]


@pytest.mark.parametrize("compacted", [False, True])
def test_pi_compaction_lookup_does_not_rescan_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compacted: bool
) -> None:
    entries: list[dict[str, object]] = []
    for checkpoint in range(64):
        for _ in range(16):
            entries.append(
                {
                    "type": "message",
                    "id": f"entry-{len(entries)}",
                    "parentId": entries[-1]["id"] if entries else None,
                    "message": {"role": "user", "content": "A recorded turn"},
                }
            )
        if compacted:
            entries.append(
                {
                    "type": "compaction",
                    "id": f"compaction-{checkpoint}",
                    "parentId": entries[-1]["id"],
                    "firstKeptEntryId": entries[-2]["id"],
                    "summary": f"Summary {checkpoint}",
                }
            )
    _write_pi_session(tmp_path, entries)
    id_reads = 0
    active_branch = local_import._pi_active_branch

    class CountedRecord(dict[str, object]):
        def __getitem__(self, key: str) -> object:
            nonlocal id_reads
            if key == "id":
                id_reads += 1
            return super().__getitem__(key)

    def counted_branch(
        records: list[dict[str, object]], read: local_import.TranscriptRead, **kwargs: bool
    ) -> list[dict[str, object]]:
        return [CountedRecord(record) for record in active_branch(records, read, **kwargs)]

    # Count boundary probes after real parsing and branch selection, without timing.
    monkeypatch.setattr(local_import, "_pi_active_branch", counted_branch)
    imported = local_import.load_pi_session("pi-session", pi_home=tmp_path)

    assert len(imported.items) == len(entries)
    checkpoints = [item.data.model_dump() for item in imported.items if item.type == "compaction"]
    assert len(checkpoints) == (64 if compacted else 0)
    assert all(len(item["compacted_messages"]) == 3 for item in checkpoints)
    if compacted:
        assert id_reads <= 3 * len(entries)
    else:
        assert id_reads == 0


@pytest.mark.parametrize(
    ("first_kept", "second_id", "kept_count"),
    [
        pytest.param("first", "second", 2, id="earlier"),
        pytest.param("checkpoint", "second", 0, id="checkpoint-itself"),
        pytest.param("future", "second", None, id="future"),
        pytest.param("missing", "second", None, id="missing"),
        pytest.param(None, "second", None, id="null"),
        pytest.param(["first"], "second", None, id="list"),
        pytest.param({"id": "first"}, "second", None, id="object"),
        pytest.param(1, "second", None, id="number"),
        pytest.param("first", "first", 2, id="unlinked-duplicate-uses-first"),
        pytest.param("", "", 1, id="empty-entry-id"),
    ],
)
def test_pi_compaction_boundary_semantics(
    tmp_path: Path, first_kept: object, second_id: str, kept_count: int | None
) -> None:
    text = "A line\nwith \u2028 and \u00e9"
    entries: list[dict[str, object]] = [
        {"type": "message", "id": "first", "message": {"role": "user", "content": text}},
        {"type": "message", "id": second_id, "message": {"role": "user", "content": "Second"}},
        {
            "type": "compaction",
            "id": "checkpoint",
            "firstKeptEntryId": first_kept,
            "summary": "Summary\n\u00e9",
        },
        {"type": "message", "id": "future", "message": {"role": "user", "content": "After"}},
    ]
    path = _write_pi_session(tmp_path, entries)
    original = path.read_bytes()

    imported = local_import.load_pi_session("pi-session", pi_home=tmp_path)

    assert path.read_bytes() == original
    messages = [item.data.model_dump() for item in imported.items if item.type == "message"]
    assert [message["content"][0]["text"] for message in messages] == [text, "Second", "After"]
    checkpoints = [item.data.model_dump() for item in imported.items if item.type == "compaction"]
    if kept_count is None:
        assert checkpoints == []
    else:
        assert len(checkpoints) == 1
        assert checkpoints[0]["summary"] == "Summary\n\u00e9"
        snapshot = checkpoints[0]["compacted_messages"]
        assert len(snapshot) == 1 + kept_count
        assert [item["content"][0]["text"] for item in snapshot[1:]] == [
            text,
            "Second",
        ][2 - kept_count :]
