"""OpenCode v2 database and wire fixtures.

Fixtures live in ``tests/fixtures/opencode_v2/``. They were captured from a
real ``opencode serve`` 2.0.18 and back the ``opencode-native`` unit tests.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "opencode_v2"
OPENAPI_PATH = _FIXTURES_DIR / "openapi.json"
EVENTS_PATH = _FIXTURES_DIR / "events.ndjson"
MESSAGES_PATH = _FIXTURES_DIR / "messages.json"


def write_credential_db(
    data_dir: Path, rows: list[tuple[str | None, dict[str, object], int | None, int]]
) -> Path:
    """Create an OpenCode 2.0.18 credential table in a test directory.

    Args:
        data_dir: Isolated OpenCode data directory.
        rows: Integration ID, credential value, active flag, and update time.

    Returns:
        The database path.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "opencode.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT,"
            " label TEXT NOT NULL, value TEXT NOT NULL, connector_id TEXT,"
            " method_id TEXT, active INTEGER,"
            " time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO credential VALUES (?, ?, 'x', ?, NULL, NULL, ?, 0, ?)",
            (
                (f"cred_{index}", integration_id, json.dumps(value), active, updated)
                for index, (integration_id, value, active, updated) in enumerate(rows)
            ),
        )
        conn.commit()
    return path


def load_events() -> list[dict[str, Any]]:
    """Parse ``events.ndjson`` into decoded event dicts, in capture order."""
    text = EVENTS_PATH.read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def events_of_type(type_: str) -> list[dict[str, Any]]:
    """Return every captured event whose ``type`` equals *type_*, in capture order."""
    return [event for event in load_events() if event.get("type") == type_]


def load_messages() -> dict[str, Any]:
    """Parse ``messages.json`` (a ``SessionMessagesResponse``: ``{data, cursor}``)."""
    return json.loads(MESSAGES_PATH.read_text(encoding="utf-8"))
