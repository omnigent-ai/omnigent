"""Codex imports read the thread the Codex UI shows: rollouts, history_base lineage and
the thread store.

A revert or fork names its new rollout and points at the base rollout it inherits
from, and the thread row picks which rollout is current.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import CompactionData, MessageData, NewConversationItem
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.harnesses.codex_native.main import _codex_rollout_records_from_session_items
from omnigent.session_import import local as local_module
from omnigent.session_import.local import load_codex_session
from omnigent.session_import.models import SessionImportEmptyError, SessionImportNotFoundError

THREAD = "019f0001-0000-7000-8000-000000000001"


REVERT_ROLLOUT = "019f0001-0000-7000-8000-0000000000aa"


FORK = "019f0001-0000-7000-8000-000000000002"


def _record(kind: str, payload: dict[str, Any], ordinal: int) -> str:
    return json.dumps(
        {"timestamp": "2026-10-21T00:00:00Z", "type": kind, "payload": payload, "ordinal": ordinal}
    )


def _meta(thread_id: str, ordinal: int = 0, history_base: dict[str, Any] | None = None) -> str:
    payload: dict[str, Any] = {"id": thread_id, "cwd": "/repo", "source": "cli"}
    if history_base is not None:
        payload["history_base"] = history_base
    return _record("session_meta", payload, ordinal)


def _message(role: str, text: str, ordinal: int) -> str:
    part = "input_text" if role == "user" else "output_text"
    return _record(
        "response_item",
        {"type": "message", "role": role, "content": [{"type": part, "text": text}]},
        ordinal,
    )


def _compacted(ordinal: int, *history: dict[str, Any]) -> str:
    return _record(
        "compacted", {"message": "summary", "replacement_history": list(history)}, ordinal
    )


def _user_entry(text: str, **extra: Any) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "user",
        "content": [{"type": "input_text", "text": text}],
        **extra,
    }


def _texts(items: tuple[NewConversationItem, ...]) -> list[str]:
    out: list[str] = []
    for item in items:
        if isinstance(item.data, CompactionData):
            out.append("<compaction>")
        elif isinstance(item.data, MessageData) and not item.data.is_meta:
            parts = [
                c.get("text") if isinstance(c, dict) else getattr(c, "text", None)
                for c in item.data.content
            ]
            out.append(f"{item.data.role}:{''.join(p for p in parts if isinstance(p, str))}")
    return out


class CodexHistoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)

    def _rollout(
        self,
        name_ids: str,
        lines: list[str],
        *,
        mtime: float | None = None,
        archived: bool = False,
    ) -> Path:
        folder = self.home / ("archived_sessions" if archived else "sessions/2026/10/21")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2026-10-21T00-00-00-{name_ids}.jsonl"
        path.write_text("\n".join(lines) + "\n")
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def _thread_row(
        self, thread_id: str, rollout: Path, *, archived: int = 0, title: str = ""
    ) -> None:
        con = sqlite3.connect(self.home / "state_5.sqlite")
        con.execute(
            "CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, "
            "rollout_path TEXT, archived INTEGER,"
            " title TEXT, first_user_message TEXT)"
        )
        con.execute(
            "INSERT OR REPLACE INTO threads VALUES (?, ?, ?, ?, ?)",
            (thread_id, str(rollout), archived, title, title),
        )
        con.commit()
        con.close()

    def _reverted_thread(self) -> None:
        # Four records, then a revert to ordinal 3: Codex starts a new rollout
        # that inherits the first three and leaves the old file behind.
        self._rollout(
            THREAD,
            [
                _meta(THREAD),
                _message("user", "one", 1),
                _message("assistant", "1", 2),
                _message("user", "two", 3),
            ],
            mtime=2_000,
        )
        current = self._rollout(
            f"{THREAD}_{REVERT_ROLLOUT}",
            [
                _meta(THREAD, 3, {"thread_id": THREAD, "end_ordinal_exclusive": 3}),
                _message("user", "again", 4),
            ],
            mtime=1_000,
        )
        self._thread_row(THREAD, current)

    def test_thread_store_rollout_wins_and_inherits_pre_revert_history(self) -> None:
        self._reverted_thread()
        session = load_codex_session(THREAD, codex_home=self.home)
        self.assertEqual(_texts(session.items), ["user:one", "assistant:1", "user:again"])
        self.assertEqual(session.external_session_id, THREAD)

    def test_a_reverted_thread_is_listed_once_by_its_thread_id(self) -> None:
        self._reverted_thread()
        with mock.patch.object(local_module, "_codex_storage_homes", return_value=(self.home,)):
            listed = [
                sid
                for sid, _ in local_module._recent_local_sessions_with_recency("codex", limit=10)
            ]
        self.assertEqual(listed, [THREAD])

    def test_without_sqlite_the_newest_filename_match_is_read(self) -> None:
        self._reverted_thread()
        with mock.patch.object(local_module, "_codex_thread_row", return_value=None):
            session = load_codex_session(THREAD, codex_home=self.home)
        self.assertEqual(_texts(session.items), ["user:one", "assistant:1", "user:two"])

    def test_fork_inherits_its_base_up_to_the_cutoff(self) -> None:
        base = self._rollout(
            THREAD, [_meta(THREAD), _message("user", "q", 1), _message("assistant", "a", 2)]
        )
        self._thread_row(THREAD, base)
        # Blank and corrupt leading lines must not hide the base the fork names.
        fork = self._rollout(
            FORK,
            [
                "",
                "{not json",
                _meta(FORK, 2, {"thread_id": THREAD, "end_ordinal_exclusive": 2}),
                _message("user", "forked", 3),
            ],
        )
        self._thread_row(FORK, fork)
        self.assertEqual(
            _texts(load_codex_session(FORK, codex_home=self.home).items),
            ["user:q", "user:forked"],
        )

    def _inherited_base(self) -> None:
        """A base thread of two turns, all of which a fork inherits."""
        base = self._rollout(
            THREAD,
            [
                _meta(THREAD),
                _message("user", "q1", 1),
                _message("assistant", "a1", 2),
                _message("user", "q2", 3),
                _message("assistant", "a2", 4),
            ],
        )
        self._thread_row(THREAD, base)

    def test_fork_over_the_read_budget_keeps_its_inherited_history(self) -> None:
        self._inherited_base()
        fork = self._rollout(
            FORK,
            [
                _meta(FORK, 5, {"thread_id": THREAD, "end_ordinal_exclusive": 5}),
                _message("user", "forked q", 6),
                _message("assistant", "forked a", 7),
            ],
        )
        self._thread_row(FORK, fork)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", fork.stat().st_size // 2):
            session = load_codex_session(FORK, codex_home=self.home)
        self.assertEqual(
            _texts(session.items),
            [
                "user:q1",
                "assistant:a1",
                "user:q2",
                "assistant:a2",
                "user:forked q",
                "assistant:forked a",
            ],
        )

    def test_metadata_only_fork_over_the_read_budget_is_not_empty(self) -> None:
        self._inherited_base()
        fork = self._rollout(
            FORK,
            ["", "{not json", _meta(FORK, 5, {"thread_id": THREAD, "end_ordinal_exclusive": 5})],
        )
        self._thread_row(FORK, fork)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", fork.stat().st_size // 2):
            session = load_codex_session(FORK, codex_home=self.home)
        self.assertEqual(
            _texts(session.items), ["user:q1", "assistant:a1", "user:q2", "assistant:a2"]
        )

    def test_metadata_only_fork_after_blank_and_corrupt_lines_is_not_empty(self) -> None:
        self._inherited_base()
        fork = self._rollout(
            FORK,
            ["", "{not json", _meta(FORK, 5, {"thread_id": THREAD, "end_ordinal_exclusive": 5})],
        )
        self._thread_row(FORK, fork)
        session = load_codex_session(FORK, codex_home=self.home)
        self.assertEqual(
            _texts(session.items), ["user:q1", "assistant:a1", "user:q2", "assistant:a2"]
        )

    def test_fork_with_its_own_compaction_baseline_reads_from_it_under_the_budget(self) -> None:
        # The baseline replaces the inherited history, so the budgeted read skips the base.
        self._inherited_base()
        fork = self._rollout(
            FORK,
            [
                _meta(FORK, 5, {"thread_id": THREAD, "end_ordinal_exclusive": 5}),
                _compacted(6, _user_entry("summary")),
                _message("user", "after", 7),
            ],
        )
        self._thread_row(FORK, fork)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", fork.stat().st_size - 1):
            session = load_codex_session(FORK, codex_home=self.home)
        self.assertEqual(_texts(session.items), ["<compaction>", "user:after"])

    def test_nested_cutoff_is_capped_by_the_outer_one_and_cycles_stop(self) -> None:
        self._reverted_thread()
        fork = self._rollout(
            FORK,
            [
                _meta(FORK, 2, {"thread_id": REVERT_ROLLOUT, "end_ordinal_exclusive": 2}),
                _message("user", "f", 3),
            ],
        )
        self._thread_row(FORK, fork)
        # The base inherits ordinals < 3 from THREAD; the fork's cutoff of 2 caps that.
        self.assertEqual(
            _texts(load_codex_session(FORK, codex_home=self.home).items), ["user:one", "user:f"]
        )
        cyclic = self._rollout(
            "019f0001-0000-7000-8000-000000000003",
            [
                _meta(
                    "019f0001-0000-7000-8000-000000000003",
                    0,
                    {
                        "thread_id": "019f0001-0000-7000-8000-000000000003",
                        "end_ordinal_exclusive": 5,
                    },
                ),
                _message("user", "self", 1),
            ],
        )
        self._thread_row("019f0001-0000-7000-8000-000000000003", cyclic)
        self.assertEqual(
            _texts(
                load_codex_session(
                    "019f0001-0000-7000-8000-000000000003", codex_home=self.home
                ).items
            ),
            ["user:self"],
        )

    def test_under_two_mib_every_turn_and_compaction_imports(self) -> None:
        rollout = self._rollout(
            THREAD,
            [
                _meta(THREAD),
                _message("user", "before", 1),
                _compacted(2, _user_entry("before")),
                _message("user", "after", 3),
            ],
        )
        self._thread_row(THREAD, rollout)
        session = load_codex_session(THREAD, codex_home=self.home)
        self.assertEqual(_texts(session.items), ["user:before", "<compaction>", "user:after"])

    def _long_thread(self, **thread_row: Any) -> None:
        padding = [_message("assistant", "x" * 1024, 10 + i) for i in range(2100)]
        rollout = self._rollout(
            THREAD,
            [
                _meta(THREAD),
                _message("user", "old", 1),
                _compacted(2, _user_entry("old")),
                *padding,
                _compacted(5000, _user_entry("recent")),
                _message("user", "after", 5001),
            ],
        )
        self._thread_row(THREAD, rollout, **thread_row)

    def test_over_two_mib_imports_every_turn(self) -> None:
        self._long_thread()
        texts = _texts(load_codex_session(THREAD, codex_home=self.home).items)
        self.assertEqual(texts[:2], ["user:old", "<compaction>"])
        self.assertEqual(texts[-2:], ["<compaction>", "user:after"])
        self.assertEqual(len(texts), 2104)

    def test_past_the_item_cap_starts_at_the_last_compaction(self) -> None:
        self._long_thread()
        with mock.patch.object(local_module, "MAX_IMPORT_ITEMS", 100):
            items = load_codex_session(THREAD, codex_home=self.home).items
        self.assertEqual(_texts(items), ["<compaction>", "user:after"])

    def test_a_thread_trimmed_to_its_compaction_keeps_its_thread_title(self) -> None:
        padding = [_message("assistant", "x" * 1024, 10 + i) for i in range(2100)]
        rollout = self._rollout(
            THREAD,
            [
                _meta(THREAD),
                _message("user", "old", 1),
                *padding,
                _compacted(5000, _user_entry("s")),
            ],
        )
        self._thread_row(THREAD, rollout, title="A long thread")
        with mock.patch.object(local_module, "MAX_IMPORT_ITEMS", 100):
            session = load_codex_session(THREAD, codex_home=self.home)
        self.assertEqual(_texts(session.items), ["<compaction>"])
        self.assertEqual(session.native_title, "A long thread")

    def test_compacted_messages_keep_every_replacement_entry_for_cold_resume(self) -> None:
        # Opaque entries (reasoning, encrypted compaction) and the ids Codex wrote stay as
        # they were: the cold resume writes this list back as the replacement history.
        entries = [
            _user_entry("kept", id="codex-1", internal_chat_message_metadata_passthrough={"x": 1}),
            {"type": "reasoning", "summary": [], "encrypted_content": "opaque"},
            {
                "type": "function_call",
                "name": "shell",
                "arguments": "{}",
                "call_id": "c1",
                "id": "fc-1",
            },
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            {"type": "compaction", "encrypted_content": "opaque-compaction"},
        ]
        rollout = self._rollout(THREAD, [_meta(THREAD), _compacted(1, *entries)])
        self._thread_row(THREAD, rollout)
        (compaction,) = load_codex_session(THREAD, codex_home=self.home).items
        assert isinstance(compaction.data, CompactionData)
        self.assertEqual(compaction.data.compacted_messages, entries)

        records = _codex_rollout_records_from_session_items(
            [
                {
                    "type": "compaction",
                    "message": "summary",
                    "compacted_messages": compaction.data.compacted_messages,
                }
            ],
            session_id="resumed",
            external_session_id=THREAD,
            cwd=self.home,
            model_provider="openai",
            cli_version="0.136.0",
        )
        (compacted,) = [record for record in records if record.get("type") == "compacted"]
        replayed = compacted["payload"]["replacement_history"]
        self.assertIn(entries[0], replayed)
        self.assertIn(entries[1], replayed)
        self.assertIn(entries[4], replayed)

    def test_archived_from_the_thread_store_or_archived_sessions(self) -> None:
        stored = self._rollout(THREAD, [_meta(THREAD), _message("user", "hi", 1)])
        self._thread_row(THREAD, stored, archived=1)
        self.assertTrue(load_codex_session(THREAD, codex_home=self.home).archived)
        moved = self._rollout(FORK, [_meta(FORK), _message("user", "hi", 1)], archived=True)
        self._thread_row(FORK, moved)
        self.assertTrue(load_codex_session(FORK, codex_home=self.home).archived)

    def test_omnigent_session_id_resolves_through_the_native_bridge(self) -> None:
        rollout = self._rollout(THREAD, [_meta(THREAD), _message("user", "native", 1)])
        self._thread_row(THREAD, rollout)
        bridges = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, bridges, True)
        (bridges / "b1").mkdir()
        codex_bridge.write_bridge_state(
            bridges / "b1",
            codex_bridge.CodexNativeBridgeState(
                session_id="161537340970",
                socket_path="/tmp/x.sock",
                thread_id=THREAD,
                codex_home=str(self.home),
            ),
        )
        with (
            mock.patch.object(codex_bridge, "_BRIDGE_ROOT", bridges),
            mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)}),
        ):
            session = load_codex_session("161537340970")
            with self.assertRaises(SessionImportNotFoundError):
                load_codex_session("161537340971")
        self.assertEqual(session.external_session_id, THREAD)
        self.assertEqual(_texts(session.items), ["user:native"])

    def test_only_hidden_context_is_empty(self) -> None:
        self._rollout(THREAD, [_meta(THREAD)])
        with self.assertRaises(SessionImportEmptyError):
            load_codex_session(THREAD, codex_home=self.home)
