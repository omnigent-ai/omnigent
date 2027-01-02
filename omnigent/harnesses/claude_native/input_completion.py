"""Compare consumed Claude inputs with candidate Stop positions."""

from __future__ import annotations

import json
from pathlib import Path

from omnigent.harnesses.claude_native.bridge import _TURN_END_SCAN_BYTES, open_transcript


def _first_main_entry(
    path: str, anchor: int, transcript_root: Path | None = None
) -> tuple[str, int] | None:
    try:
        with (
            Path(path).open("rb")
            if transcript_root is None
            else open_transcript(Path(path), transcript_root)
        ) as transcript:
            if transcript.seek(0, 2) < anchor:
                return None
            transcript.seek(anchor)
            tail = transcript.read(_TURN_END_SCAN_BYTES)
            for raw in tail.splitlines(keepends=True):
                offset = anchor
                anchor += len(raw)
                if not raw.endswith(b"\n"):
                    return None
                try:
                    entry = json.loads(raw)
                except (ValueError, UnicodeError):
                    return None
                if not isinstance(entry, dict) or entry.get("isSidechain"):
                    continue
                if entry.get("type") not in ("assistant", "user"):
                    continue
                return (
                    "input"
                    if entry.get("type") == "user" and not entry.get("isMeta")
                    else "continued",
                    offset,
                )
    except OSError:
        return None
    return None


class ClaudeInputBoundaries:
    """Keep candidates only in this forwarder's lifetime, never across restart."""

    def __init__(self) -> None:
        self._anchors: set[tuple[str, int]] = set()
        self._posted: dict[str, int] = {}

    def _describe(
        self, path: str, anchor: int, transcript_root: Path | None = None
    ) -> dict[str, object]:
        boundary: dict[str, object] = {"path": path, "anchor": anchor}
        first = _first_main_entry(path, anchor, transcript_root)
        if first is not None:
            kind, offset = first
            boundary["first_main_kind"] = kind
            if kind == "input":
                boundary["next_input_offset"] = offset
        return boundary

    def candidate(
        self, path: str, anchor: int, transcript_root: Path | None = None
    ) -> dict[str, object]:
        """Describe a Stop boundary; ``transcript_root`` confines a sandboxed read."""
        boundary = self._describe(path, anchor, transcript_root)
        continued = [
            old_anchor
            for old_path, old_anchor in self._anchors
            if old_path == path
            and old_anchor < anchor
            and self._describe(path, old_anchor, transcript_root).get("first_main_kind")
            == "continued"
        ]
        boundary["continued_anchors"] = continued
        self._anchors.difference_update((path, value) for value in continued)
        self._anchors.add((path, anchor))
        following = boundary.get("next_input_offset")
        if type(following) is int and following <= self._posted.get(path, -1):
            self._anchors.discard((path, anchor))
        return boundary

    def receipt(
        self, path: str, offset: int, transcript_root: Path | None = None
    ) -> dict[str, object]:
        """Describe the candidates for *path*; ``transcript_root`` confines each read."""
        return {
            "path": path,
            "offset": offset,
            "boundaries": [
                self._describe(old_path, anchor, transcript_root)
                for old_path, anchor in self._anchors
                if old_path == path
            ],
        }

    def acknowledge(self, path: str, offset: int, transcript_root: Path | None = None) -> None:
        """Drop candidates the posted offset consumed; ``transcript_root`` confines each read."""
        self._posted[path] = max(offset, self._posted.get(path, -1))
        for candidate_path, anchor in list(self._anchors):
            if candidate_path != path:
                continue
            following = self._describe(path, anchor, transcript_root).get("next_input_offset")
            if type(following) is int and following <= offset:
                self._anchors.discard((path, anchor))
