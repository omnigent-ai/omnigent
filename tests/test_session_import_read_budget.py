"""A local transcript over the read budget is read only that far, with a notice.

Invalid UTF-8 inside a budgeted read costs at most its own record.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import ErrorData, MessageData
from omnigent.session_import import local as local_module
from omnigent.session_import.local import load_local_session

_CODEX_IDS = [f"0199a5c0-0000-7abc-8def-00000000000{n}" for n in range(1, 7)]


_LATIN1_LINE = (
    b'{"type":"response_item","payload":{"type":"message","role":"user",'
    b'"content":[{"type":"input_text","text":"caf\xe9"}]}}'
)


def _rec(kind: str, payload: dict[str, Any]) -> bytes:
    return json.dumps(
        {"timestamp": "2026-10-03T00:00:00.000Z", "type": kind, "payload": payload}
    ).encode()


def _codex_lines(session_id: str, prompts: int = 1) -> list[bytes]:
    lines = [_rec("session_meta", {"id": session_id, "cwd": "/repo", "source": "cli"})]
    for n in range(prompts):
        lines.append(
            _rec(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"p{n}"}],
                },
            )
        )
        lines.append(
            _rec(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"a{n}"}],
                },
            )
        )
    return lines


def _texts(session: Any) -> list[str]:
    return [
        block["text"]
        for item in session.items
        if isinstance(item.data, MessageData)
        for block in item.data.content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]


class HomeTestCase(unittest.TestCase):
    """A throwaway HOME for every harness's transcripts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "CODEX_HOME": str(self.home / ".codex"),
            "QWEN_HOME": str(self.home / ".qwen"),
            "PI_CODING_AGENT_DIR": str(self.home / ".pi" / "agent"),
            "KIMI_CODE_HOME": str(self.home / ".kimi-code"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))
        os.environ.pop("CLAUDE_CONFIG_DIR")
        self.enterContext(mock.patch.object(Path, "home", classmethod(lambda _cls: self.home)))
        self.enterContext(
            mock.patch.object(local_module, "bridge_root", return_value=self.home / "codex-native")
        )

    def codex(self, session_id: str, lines: list[bytes], *, mtime: float = 1_000) -> Path:
        path = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "10"
            / "03"
            / f"rollout-2026-10-03T00-00-00-{session_id}.jsonl"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\n".join(lines) + b"\n")
        os.utime(path, (mtime, mtime))
        return path

    def jsonl(
        self, path: Path, records: list[dict[str, Any]], *, raw: Sequence[bytes] = ()
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = b"".join(json.dumps(r).encode() + b"\n" for r in records)
        path.write_bytes(body + b"".join(line + b"\n" for line in raw))
        return path

    def qwen(self, session_id: str, turns: int, *, raw: Sequence[bytes] = ()) -> Path:
        records: list[dict[str, Any]] = []
        parent = None
        for n in range(turns):
            for role, kind in (("user", "user"), ("model", "assistant")):
                uid = f"{kind}-{n}"
                records.append(
                    {
                        "type": kind,
                        "uuid": uid,
                        "parentUuid": parent,
                        "cwd": "/w",
                        "message": {"role": role, "parts": [{"text": f"{kind} {n}"}]},
                    }
                )
                parent = uid
        return self.jsonl(
            self.home / ".qwen" / "projects" / "p" / "chats" / f"{session_id}.jsonl",
            records,
            raw=raw,
        )

    def pi(self, session_id: str, turns: int, *, extra: Sequence[dict[str, Any]] = ()) -> Path:
        records: list[dict[str, Any]] = [
            {"type": "session", "version": 3, "id": session_id, "cwd": "/w"}
        ]
        parent = None
        for n in range(turns):
            eid = f"e{n}"
            records.append(
                {
                    "type": "message",
                    "id": eid,
                    "parentId": parent,
                    "message": {"role": "user", "content": [{"type": "text", "text": f"pi {n}"}]},
                }
            )
            parent = eid
        for record in extra:
            records.append({**record, "parentId": parent})
            parent = record["id"]
        return self.jsonl(
            self.home / ".pi" / "agent" / "sessions" / "p" / f"{session_id}.jsonl", records
        )

    def kiro(self, session_id: str, turns: int) -> Path:
        root = self.home / ".kiro" / "sessions" / "cli"
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{session_id}.json").write_text(json.dumps({"cwd": "/w"}))
        records = [
            {
                "kind": "Prompt",
                "data": {
                    "message_id": f"m{n}",
                    "content": [{"kind": "text", "data": f"kiro {n}"}],
                },
            }
            for n in range(turns)
        ]
        return self.jsonl(root / f"{session_id}.jsonl", records)

    def kimi(self, session_id: str, turns: int) -> Path:
        path = (
            self.home
            / ".kimi-code"
            / "sessions"
            / "ws"
            / session_id
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        records = [
            {"type": "turn.prompt", "input": [{"type": "text", "text": f"kimi {n}"}]}
            for n in range(turns)
        ]
        return self.jsonl(path, records)


class TolerantDecodingTest(HomeTestCase):
    """A3: invalid UTF-8 mid-file costs at most that record, not the session."""

    def test_codex_bad_byte_in_a_budgeted_read(self) -> None:
        sid = _CODEX_IDS[0]
        lines = _codex_lines(sid, prompts=2)
        path = self.codex(sid, [*lines[:3], _LATIN1_LINE, *lines[3:]])
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", path.stat().st_size - 1):
            session = load_local_session("codex", sid)
        assert _texts(session)[:3] == ["p0", "a0", "caf�"]


class ReadBudgetTest(HomeTestCase):
    """A6: Qwen, Pi, Kiro and Kimi stop at the read budget with the notice."""

    def _assert_budgeted(self, source: str, session_id: str, path: Path, prefix: str) -> None:
        budget = path.stat().st_size // 4
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            session = load_local_session(source, session_id)  # type: ignore[arg-type]
        assert session.later_history_omitted is True
        notice = session.items[-1].data
        assert isinstance(notice, ErrorData)
        assert notice.message.endswith("later history was left out.")
        texts = _texts(session)
        assert texts[0] == f"{prefix} 0"
        # Roughly a quarter of the file, never all of it.
        assert 0 < len(texts) < 100
        # Unbounded read of the same file for comparison.
        assert len(_texts(load_local_session(source, session_id))) >= 100  # type: ignore[arg-type]

    def test_qwen(self) -> None:
        self._assert_budgeted("qwen", "q1", self.qwen("q1", 100), "user")

    def test_pi(self) -> None:
        self._assert_budgeted("pi", "pi-1", self.pi("pi-1", 200), "pi")

    def test_pi_header_does_not_use_up_the_budget(self) -> None:
        path = self.pi("pi-header", 1)
        header_length = len(path.read_bytes().split(b"\n", 1)[0])
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", header_length):
            session = load_local_session("pi", "pi-header")
        assert _texts(session) == ["pi 0"]
        assert session.later_history_omitted is False

    def test_pi_budget_keeps_the_active_branch_not_the_prefix_leaf(self) -> None:
        # The active leaf is the transcript's last entry, which the budget does not reach.
        # The prefix's last entry sits on an abandoned branch, and the import must not follow it.
        header = {"type": "session", "version": 3, "id": "pi-fork", "cwd": "/w"}
        root = {
            "type": "message",
            "id": "root",
            "parentId": None,
            "message": {"role": "user", "content": [{"type": "text", "text": "root"}]},
        }
        abandoned = [
            {
                "type": "message",
                "id": f"x{n}",
                "parentId": "root" if n == 1 else f"x{n - 1}",
                "message": {"role": "assistant", "content": [{"type": "text", "text": f"x{n}"}]},
            }
            for n in range(1, 30)
        ]
        active = [
            {
                "type": "message",
                "id": "kept-1",
                "parentId": "root",
                "message": {"role": "user", "content": [{"type": "text", "text": "kept-1"}]},
            },
        ]
        records: list[dict[str, Any]] = [header, root, *abandoned, *active]
        path = self.jsonl(
            self.home / ".pi" / "agent" / "sessions" / "p" / "pi-fork.jsonl", records
        )
        budget = sum(len(json.dumps(r).encode()) + 1 for r in (header, root, abandoned[0]))
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            session = load_local_session("pi", "pi-fork")
        assert _texts(session)[0] == "root"
        assert not [text for text in _texts(session) if text.startswith("x")]
        assert path.exists()

    def test_qwen_budget_keeps_the_active_branch_not_the_prefix_leaf(self) -> None:
        # The transcript's last record is the active leaf and lies past the budget. The
        # prefix's last record is a stale sibling, which the import must not follow.
        records: list[dict[str, Any]] = [
            {
                "uuid": "root-user",
                "parentUuid": None,
                "type": "user",
                "cwd": "/w",
                "message": {"parts": [{"text": "start"}]},
            },
            {
                "uuid": "stale-assistant",
                "parentUuid": "root-user",
                "type": "assistant",
                "message": {"parts": [{"text": "stale answer"}]},
            },
            {
                "uuid": "active-user",
                "parentUuid": "root-user",
                "type": "user",
                "message": {"parts": [{"text": "try again"}]},
            },
        ]
        self.jsonl(self.home / ".qwen" / "projects" / "p" / "chats" / "q-fork.jsonl", records)
        assert _texts(load_local_session("qwen", "q-fork")) == ["start", "try again"]
        budget = sum(len(json.dumps(r).encode()) + 1 for r in records[:2])
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            session = load_local_session("qwen", "q-fork")
        assert _texts(session) == ["start"]
        assert session.later_history_omitted is True

    def test_qwen_budget_ended_before_the_first_history_record_keeps_that_record(self) -> None:
        # The budget ends on a record with no history, so the branch's first history record
        # lies past it. That is a long session, not an empty one, so that record is kept.
        records: list[dict[str, Any]] = [
            {"uuid": "root", "parentUuid": None, "type": "system", "cwd": "/w"},
            {
                "uuid": "first",
                "parentUuid": "root",
                "type": "user",
                "message": {"parts": [{"text": "first"}]},
            },
            {
                "uuid": "second",
                "parentUuid": "first",
                "type": "assistant",
                "message": {"parts": [{"text": "second"}]},
            },
        ]
        self.jsonl(self.home / ".qwen" / "projects" / "p" / "chats" / "q-quiet.jsonl", records)
        budget = len(json.dumps(records[0]).encode()) + 1
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            session = load_local_session("qwen", "q-quiet")
        assert _texts(session) == ["first"]
        assert session.later_history_omitted is True

    def test_pi_record_with_an_unhashable_type_is_skipped_under_the_budget(self) -> None:
        # A record whose "type" is a list is malformed: the budgeted read must skip it,
        # not raise, and the messages around it still import.
        records: list[dict[str, Any]] = [
            {"type": "session", "version": 3, "id": "pi-odd", "cwd": "/w"},
            {"type": ["message"], "id": "e-odd", "parentId": None},
            {
                "type": "message",
                "id": "e0",
                "parentId": None,
                "message": {"role": "user", "content": [{"type": "text", "text": "pi 0"}]},
            },
        ]
        path = self.jsonl(self.home / ".pi" / "agent" / "sessions" / "p" / "pi-odd.jsonl", records)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", path.stat().st_size - 1):
            session = load_local_session("pi", "pi-odd")
        assert _texts(session) == ["pi 0"]

    def test_pi_budget_ended_by_a_first_record_with_no_items_is_not_empty(self) -> None:
        # The first importable record yields no item, so the budget can end the read
        # before any message; that is a long session, not an empty one.
        records: list[dict[str, Any]] = [
            {"type": "session", "version": 3, "id": "pi-quiet", "cwd": "/w"},
            {
                "type": "message",
                "id": "e-quiet",
                "parentId": None,
                "message": {"role": "assistant", "content": []},
            },
        ]
        parent = "e-quiet"
        for n in range(200):
            records.append(
                {
                    "type": "message",
                    "id": f"e{n}",
                    "parentId": parent,
                    "message": {"role": "user", "content": [{"type": "text", "text": f"pi {n}"}]},
                }
            )
            parent = f"e{n}"
        self.jsonl(self.home / ".pi" / "agent" / "sessions" / "p" / "pi-quiet.jsonl", records)
        # Room for the header and the quiet record, not for the first message after them.
        header, quiet = (json.dumps(record).encode() for record in records[:2])
        with mock.patch.object(
            local_module, "IMPORT_READ_BUDGET_BYTES", len(header) + len(quiet) + 2
        ):
            session = load_local_session("pi", "pi-quiet")
        # The budget covers the header and the quiet record, so only the first message is kept.
        assert _texts(session) == ["pi 0"]
        assert session.later_history_omitted is True

    def test_kiro(self) -> None:
        self._assert_budgeted("kiro", "k1", self.kiro("k1", 200), "kiro")

    def test_kimi(self) -> None:
        self._assert_budgeted("kimi", "session_1", self.kimi("session_1", 200), "kimi")

    def test_an_all_corrupt_budgeted_transcript_is_unreadable_not_empty(self) -> None:
        # A transcript over the budget whose lines all fail to decode is unreadable: the
        # budgeted readers must raise the decode error, not an empty-session skip.
        claude = self.home / ".claude" / "projects" / "-w" / "c-bad.jsonl"
        claude.parent.mkdir(parents=True)
        claude.write_bytes(b"not-json\n" * 200)
        self.codex(_CODEX_IDS[2], [b"not-json"] * 200)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", 100):
            with self.assertRaises(json.JSONDecodeError):
                load_local_session("claude", "c-bad")
            with self.assertRaises(json.JSONDecodeError):
                load_local_session("codex", _CODEX_IDS[2])

    def test_a_malformed_first_line_does_not_make_a_budgeted_session_empty(self) -> None:
        # A junk first line must not start the budget, or the first importable record past
        # it reads as an empty session. Each loader reads on from the junk to its first item.
        cases = [
            ("qwen", "q-junk", self.qwen("q-junk", 40), "user 0"),
            ("kiro", "k-junk", self.kiro("k-junk", 200), "kiro 0"),
            ("kimi", "session_junk", self.kimi("session_junk", 200), "kimi 0"),
            ("pi", "pi-junk", self.pi("pi-junk", 200), "pi 0"),
        ]
        for source, session_id, path, first in cases:
            with self.subTest(source=source):
                body = path.read_bytes()
                if source == "pi":
                    # Pi finds a session by its header, which must stay the first line.
                    header, _, rest = body.partition(b"\n")
                    body = header + b"\nnot json\n" + rest
                else:
                    body = b"not json\n" + body
                path.write_bytes(body)
                # Smaller than any record, so only the first importable record can carry it.
                with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", 50):
                    session = load_local_session(source, session_id)  # type: ignore[arg-type]
                assert _texts(session)[0] == first
                assert session.later_history_omitted is True
        with self.subTest(source="codex"):
            sid = _CODEX_IDS[1]
            self.codex(sid, [b"not json", *_codex_lines(sid, prompts=3)])
            with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", 50):
                session = load_local_session("codex", sid)
            assert _texts(session)[0] == "p0"

    def test_within_budget_reads_unchanged(self) -> None:
        self.kimi("session_1", 3)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", 1 << 20):
            session = load_local_session("kimi", "session_1")
        assert session.later_history_omitted is False
        assert _texts(session) == ["kimi 0", "kimi 1", "kimi 2"]

    def test_budget_stop_keeps_room_for_the_notice_under_the_item_cap(self) -> None:
        path = self.kiro("k1", 50)
        with (
            mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", path.stat().st_size // 2),
            mock.patch.object(local_module, "IMPORT_MAX_ITEMS", 5),
        ):
            session = load_local_session("kiro", "k1")
        assert len(session.items) == 5
        notice = session.items[-1].data
        assert isinstance(notice, ErrorData)
        assert notice.message.endswith("later history was left out.")
