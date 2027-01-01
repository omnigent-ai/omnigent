"""Project-keyed connection rules, independent of watcher provisioning."""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Literal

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
from omnigent.factory.connectors.types import (
    SOURCE_SCOPED_ITEM_IDS,
    RuleProvider,
    SourceOccurrence,
)
from omnigent.factory.managed_tasks import PROVIDERS, RULE_PROVIDERS
from omnigent.factory.team import require_factory_team
from omnigent.server.auth import canonical_owner
from omnigent.server.routes.scheduled_task_permissions import (
    ConnectionOwner,
    scheduled_task_owner_id,
)
from omnigent.util.uuid import parse_uuid

if TYPE_CHECKING:
    from omnigent.entities import Project, ScheduledTask
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.team import FactoryTeam

_logger = logging.getLogger(__name__)

#: Deepest a rule's scope and filters may nest, well within what responses can encode.
RULE_MAX_DEPTH = 16
#: Most rules a project holds; the store refuses a new rule past it.
RULE_CAP = DOC_KINDS["connection_rule"].cap
#: What a write says when the rule changed under it.
RULE_CHANGED = "The connection rule changed; read it again"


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


def connection_owner(project: Project, team: FactoryTeam | None = None) -> ConnectionOwner:
    """Who *project*'s connections belong to: its verified *team*, or else its owner, or the
    local user on a single-user server, as each rule's ``account_ref.principal_user_id``
    records it."""
    if team is not None:
        return ConnectionOwner("team", team.owner_team)
    return ConnectionOwner("user", canonical_owner(project.user_id))


def project_connection_owner(runtime: FactoryRuntime, project: Project) -> ConnectionOwner:
    """:func:`connection_owner` with *project*'s team, which may block on the team hook."""
    return connection_owner(project, require_factory_team(runtime, project))


def stored_connection_owner(principal: str | None, task: ScheduledTask | None) -> ConnectionOwner:
    """Who a connection whose account names *principal* belongs to, once its project is gone:
    its stored watcher *task*'s owner if *principal* created it, and otherwise *principal*."""
    if task is not None and task.user_id == scheduled_task_owner_id(principal):
        return ConnectionOwner.of(task)
    return ConnectionOwner("user", principal)


#: The ``source_scope`` field holding each provider's stable source id.
SOURCE_ID_FIELDS = {
    "jira": "project_id",
    "linear": "team_id",
    "github": "repository_id",
    "pagerduty": "service_id",
}
#: Providers whose stable source id is a number, which a save never takes as a string.
NUMERIC_SOURCE_IDS = frozenset({"github"})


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


def parse_first_line(rule: ConnectionRule, line: str) -> SourceOccurrence | None:
    """The occurrence a forward's first line names, or None when it isn't one of *rule*'s.

    The URL is built from the rule, never taken from the line, whose text is untrusted.
    """
    provider = PROVIDERS[rule.provider]
    definition, name_field = provider.first_line, provider.source_name
    source = rule.source_scope.get(name_field) if name_field is not None else None
    if definition is None or not isinstance(source, str):
        return None
    match = re.fullmatch(
        f"{re.escape(provider.name)} ({definition.source_pattern})"
        f"{re.escape(definition.separator)}([1-9][0-9]{{0,9}}) ([a-z_]{{1,64}}) (\\S{{1,2048}})",
        line,
    )
    if match is None or match[1].casefold() != source.casefold() or match[3] not in rule.events:
        return None
    number = match[2]
    item = f"{source}{definition.separator}{number}"
    url = definition.url(rule.source_scope, item, number)
    if url is None or match[4].casefold() != url.casefold():
        return None
    item_id = number if rule.provider in SOURCE_SCOPED_ITEM_IDS else item
    source_id = rule.source_scope[SOURCE_ID_FIELDS[rule.provider]]
    return SourceOccurrence(
        rule.provider,
        rule.provider_instance,
        str(source_id),
        item_id,
        item_id,
        match[3],
        None,
        "",
        url,
    )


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

    def put(self, rule: ConnectionRule) -> bool:
        """Insert *rule* as its first revision; :meth:`put_reply_settings` writes later ones.

        Returns False only when the project's gate is closed; any other refusal raises.
        """
        _require_field_types(rule)
        payload = asdict(rule)
        payload["account_ref"] = payload_with_extensions(payload["account_ref"])
        stored = payload_with_extensions(payload, version=1)
        require_decoded_limit("connection_rule", stored, label="A connection rule")
        if stored.get("revision") != 1:
            raise BetaRevisionConflictError("A new rule starts at revision 1")
        return self._store.put_doc(
            rule.project_id,
            "connection_rule",
            rule.id,
            stored,
            insert_only=True,
            conflict_message=RULE_CHANGED,
        )

    def put_reply_settings(
        self, rule: ConnectionRule, settings: dict[str, bool]
    ) -> ConnectionRule | None:
        """Write *settings* and the next revision onto the stored *rule*, exactly the revision
        read, and return the rule as stored; None when the project's gate is closed.

        The watcher's steps write their fields without a revision, so the rest stays as stored.
        """
        written: list[dict[str, Any]] = []

        def change(current: dict[str, Any]) -> dict[str, Any]:
            changed = {**current, **settings, "revision": rule.revision + 1}
            require_decoded_limit("connection_rule", changed, label="A connection rule")
            written[:] = [changed]
            return changed

        if not self._store.update_doc(
            rule.project_id,
            "connection_rule",
            rule.id,
            change,
            matches=lambda current: (
                current.get("v") == 1 and current.get("revision") == rule.revision
            ),
            conflict_message=RULE_CHANGED,
        ):
            return None
        return read_connection_rule(written[0])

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
