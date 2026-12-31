"""Evaluation of typed conditions attached to Factory tickets."""

from __future__ import annotations

import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.factory.beta.kinds import ID, fields_with_extensions, payload_with_extensions
from omnigent.factory.beta.store import BetaStoreError, SqlAlchemyBetaFactoryStore
from omnigent.factory.redaction import scan_text
from omnigent.server.github_pr_status import is_github_pull_request


def evaluate_wait(
    wait: dict[str, Any],
    *,
    now: int,
    pr_status: dict[str, Any] | None = None,
    target_ticket: Any = None,
    target_stage: Any = None,
) -> tuple[str, str] | None:
    """Evaluate an observed condition without disclosing private pull request state."""
    kind = wait.get("kind")
    if kind in {"pr_merged", "pr_closed", "pr_checks_settled"}:
        if pr_status is not None and pr_status.get("public") is True:
            state = pr_status.get("state")
            if kind == "pr_merged":
                if state == "MERGED":
                    return "satisfied", "Pull request merged."
                if state == "CLOSED":
                    return "failed", "Pull request closed without merging."
                if "merge-queue:kicked" in (pr_status.get("labels") or []):
                    return "failed", "Pull request was kicked from the merge queue."
            elif kind == "pr_closed" and state in {"MERGED", "CLOSED"}:
                return "satisfied", f"Pull request is {state.lower()}."
            elif kind == "pr_checks_settled":
                if state in {"MERGED", "CLOSED"}:
                    return "satisfied", f"Pull request is {state.lower()}."
                checks = pr_status.get("checks")
                if pr_status.get("checks_supported") is True and isinstance(checks, dict):
                    pending = checks.get("pending")
                    failing = checks.get("failing")
                    if pending == 0 and isinstance(failing, int) and failing > 0:
                        return "failed", f"{failing} pull request check(s) failed."
                    if (
                        checks.get("partial") is False
                        and checks.get("total", 0) > 0
                        and pending == 0
                        and failing == 0
                    ):
                        return "satisfied", "Pull request checks passed."
    elif kind == "ticket_done" and target_ticket is not None and target_stage is not None:
        if isinstance(target_stage, dict):
            complete = target_stage.get("is_complete") is True
            outcome = target_stage.get("outcome", "done")
        else:
            complete = getattr(target_stage, "is_complete", False) is True
            outcome = getattr(target_stage, "outcome", "done")
        if complete:
            return "satisfied", f"Target ticket finished: {outcome}."
    elif kind == "ask_answered" and target_ticket is not None:
        labels = (
            target_ticket.get("labels", [])
            if isinstance(target_ticket, dict)
            else target_ticket.labels
        )
        if not any(
            isinstance(label, dict) and label.get("key") == "needs-human" for label in labels
        ):
            return "satisfied", "Target ticket has no open human ask."
    deadline = wait.get("deadline_at")
    if type(deadline) is int and now >= deadline:
        return "deadline", "Wait deadline reached."
    return None


@dataclass
class _Wait:
    id: str
    ticket_id: str
    kind: str
    target_ref: str
    title: str
    detail: str
    deadline_at: int | None
    owner_session_id: str | None
    owner_identity_id: str | None
    owner_user_id: str | None
    status: str
    created_at: int
    outcome: str = ""
    summary: str = ""
    due_at: int | None = None
    close_reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


def _decode(payload: dict[str, Any]) -> dict[str, Any]:
    return asdict(_Wait(**fields_with_extensions(_Wait, payload, version=1)))


def _clean(text: str, field_name: str) -> str:
    found: list[dict[str, Any]] = []
    result = scan_text(text, field_name, found)
    if found:
        raise BetaStoreError(f"{field_name} contains a secret")
    return result


