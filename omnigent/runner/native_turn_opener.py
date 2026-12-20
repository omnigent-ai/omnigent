"""Keep native MCP attribution beyond the executor's delivery acknowledgement."""

from __future__ import annotations

import asyncio
import copy
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from omnigent.native.input_diagnostics import input_attributes
from omnigent.runner.proxy_mcp_manager import McpTurnContext
from omnigent.runtime.pending_inputs import (
    _attachment_count,
    _collapse_whitespace,
    _content_text,
    _strip_generated_markers,
)


@dataclass
class _OpeningInput:
    content: list[dict[str, Any]]
    response_id: str
    user_authored: bool = False
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    item_id: str | None = None
    native_response_id: str | None = None
    path: str | None = None
    offset: int | None = None
    boundary: Mapping[str, object] | None = None
    ended: bool = False
    status_pending: bool = False
    # One expired wait means no receipt is coming; later calls don't wait again.
    wait_expired: bool = False

    def matches(self, content: list[dict[str, Any]]) -> bool:
        text = _content_text(content)
        attachments = _attachment_count(self.content)
        if attachments:
            text = _strip_generated_markers(text, attachments)
        expected = _collapse_whitespace(_content_text(self.content))
        return bool(expected) and expected == _collapse_whitespace(text)


class NativeTurnOpeners:
    """Use exact transcript receipts and native boundaries, never delivery completion."""

    def __init__(self) -> None:
        self._turns: dict[str, _OpeningInput] = {}
        self._submitted: dict[str, deque[_OpeningInput]] = {}

    def forget(self, session_id: str) -> None:
        current = self._turns.pop(session_id, None)
        if current is not None:
            current.ended = True
            current.ready.set()
        self._submitted.pop(session_id, None)

    def submit(
        self, session_id: str, response_id: str, body: Mapping[str, object]
    ) -> _OpeningInput | None:
        content = body.get("content")
        if not isinstance(content, list):
            return None
        submitted = _OpeningInput(
            copy.deepcopy(content),
            response_id,
            user_authored=body.get("user_authored", True) is True,
        )
        self._submitted.setdefault(session_id, deque(maxlen=16)).append(submitted)
        current = self._turns.get(session_id)
        if current is None or current.ended:
            if current is not None:
                current.ready.set()
            self._turns[session_id] = submitted
        return submitted

    def discard_submission(self, session_id: str, submitted: _OpeningInput | None) -> None:
        """Remove only the input whose delivery ended before response.created."""
        if submitted is None:
            return
        submitted.ended = True
        submitted.ready.set()
        if self._turns.get(session_id) is submitted:
            self.forget(session_id)
        elif submitted in self._submitted.get(session_id, ()):
            self._submitted[session_id].remove(submitted)

    def pane_status(
        self, session_id: str, status: str, *, same_id_resume: bool = False
    ) -> str | None:
        """Bind a pane edge to its submitted turn, independently of receipt headers."""
        current = self._turns.get(session_id)
        if same_id_resume and current is not None and current.ended:
            if status == "failed":
                self.forget(session_id)
            return None
        if status in {"running", "waiting"} and (
            current is None or (current.ended and not same_id_resume)
        ):
            self.forget(session_id)
            response_id = f"native_{uuid4().hex}"
            self.observe(
                session_id, "native_status", {"status": status, "response_id": response_id}
            )
            return response_id
        response_id = (
            current.native_response_id
            or (None if same_id_resume else f"native_{current.response_id}")
            if current is not None and current.response_id
            else None
        )
        self.observe(session_id, "native_status", {"status": status, "response_id": response_id})
        return response_id

    def owner_fallback(self, session_id: str) -> bool:
        """Keep person-started inputs on their recorded actor when proof is unavailable."""
        current = self._turns.get(session_id)
        return current is None or current.ended or not current.user_authored

    def accept(self, session_id: str, response_id: str) -> None:
        current = self._turns.get(session_id)
        if current is not None and current.native_response_id is None:
            current.native_response_id = response_id

    def _receipt_input(
        self, session_id: str, evidence: Mapping[str, object]
    ) -> _OpeningInput | None:
        current = self._turns.get(session_id)
        content = evidence.get("content")
        if current is None or not isinstance(content, list):
            return None
        candidates = [
            entry
            for entry in self._submitted.get(session_id, ())
            if entry.item_id is None and entry.matches(content)
        ]
        if len(candidates) != 1:
            return None
        matched = candidates[0]
        if matched is current:
            return current
        boundaries = evidence.get("boundaries")
        if current.boundary is not None and isinstance(boundaries, list):
            for boundary in boundaries:
                if (
                    isinstance(boundary, dict)
                    and boundary.get("anchor") == current.boundary.get("anchor")
                    and boundary.get("next_input_offset") == evidence.get("offset")
                    and evidence.get("path") == (current.path or current.boundary.get("path"))
                ):
                    return matched
        return None

    def receipt_headers(self, session_id: str, evidence: Mapping[str, object]) -> dict[str, str]:
        current = self._receipt_input(session_id, evidence)
        response_id = evidence.get("response_id")
        if (
            current is None
            or not current.user_authored
            or current.item_id is not None
            or not isinstance(response_id, str)
        ):
            return {}
        return {"X-Omnigent-Turn-Id": current.native_response_id or response_id}

    def observe(self, session_id: str, kind: str, evidence: Mapping[str, object]) -> None:
        current = self._turns.get(session_id)
        if (
            current is None
            and kind == "native_status"
            and evidence.get("status") in {"running", "waiting"}
        ):
            response_id = evidence.get("response_id")
            native_response = response_id if isinstance(response_id, str) else None
            current = self._turns[session_id] = _OpeningInput(
                [], native_response or "", native_response_id=native_response
            )
            current.ready.set()
        if current is None:
            return
        if kind == "claude_boundary":
            if (
                (current.path is None or evidence.get("path") == current.path)
                and type(anchor := evidence.get("anchor")) is int
                and (current.offset is None or anchor > current.offset)
            ):
                current.boundary = evidence
            return
        if kind == "codex_end":
            if evidence.get("response_id") == current.native_response_id:
                self.forget(session_id)
            return
        if kind == "native_status_pending":
            # The server can change its active response before the status reply arrives.
            current.status_pending = True
            current.ready.clear()
            return
        if kind == "native_status":
            current.status_pending = False
            response_id = evidence.get("response_id")
            if evidence.get("status") in {"running", "waiting"} and isinstance(response_id, str):
                if current.native_response_id not in (None, response_id):
                    current.ended = True
                    current.ready.set()
                    current = self._turns[session_id] = _OpeningInput([], response_id)
                    current.ready.set()
                current.ended = False
                current.native_response_id = current.response_id = response_id
            elif evidence.get("status") == "idle" and (
                # Claude's Stop frame can name a transcript ID rather than the pane alias.
                not str(current.native_response_id).startswith("codex_")
                or response_id in (None, current.native_response_id)
            ):
                # A blocked Stop can resume this exact response, never a later turn.
                current.ended = True
                current.ready.set()
            elif evidence.get("status") == "failed":
                self.forget(session_id)
            if current.item_id is not None:
                current.ready.set()
            return
        if kind == "native_receipt_unverified":
            if self._receipt_input(session_id, evidence) is current:
                current.ready.set()
            elif isinstance(content := evidence.get("content"), list):
                submitted = self._submitted.get(session_id, ())
                matched = [
                    entry for entry in submitted if entry is not current and entry.matches(content)
                ]
                if len(matched) == 1:
                    self._submitted[session_id].remove(matched[0])
            return
        if kind != "native_receipt":
            return
        content = evidence.get("content")
        item_id = input_attributes(evidence).get("persisted_item_id")
        response_id = evidence.get("response_id")
        if (
            not isinstance(content, list)
            or not isinstance(item_id, str)
            or not isinstance(response_id, str)
        ):
            return
        matched = self._receipt_input(session_id, evidence)
        if matched is None or matched.native_response_id not in (None, response_id):
            return
        if matched is not current:
            self.forget(session_id)
            self._turns[session_id] = current = matched
            self._submitted[session_id] = deque([matched], maxlen=16)
        if matched is not current or current.item_id is not None:
            return
        current.item_id = item_id
        current.response_id = current.native_response_id or response_id
        path, offset = evidence.get("path"), evidence.get("offset")
        current.path = path if isinstance(path, str) else None
        current.offset = offset if type(offset) is int else None
        boundary_anchor = current.boundary.get("anchor") if current.boundary is not None else None
        if current.boundary is not None and (
            current.boundary.get("path") != current.path
            or current.offset is None
            or type(boundary_anchor) is not int
            or boundary_anchor <= current.offset
        ):
            current.boundary = None
        if not current.status_pending:
            current.ready.set()

    async def context(self, session_id: str, *, timeout_s: float = 0) -> McpTurnContext | None:
        current = self._turns.get(session_id)
        if current is None:
            return None
        if not current.ready.is_set() and timeout_s and not current.wait_expired:
            try:
                await asyncio.wait_for(current.ready.wait(), timeout_s)
            except TimeoutError:
                current.wait_expired = True
                return None
        if not current.ready.is_set():
            return None
        if current.ended or current.item_id is None:
            return None
        return McpTurnContext(current.response_id, current.item_id)
