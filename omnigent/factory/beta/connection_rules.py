"""Project-keyed connection rules, independent of watcher provisioning."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

from omnigent.factory.beta.kinds import (
    DOC_KINDS,
    fields_with_extensions,
    payload_with_extensions,
)
from omnigent.factory.beta.store import (
    BetaRevisionConflictError,
    BetaStoreError,
    BetaUnreadableDocumentError,
    Page,
    SqlAlchemyBetaFactoryStore,
    require_decoded_limit,
)
from omnigent.factory.connectors.types import RuleProvider
from omnigent.factory.managed_tasks import RULE_PROVIDERS
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

#: Deepest a rule's scope and filters may nest, well within what responses can encode.
RULE_MAX_DEPTH = 16
#: Most rules a project holds; the store refuses a new rule past it.
RULE_CAP = DOC_KINDS["connection_rule"].cap
#: Watcher lifecycle fields, written without a new revision.
_WATCHER_FIELDS = ("manager_task_id", "manager_operation")


class ConnectionRuleUnreadableError(BetaUnreadableDocumentError):
    """A present rule cannot be safely read or replaced by this reader."""


def read_connection_rule(payload: dict[str, Any]) -> ConnectionRule:
    """A stored rule, or :class:`ConnectionRuleUnreadableError` when it can't be read safely."""
    try:
        return ConnectionRule.from_payload(payload)
    except (KeyError, TypeError, ValueError) as error:
        raise ConnectionRuleUnreadableError("The connection rule cannot be read safely") from error


@dataclass(frozen=True)
class ConnectionAccountRef:
    connection_ref: str
    principal_user_id: str
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ConnectionRule:
    id: str
    project_id: str
    provider: RuleProvider
    provider_instance: str
    source_scope: dict[str, Any]
    scope_key: str
    account_ref: ConnectionAccountRef
    events: list[str]
    filters: dict[str, Any]
    desired_state: Literal["active", "paused"]
    revision: int
    created_by: str
    created_at: int
    request_key: str
    manager_task_id: str | None = None
    manager_operation: dict[str, Any] | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ConnectionRule:
        values = fields_with_extensions(cls, payload, version=1)
        values["account_ref"] = ConnectionAccountRef(
            **fields_with_extensions(ConnectionAccountRef, values["account_ref"])
        )
        rule = cls(**values)
        _require_field_types(rule)
        return rule


#: The ``source_scope`` field holding each provider's stable source id.
SOURCE_ID_FIELDS = {
    "jira": "project_id",
    "linear": "team_id",
    "github": "repository_id",
    "pagerduty": "service_id",
}


def source_scope_key(provider: str, source_scope: dict[str, Any]) -> str | None:
    """A rule's ``scope_key``: ``<provider>:<source id>``, or ``None`` without a usable id.

    Only the provider's stable id counts, never names, URLs or account data, so
    renaming a source keeps its key.
    """
    field_name = SOURCE_ID_FIELDS.get(provider)
    source_id = source_scope.get(field_name) if field_name is not None else None
    if (type(source_id) is int and source_id > 0) or (
        isinstance(source_id, str) and source_id != "" and source_id.strip() == source_id
    ):
        return f"{provider}:{source_id}"
    return None


def _within_depth(value: Any, depth: int = RULE_MAX_DEPTH) -> bool:
    """Whether *value*'s objects and lists nest at most *depth* levels, checked to that depth."""
    if isinstance(value, dict):
        value = list(value.values())
    elif not isinstance(value, list):
        return True
    return depth > 0 and all(_within_depth(item, depth - 1) for item in value)


def _require_field_types(rule: ConnectionRule) -> None:
    """Refuse a stored rule whose read and watcher fields have unexpected types."""
    texts = (
        rule.id,
        rule.project_id,
        rule.provider_instance,
        rule.scope_key,
        rule.account_ref.connection_ref,
        rule.account_ref.principal_user_id,
    )
    if not (
        all(isinstance(text, str) for text in texts)
        and rule.provider in RULE_PROVIDERS
        and rule.desired_state in ("active", "paused")
        and isinstance(rule.source_scope, dict)
        and isinstance(rule.filters, dict)
        and _within_depth(rule.source_scope)
        and _within_depth(rule.filters)
        and isinstance(rule.events, list)
        and all(isinstance(event, str) for event in rule.events)
        and type(rule.revision) is int
        and (
            rule.manager_task_id is None
            or (
                isinstance(rule.manager_task_id, str)
                and parse_uuid(rule.manager_task_id) == rule.manager_task_id
            )
        )
    ):
        raise ValueError("A connection rule field has an unexpected type")


