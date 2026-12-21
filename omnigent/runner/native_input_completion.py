"""Match accepted native inputs to their own real turn ends on this runner."""

from __future__ import annotations

from collections.abc import Mapping
from uuid import uuid4

from omnigent.inner.executor import NativeTurnAcceptance

NATIVE_INPUT_END = "input.native_turn_ended"
NATIVE_INPUT_CANDIDATE = "input.native_turn_candidate"


class NativeInputCompletions:
    """Forget every mapping on restart; missing evidence must retain the cap."""

    def __init__(self) -> None:
        self._codex: dict[tuple[str, str], set[str]] = {}
        self._claude_expected: set[tuple[str, str]] = set()
        self._claude_mirrors: dict[tuple[str, str], Mapping[str, object]] = {}
        self._claude_receipts: dict[tuple[str, str, int], str] = {}
        self._claude_candidates: dict[tuple[str, str, int], str] = {}

    def forget(self, session_id: str) -> None:
        self._codex = {key: value for key, value in self._codex.items() if key[0] != session_id}
        self._claude_expected = {key for key in self._claude_expected if key[0] != session_id}
        self._claude_receipts = {
            key: value for key, value in self._claude_receipts.items() if key[0] != session_id
        }
        self._claude_candidates = {
            key: value for key, value in self._claude_candidates.items() if key[0] != session_id
        }
        self._claude_mirrors = {
            key: value for key, value in self._claude_mirrors.items() if key[0] != session_id
        }

    def pending(self, session_id: str) -> bool:
        return (
            any(sid == session_id for sid, _ in self._codex)
            or any(sid == session_id for sid, _ in self._claude_expected)
            or any(sid == session_id for sid, _, _ in self._claude_candidates)
        )

    def mirror_claude(self, session_id: str, metadata: Mapping[str, object]) -> None:
        source_id = metadata.get("source_id")
        if isinstance(source_id, str) and self.pending(session_id):
            # Only exact server reconciliation can consume these local positions.
            self._claude_mirrors[(session_id, source_id)] = metadata
            if len(self._claude_mirrors) > 256:
                self._claude_mirrors.pop(next(iter(self._claude_mirrors)))

    def match_claude(
        self, session_id: str, input_id: str, source_id: str
    ) -> list[dict[str, object]]:
        metadata = self._claude_mirrors.pop((session_id, source_id), None)
        return [] if metadata is None else self.claude_receipt(session_id, input_id, metadata)

    def expect_claude(self, session_id: str, input_id: str) -> None:
        self._claude_expected.add((session_id, input_id))

    def claude_receipt(
        self, session_id: str, input_id: str, metadata: Mapping[str, object]
    ) -> list[dict[str, object]]:
        path, offset = metadata.get("path"), metadata.get("offset")
        if not isinstance(path, str) or type(offset) is not int or offset < 0:
            return []
        if not any(sid == session_id for sid, _ in self._claude_expected) and not any(
            sid == session_id for sid, _, _ in self._claude_candidates
        ):
            return []
        self._claude_receipts[(session_id, path, offset)] = input_id
        result = []
        boundaries = metadata.get("boundaries")
        if isinstance(boundaries, list):
            for boundary in boundaries:
                if isinstance(boundary, dict):
                    result.extend(self.claude_candidate(session_id, boundary, create=False))
        return result

    def claude_candidate(
        self, session_id: str, boundary: Mapping[str, object], *, create: bool = True
    ) -> list[dict[str, object]]:
        path, anchor = boundary.get("path"), boundary.get("anchor")
        if not isinstance(path, str) or type(anchor) is not int or not 0 <= anchor < 2**64:
            return []
        key = (session_id, path, anchor)
        result: list[dict[str, object]] = []
        if create and key not in self._claude_candidates:
            stopped = [
                input_id
                for (sid, receipt_path, offset), input_id in self._claude_receipts.items()
                if sid == session_id
                and receipt_path == path
                and offset < anchor
                and (sid, input_id) in self._claude_expected
            ]
            # A later Stop of a continued turn also replaces its earlier candidate.
            continued = boundary.get("continued_anchors")
            if isinstance(continued, list):
                stopped.extend(
                    marker
                    for (sid, candidate_path, previous), marker in self._claude_candidates.items()
                    if sid == session_id
                    and candidate_path == path
                    and previous in continued
                    and previous < anchor
                )
            if stopped:
                # A fresh id keeps a reused offset from clearing a marker left by a restart.
                marker = f"@{uuid4().hex}"
                self._claude_candidates[key] = marker
                result.append(
                    {"type": NATIVE_INPUT_CANDIDATE, "input_ids": stopped, "marker": marker}
                )
                self._claude_expected.difference_update((session_id, value) for value in stopped)
                for old_key, old_marker in list(self._claude_candidates.items()):
                    if old_marker in stopped:
                        del self._claude_candidates[old_key]
        next_offset = boundary.get("next_input_offset")
        if type(next_offset) is int and next_offset >= anchor:
            if (session_id, path, next_offset) in self._claude_receipts:
                marker = self._claude_candidates.pop(key, None)
                if marker is not None:
                    result.append({"type": NATIVE_INPUT_END, "input_stable_id": marker})
        if not any(sid == session_id for sid, _ in self._claude_expected) and not any(
            sid == session_id for sid, _, _ in self._claude_candidates
        ):
            self._claude_receipts = {
                key: value for key, value in self._claude_receipts.items() if key[0] != session_id
            }
        return result

    def accept_codex(
        self, session_id: str, acceptance: NativeTurnAcceptance, input_id: str
    ) -> None:
        if acceptance.session_id == session_id:
            self._codex.setdefault((session_id, acceptance.response_id), set()).add(input_id)

    def end_codex(self, session_id: str, data: Mapping[str, object]) -> list[dict[str, object]]:
        response_id = data.get("response_id")
        if (
            data.get("native_turn_ended") is not True
            or data.get("status") not in {"idle", "failed"}
            or not isinstance(response_id, str)
        ):
            return []
        return [
            {
                "type": NATIVE_INPUT_END,
                "input_stable_id": input_id,
                "response_id": response_id,
            }
            for input_id in self._codex.pop((session_id, response_id), ())
        ]
