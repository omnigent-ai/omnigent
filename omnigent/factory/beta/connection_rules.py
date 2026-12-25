"""Project-keyed connection rules, independent of watcher provisioning."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Literal

from omnigent.factory.beta.kinds import CONNECTION_RULE_MAX_BYTES, DOC_KINDS
from omnigent.factory.beta.store import (
    BetaStoreError,
    BetaUnreadableDocumentError,
    Page,
    SqlAlchemyBetaFactoryStore,
)
from omnigent.util.uuid import parse_uuid

_logger = logging.getLogger(__name__)

#: Deepest a rule's scope and filters may nest, well within what responses can encode.
RULE_MAX_DEPTH = 16
#: Most rules a project holds; the store refuses a new rule past it.
RULE_CAP = DOC_KINDS["connection_rule"].cap


class ConnectionRuleUnreadableError(BetaUnreadableDocumentError):
    """A present rule cannot be safely read or replaced by this reader."""


def _fields_with_extensions(model: type[Any], payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Connection rule fields must be objects")
    known = {definition.name for definition in fields(model)} - {"extra"}
    values = {key: value for key, value in payload.items() if key in known}
    values["extra"] = {
        key: value for key, value in payload.items() if key not in known and key != "extra"
    }
    return values


@dataclass(frozen=True)
class ConnectionAccountRef:
    connection_ref: str
    principal_user_id: str
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ConnectionDestination:
    kind: Literal["lead", "factory_ticket"]
    stage_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)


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
    # Post a link to the Factory ticket on the source item; off unless stored as JSON true.
    post_ticket_link: bool = False
    extra: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> ConnectionRule:
        if type(payload.get("v")) is not int or payload["v"] != 1:
            raise ValueError("Unsupported connection rule version")
        values = _fields_with_extensions(cls, payload)
        values["extra"].pop("v", None)
        values["post_ticket_link"] = values.get("post_ticket_link") is True
        values["account_ref"] = ConnectionAccountRef(
            **_fields_with_extensions(ConnectionAccountRef, values["account_ref"])
        )
        values["destination"] = ConnectionDestination(
            **_fields_with_extensions(ConnectionDestination, values["destination"])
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
        rule.destination_project_id,
        rule.account_ref.connection_ref,
        rule.account_ref.principal_user_id,
    )
    if not (
        all(isinstance(text, str) for text in texts)
        and rule.provider in ("jira", "linear", "github", "pagerduty")
        and rule.desired_state in ("active", "paused")
        and rule.destination.kind in ("lead", "factory_ticket")
        and (rule.destination.stage_id is None or isinstance(rule.destination.stage_id, str))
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
    """Store rule revisions without changing watcher generations or task state."""

    def __init__(self, store: SqlAlchemyBetaFactoryStore) -> None:
        self._store = store

    def get(self, project_id: str, rule_id: str) -> ConnectionRule | None:
        try:
            doc = self._store.get_doc(
                project_id, "connection_rule", rule_id, require_readable=True
            )
            return ConnectionRule.from_payload(doc.payload) if doc is not None else None
        except (BetaUnreadableDocumentError, KeyError, TypeError, ValueError) as error:
            raise ConnectionRuleUnreadableError(
                "The connection rule cannot be read safely"
            ) from error

    def put(self, rule: ConnectionRule, *, expected_revision: int | None) -> bool:
        """Insert with no expected revision, or replace exactly the revision read."""
        _require_field_types(rule)
        payload = asdict(rule)
        extra = payload.pop("extra")
        extra.pop("extra", None)
        for name in ("account_ref", "destination"):
            nested = payload[name]
            extensions = nested.pop("extra")
            extensions.pop("extra", None)
            payload[name] = {**extensions, **nested}
        stored = {**extra, **payload, "v": 1}
        # Readers drop a larger rule, so refuse it rather than save one nobody can read.
        text = json.dumps(stored, separators=(",", ":"), ensure_ascii=False)
        if len(text.encode("utf-8")) > CONNECTION_RULE_MAX_BYTES:
            raise BetaStoreError(
                f"A connection rule holds at most {CONNECTION_RULE_MAX_BYTES} bytes"
            )
        return self._store.put_connection_rule(
            rule.project_id,
            rule.id,
            stored,
            expected_revision=expected_revision,
            expected_version=1,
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