class ConnectionRuleStore:
    """Store rule revisions without changing task state."""

    def __init__(self, store: SqlAlchemyBetaFactoryStore) -> None:
        self._store = store

    def get(self, project_id: str, rule_id: str) -> ConnectionRule | None:
        try:
            doc = self._store.get_doc(
                project_id, "connection_rule", rule_id, require_readable=True
            )
        except (BetaUnreadableDocumentError, KeyError, TypeError, ValueError) as error:
            raise ConnectionRuleUnreadableError(
                "The connection rule cannot be read safely"
            ) from error
        return read_connection_rule(doc.payload) if doc is not None else None

    def put(
        self,
        rule: ConnectionRule,
        *,
        expected_revision: int | None,
        previous: ConnectionRule | None = None,
    ) -> bool:
        """Insert with no expected revision, or replace exactly the revision and watcher read.

        Given *previous*, the rule as read, only *rule*'s watcher fields are written, at the
        same revision, and only while the stored ones are still *previous*'s.
        Returns False only when the project's gate is closed; any other refusal raises.
        """
        _require_field_types(rule)
        if previous is not None:
            watcher = {name: getattr(rule, name) for name in _WATCHER_FIELDS}
            read = {name: getattr(previous, name) for name in _WATCHER_FIELDS}
            return self._store.update_doc(
                rule.project_id,
                "connection_rule",
                rule.id,
                lambda current: {**current, **watcher},
                matches=lambda current: (
                    current.get("v") == 1
                    and current.get("revision") == previous.revision
                    and all(current.get(name) == value for name, value in read.items())
                ),
                conflict_message="The connection rule changed; read it again",
            )
        payload = asdict(rule)
        payload["account_ref"] = payload_with_extensions(payload["account_ref"])
        stored = payload_with_extensions(payload, version=1)
        require_decoded_limit("connection_rule", stored, label="A connection rule")
        if stored.get("revision") != (1 if expected_revision is None else expected_revision + 1):
            raise BetaRevisionConflictError("The next rule revision must advance by one")
        if expected_revision is None:
            return self._store.put_doc(
                rule.project_id,
                "connection_rule",
                rule.id,
                stored,
                insert_only=True,
                conflict_message="The connection rule changed; read it again",
            )
        return self._store.update_doc(
            rule.project_id,
            "connection_rule",
            rule.id,
            lambda _current: stored,
            # Watcher writes keep the revision, so a snapshot read before one must also conflict.
            matches=lambda current: (
                current.get("v") == 1
                and current.get("revision") == expected_revision
                and all(current.get(name) == stored.get(name) for name in _WATCHER_FIELDS)
            ),
            conflict_message="The connection rule changed; read it again",
        )

    def list_by_project(
        self,
        project_id: str,
        *,
        provider: str | None = None,
        after: str | None = None,
        limit: int = 50,
    ) -> Page[ConnectionRule]:
        """One page of rules in id order, keeping only *provider*'s when given.

        Payloads are encrypted, so the provider filter runs here over the whole capped set,
        read at once; more rows than the cap fail the read. Unreadable rules are skipped.
        """
        page = self._store.list_docs(project_id, "connection_rule", after=after, limit=RULE_CAP)
        if page.next_cursor is not None:
            raise BetaStoreError("The project holds more connection rules than its cap")
        matches: list[tuple[str, ConnectionRule]] = []
        skipped = page.unreadable
        for doc in page.items:
            try:
                rule = ConnectionRule.from_payload(doc.payload)
            except (KeyError, TypeError, ValueError):
                skipped += 1
                continue
            if provider is None or rule.provider == provider:
                matches.append((doc.key, rule))
        if skipped:
            _logger.warning("Skipped %d unreadable connection rules on a page", skipped)
        returned = matches[:limit]
        cursor = returned[-1][0].encode().hex() if len(matches) > limit else None
        return Page([rule for _, rule in returned], cursor)
