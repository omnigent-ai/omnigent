"""Transcript output for a Codex ``fileChange`` item.

Codex reports each change's kind and path plus one status for the whole item.
The output leads with whether the change applied, so the web UI can tell a
written file from a declined or failed patch with the same paths.
"""

from __future__ import annotations

from collections.abc import Mapping

FILE_CHANGE_APPLIED = "File change applied."
_FAILED_STATUSES = frozenset({"failed", "declined"})


def file_change_failed(item: Mapping[str, object]) -> bool:
    """Whether a Codex ``fileChange`` item ended without applying."""
    return item.get("status") in _FAILED_STATUSES


def file_change_output(item: Mapping[str, object]) -> str:
    """
    Summarize a Codex ``fileChange`` item as transcript output.

    :param item: Codex ``fileChange`` item, e.g.
        ``{"changes": [{"path": "/repo/x.py", "kind": {"type": "add"}}],
        "status": "completed"}``.
    :returns: One ``"<kind> <path>"`` line per change, after
        ``"File change applied."`` for a completed item or
        ``"Error: File change ended with status <status>."`` for a failed or
        declined one, e.g. ``"File change applied.\\nadd /repo/x.py"``.
    """
    lines: list[str] = []
    status = item.get("status")
    if status == "completed":
        lines.append(FILE_CHANGE_APPLIED)
    elif file_change_failed(item):
        lines.append(f"Error: File change ended with status {status}.")
    changes = item.get("changes")
    for change in changes if isinstance(changes, list) else []:
        if not isinstance(change, dict):
            continue
        path = change.get("path")
        if not isinstance(path, str):
            continue
        kind = change.get("kind")
        kind_type = kind.get("type") if isinstance(kind, dict) else None
        label = kind_type if isinstance(kind_type, str) and kind_type else "change"
        lines.append(f"{label} {path}")
    return "\n".join(lines)
