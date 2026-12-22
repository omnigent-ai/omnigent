"""Project-keyed connection rules, independent of watcher provisioning."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

from omnigent.factory.beta.store import Page, SqlAlchemyBetaFactoryStore


@dataclass(frozen=True)
class ConnectionAccountRef:
    connection_ref: str
    principal_user_id: str


@dataclass(frozen=True)
class ConnectionDestination:
    kind: Literal["lead", "factory_ticket"]
    stage_id: str | None = None


@dataclass(frozen=True)
class ConnectionRule:
    id: str
    project_id: str
    provider: Literal["jira", "linear", "github", "pagerduty"]
    provider_instance: str
    source_scope: dict[str, Any]
    scope_key: str
    account_ref: ConnectionAccountRef
    events: list[str]
    filters: dict[str, Any]
    destination: ConnectionDestination
    destination_project_id: str
    desired_state: Literal["active", "paused"]
    revision: int
    watcher_generation: int
    created_by: str
    created_at: int
    request_key: str
    manager_task_id: str | None = None
    retiring_manager_task_id: str | None = None
    manager_operation: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ConnectionRule:
        known_fields = {definition.name for definition in fields(cls)} - {"extra"}
        values = {key: value for key, value in payload.items() if key in known_fields}
        values["extra"] = {
            key: value
            for key, value in payload.items()
            if key not in known_fields and key not in {"v", "extra"}
        }
        values["account_ref"] = ConnectionAccountRef(**values["account_ref"])
        values["destination"] = ConnectionDestination(**values["destination"])
        return cls(**values)


class ConnectionRuleStore:
    """Store rule revisions without changing watcher generations or task state."""

    def __init__(self, store: SqlAlchemyBetaFactoryStore) -> None:
        self._store = store

    def get(self, project_id: str, rule_id: str) -> ConnectionRule | None:
        doc = self._store.get_doc(project_id, "connection_rule", rule_id)
        return ConnectionRule.from_payload(doc.payload) if doc is not None else None

    def put(self, rule: ConnectionRule, *, expected_revision: int | None) -> bool:
        """Insert with no expected revision, or replace exactly the revision read."""
        payload = asdict(rule)
        extra = payload.pop("extra")
        extra.pop("extra", None)
        return self._store.put_connection_rule(
            rule.project_id,
            rule.id,
            {**extra, **payload, "v": 1},
            expected_revision=expected_revision,
        )

    def list_by_project(
        self, project_id: str, *, after: str | None = None, limit: int = 50
    ) -> Page[ConnectionRule]:
        page = self._store.list_docs(project_id, "connection_rule", after=after, limit=limit)
        return Page(
            [ConnectionRule.from_payload(doc.payload) for doc in page.items], page.next_cursor
        )