class ConditionWaits:
    """Bounded encrypted wait documents under one project."""

    def __init__(self, store: SqlAlchemyBetaFactoryStore, project_id: str) -> None:
        self.store = store
        self.project_id = project_id

    def list_waits(
        self, *, ticket_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise BetaStoreError("limit must be between 1 and 2000")
        result: list[dict[str, Any]] = []
        after = None
        for _ in range(20):
            page = self.store.list_docs(self.project_id, "ticket_wait", after=after, limit=100)
            for doc in page.items:
                value = _decode(doc.payload)
                if (ticket_id is None or value["ticket_id"] == ticket_id) and (
                    status is None or value["status"] == status
                ):
                    result.append(value)
                    if len(result) == limit:
                        return result
            after = page.next_cursor
            if after is None:
                break
        return result

    def get(self, wait_id: str) -> dict[str, Any] | None:
        doc = self.store.get_doc(self.project_id, "ticket_wait", wait_id)
        return _decode(doc.payload) if doc is not None else None

    def create(
        self,
        ticket_id: str,
        kind: str,
        *,
        target_ref: str = "",
        title: str = "",
        detail: str = "",
        deadline_at: int | None = None,
        owner_session_id: str | None = None,
        owner_identity_id: str | None = None,
        owner_user_id: str | None = None,
    ) -> dict[str, Any]:
        if re.fullmatch(ID.pattern, ticket_id) is None:
            raise BetaStoreError("invalid ticket id")
        if deadline_at is not None and type(deadline_at) is not int:
            raise BetaStoreError("invalid deadline")
        if kind in {"pr_merged", "pr_closed", "pr_checks_settled"}:
            if not is_github_pull_request(target_ref):
                raise BetaStoreError("invalid pull request URL")
        elif kind in {"ticket_done", "ask_answered"}:
            target_ref = target_ref or (ticket_id if kind == "ask_answered" else "")
            if re.fullmatch(ID.pattern, target_ref) is None:
                raise BetaStoreError("invalid target ticket id")
            if kind == "ticket_done" and target_ref == ticket_id:
                raise BetaStoreError("a ticket cannot wait for itself")
        elif kind == "deadline":
            if target_ref or deadline_at is None:
                raise BetaStoreError("deadline needs a deadline and no target")
        else:
            raise BetaStoreError("unknown wait kind")
        title, detail = _clean(title, "title"), _clean(detail, "detail")
        wait = _Wait(
            id=uuid.uuid4().hex,
            ticket_id=ticket_id,
            kind=kind,
            target_ref=target_ref,
            title=title,
            detail=detail,
            deadline_at=deadline_at,
            owner_session_id=owner_session_id,
            owner_identity_id=owner_identity_id,
            owner_user_id=owner_user_id,
            status="waiting",
            created_at=int(time.time()),
        )
        if not self.store.put_unique_doc(
            self.project_id,
            "ticket_wait",
            wait.id,
            payload_with_extensions(asdict(wait), version=1),
            lambda existing: (
                existing.get("ticket_id") == ticket_id
                and existing.get("kind") == kind
                and existing.get("target_ref") == target_ref
                and existing.get("status") in {"waiting", "due"}
            ),
        ):
            raise BetaStoreError("an open wait already exists, or Factory is off")
        return asdict(wait)

    def _transition(
        self, wait_id: str, allowed: set[str], changes: dict[str, Any]
    ) -> dict[str, Any] | None:
        def change(payload: dict[str, Any]) -> dict[str, Any]:
            return {**payload, **changes}

        changed = self.store.update_doc(
            self.project_id,
            "ticket_wait",
            wait_id,
            change,
            matches=lambda payload: payload.get("status") in allowed,
        )
        return self.get(wait_id) if changed else None

    def mark_due(
        self, wait_id: str, *, outcome: str, summary: str, now: int | None = None
    ) -> dict[str, Any] | None:
        if outcome not in {"satisfied", "failed", "deadline"}:
            raise BetaStoreError("invalid wait outcome")
        return self._transition(
            wait_id,
            {"waiting"},
            {
                "status": "due",
                "outcome": outcome,
                "summary": summary,
                "due_at": int(time.time()) if now is None else now,
            },
        )

    def resolve(self, wait_id: str, *, reason: str = "") -> dict[str, Any] | None:
        return self._transition(
            wait_id,
            {"waiting", "due"},
            {"status": "done", "close_reason": _clean(reason, "close_reason")},
        )

    def drop(self, wait_id: str, *, reason: str) -> dict[str, Any] | None:
        if not reason.strip():
            raise BetaStoreError("a drop reason is required")
        return self._transition(
            wait_id,
            {"waiting", "due"},
            {"status": "dropped", "close_reason": _clean(reason, "close_reason")},
        )


class WaitCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str
    kind: str
    target_ref: str = ""
    title: str = ""
    detail: str = ""
    deadline_at: int | None = None
    owner_session_id: str | None = None
    owner_identity_id: str | None = None
    owner_user_id: str | None = None


class WaitList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: str | None = None
    status: str | None = None
    limit: int = Field(default=50, ge=1, le=2000)


class WaitClose(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = ""


class WaitRef(WaitClose):
    wait_id: str


def create_for_runtime(runtime: Any, project_id: str, body: WaitCreate) -> dict[str, Any]:
    """Check both ticket references against the caller's project before inserting."""
    if runtime.tickets.get_ticket(project_id, body.ticket_id) is None:
        raise BetaStoreError("ticket not found in project")
    target = body.target_ref or (body.ticket_id if body.kind == "ask_answered" else "")
    if body.kind in {"ticket_done", "ask_answered"}:
        if runtime.tickets.get_ticket(project_id, target) is None:
            raise BetaStoreError("target ticket not found in project")
    return ConditionWaits(runtime.beta, project_id).create(**body.model_dump())
