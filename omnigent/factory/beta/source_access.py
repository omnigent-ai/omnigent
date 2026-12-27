"""Ask a provider, as a rule Owner's own connected account, about the rule's source.

A source is granted only on positive evidence from the call, revoked only on definitive
evidence, and otherwise unknown with a reason. Nothing here raises on a provider or store
failure, retries, sleeps or caches a result. A check makes one read-only provider request
and a fetch at most two, sharing one deadline. Log lines name only the provider and outcome.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict, Unpack, cast
from urllib.parse import quote

import httpx

from omnigent.connections import ConnectionStore, usable_token
from omnigent.factory.beta.connection_rules import SOURCE_ID_FIELDS, source_scope_key
from omnigent.factory.connectors import github, jira, linear, pagerduty
from omnigent.factory.connectors.types import Item, ResponseClass, classify_response
from omnigent.server import github_pr_status, provider_reads

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime

_logger = logging.getLogger(__name__)

Reason = Literal[
    "granted",
    # Revoked: the Owner's account definitely no longer reaches the source.
    "disconnected",
    "account_mismatch",
    "provider_denied",
    "scope_not_found",
    # Unknown: nothing definitive either way.
    "factory_disabled",
    "binding_mismatch",
    "credential_store_unavailable",
    "credential_expired",
    "rate_limited",
    "provider_unavailable",
    "provider_error",
]


@dataclass(frozen=True)
class Granted:
    reason: Reason = "granted"


@dataclass(frozen=True)
class Revoked:
    reason: Reason


@dataclass(frozen=True)
class Unknown:
    reason: Reason


@dataclass(frozen=True)
class NotVisible:
    """The item is gone or outside the source, while the source is still readable."""


SourceGrant = Granted | Revoked | Unknown
_UNKNOWN_REASONS: dict[ResponseClass, Reason] = {
    "rate_limited": "rate_limited",
    "unavailable": "provider_unavailable",
    "failed": "provider_error",
}


class SourceAsk(TypedDict):
    """What both reads take, all by keyword."""

    runtime: FactoryRuntime
    #: Each provider's connection store, by provider key.
    connections: Mapping[str, ConnectionStore[Any]]
    project_id: str
    #: The provider account id the rule was set up with.
    connection_ref: str
    #: The Owner whose own connection is used, and no one else's.
    principal_user_id: str
    provider: str
    provider_instance: str
    source_scope: dict[str, Any]
    scope_key: str
    #: The providers' HTTP transport (tests); the network when absent.
    transport: NotRequired[httpx.AsyncBaseTransport | None]


@dataclass(frozen=True)
class _Request:
    path: str
    #: A GraphQL query and its variables, posted; ``None`` sends a GET.
    query: dict[str, Any] | None = None


@dataclass(frozen=True)
class _SourceProvider:
    """Everything that differs between providers; all else is shared."""

    #: The API base for a rule's ``provider_instance``, or ``None`` when it names none.
    api_base: Callable[[str], str | None]
    #: The account id and instance of a stored connection.
    account: Callable[[Any], tuple[str, str]]
    scope_read: Callable[[str], _Request]
    #: Reads an item, given its source id and its item id.
    item_read: Callable[[str, str], _Request]
    #: What the source's items carry when the read shows the source id, else ``None``.
    scope_binding: Callable[[Any, str], Any]
    #: An item read's source binding and fields, given the stored connection.
    item: Callable[[Any, Any], tuple[Any, Item]]
    accept: str = "application/json"


_STABLE_ID = re.compile(r"[A-Za-z0-9-]+")
_PAGERDUTY_HOST = re.compile(r"[A-Za-z0-9-]+\.(eu\.)?pagerduty\.com")
_LINEAR_TEAM = "query($id: String!) { team(id: $id) { id } }"
_LINEAR_ISSUE = (
    "query($id: String!) { issue(id: $id) { id title url team { id } assignee { id } "
    "labels { nodes { id } } } }"
)


def _path(*segments: str) -> str:
    # Quoting keeps each id one segment; a dot segment would still climb the path.
    if any(segment in (".", "..") for segment in segments):
        raise ValueError("A path segment can't be a dot segment")
    return "/".join(quote(segment, safe="") for segment in segments)


def _shown(source_id: Any, expected: str) -> str | None:
    return expected if str(source_id) == expected else None


def _source_account(connection: Any) -> tuple[str, str]:
    return connection.account_id, connection.instance


def _jira_api(cloud_id: str) -> str | None:
    # Jira Cloud's OAuth API, keyed by the site's cloud id, which survives renaming it.
    return (
        f"https://api.atlassian.com/ex/jira/{cloud_id}/"
        if _STABLE_ID.fullmatch(cloud_id)
        else None
    )


def _jira_item(body: Any, connection: Any) -> tuple[Any, Item]:
    if not connection.site_url:
        raise ValueError("A Jira connection stores its site for browse links")
    item = jira.issue_item(body, browse_base_url=connection.site_url)
    return jira.issue_source_id(body), item


def _pagerduty_api(instance: str) -> str | None:
    match = _PAGERDUTY_HOST.fullmatch(instance)
    return f"https://api.{match[1] or ''}pagerduty.com/" if match else None


_PROVIDERS: dict[str, _SourceProvider] = {
    "github": _SourceProvider(
        api_base=lambda instance: github_pr_status.API_BASE if instance == "github.com" else None,
        # GitHub's own store returns a GithubConnection.
        account=lambda connection: (str(connection.github_user_id), "github.com"),
        scope_read=lambda source: _Request(_path("repositories", source)),
        item_read=lambda source, item: _Request(_path("repositories", source, "issues", item)),
        # Repository names can change, so only its numeric id shows the source; its
        # items carry the API URL that the same read returned.
        scope_binding=lambda body, source: body["url"] if _shown(body["id"], source) else None,
        item=lambda body, _: (body["repository_url"], github.issue_item(body)),
        accept=github_pr_status.ACCEPT,
    ),
    "jira": _SourceProvider(
        api_base=_jira_api,
        account=_source_account,
        scope_read=lambda source: _Request(_path("rest", "api", "3", "project", source)),
        item_read=lambda _, item: _Request(
            _path("rest", "api", "3", "issue", item)
            + "?fields=summary,project,labels,assignee,status"
        ),
        scope_binding=lambda body, source: _shown(body["id"], source),
        item=_jira_item,
    ),
    "linear": _SourceProvider(
        api_base=lambda instance: "https://api.linear.app/" if instance else None,
        account=_source_account,
        scope_read=lambda source: _Request(
            "graphql", {"query": _LINEAR_TEAM, "variables": {"id": source}}
        ),
        item_read=lambda _, item: _Request(
            "graphql", {"query": _LINEAR_ISSUE, "variables": {"id": item}}
        ),
        scope_binding=lambda body, source: _shown(body["data"]["team"]["id"], source),
        item=lambda body, _: (
            linear.issue_source_id(body["data"]["issue"]),
            linear.issue_item(body["data"]["issue"]),
        ),
    ),
    "pagerduty": _SourceProvider(
        api_base=_pagerduty_api,
        account=_source_account,
        scope_read=lambda source: _Request(_path("services", source)),
        item_read=lambda _, item: _Request(_path("incidents", item)),
        scope_binding=lambda body, source: _shown(body["service"]["id"], source),
        item=lambda body, _: (
            pagerduty.incident_source_id(body["incident"]),
            pagerduty.incident_item(body["incident"]),
        ),
        accept="application/vnd.pagerduty+json;version=2",
    ),
}


async def check_source_grant(**ask: Unpack[SourceAsk]) -> SourceGrant:
    """Whether the rule's source is still granted to the Owner's connected account."""
    result = await _read(None, ask)
    _log("check", ask["provider"], result)
    # Without an item id, the read stops at the source's grant.
    return cast(SourceGrant, result)


async def fetch_source_item(
    *, item_id: str, **ask: Unpack[SourceAsk]
) -> Item | NotVisible | Revoked | Unknown:
    """One item's fields, read after re-checking its source as :func:`check_source_grant` does.

    :param item_id: Jira's issue id, Linear's issue id, PagerDuty's incident id, or a
        GitHub issue or pull number in the rule's repository.
    """
    result = await _read(item_id, ask)
    _log("fetch", ask["provider"], result)
    # With an item id, a granted source always goes on to the item read.
    return cast("Item | NotVisible | Revoked | Unknown", result)


def _log(action: str, provider: str, result: Any) -> None:
    outcome = "item" if isinstance(result, Item) else getattr(result, "reason", "not_visible")
    name = provider if provider in _PROVIDERS else "unsupported"
    _logger.info("Factory source %s for %s: %s", action, name, outcome)


async def _read(
    item_id: str | None, ask: SourceAsk
) -> Item | NotVisible | Granted | Revoked | Unknown:
    provider, provider_instance = ask["provider"], ask["provider_instance"]
    try:
        # Off the event loop: a stale gate entry reads the project from the database.
        factory_open = await asyncio.to_thread(ask["runtime"].beta_open, ask["project_id"])
    except Exception:  # noqa: BLE001 — a gate that can't be read stays closed
        factory_open = False
    if not factory_open:
        return Unknown("factory_disabled")
    definition = _PROVIDERS.get(provider)
    api_base = definition.api_base(provider_instance) if definition is not None else None
    key = source_scope_key(provider, ask["source_scope"])
    if definition is None or api_base is None or key != ask["scope_key"]:
        return Unknown("binding_mismatch")
    credential = await _credential(definition, ask)
    if not isinstance(credential, tuple):
        return credential
    connection, pause_scope = credential
    headers = {"Accept": definition.accept, "Authorization": f"Bearer {connection.access_token}"}
    source_id = str(ask["source_scope"][SOURCE_ID_FIELDS[provider]])
    try:
        async with (
            # Both reads share the bound a batch of GitHub PR-status reads gets.
            asyncio.timeout(github_pr_status.STATUS_DEADLINE_S),
            provider_reads.client(api_base, transport=ask.get("transport")) as http,
        ):
            outcome, body, _ = await _ask(
                http, definition.scope_read(source_id), headers, pause_scope
            )
            if outcome != "ok":
                return _refused(outcome, not_found=Revoked("scope_not_found"))
            binding = definition.scope_binding(body, source_id)
            if binding is None:
                return Unknown("provider_error")
            if item_id is None:
                return Granted()
            request = definition.item_read(source_id, item_id)
            outcome, body, status = await _ask(http, request, headers, pause_scope)
            # A readable source can still hide one item, as Jira's issue security does;
            # only a 401 says the credential itself was refused.
            if outcome == "denied" and status != 401:
                return NotVisible()
            if outcome != "ok":
                return _refused(outcome, not_found=NotVisible())
            item_binding, item = definition.item(body, connection)
            return item if item_binding == binding else NotVisible()
    except TimeoutError:
        return Unknown("provider_unavailable")
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        return Unknown("provider_error")


async def _credential(
    definition: _SourceProvider, ask: SourceAsk
) -> tuple[Any, str] | Revoked | Unknown:
    """The Owner's own usable connection and rate-limit scope, or why there's none."""
    owner, store = ask["principal_user_id"], ask["connections"].get(ask["provider"])
    if store is None:
        return Unknown("credential_store_unavailable")
    try:
        connection = await asyncio.to_thread(store.get, owner, with_tokens=True)
        if connection is None:
            return Revoked("disconnected")
        account, instance = definition.account(connection)
        # The same scope as the account's other reads, so they share one rate limit.
        usable = usable_token(
            connection, user_id=owner, provider=ask["provider"], account_id=account
        )
    except Exception:  # noqa: BLE001 — a store failure is unknown, never a revocation
        return Unknown("credential_store_unavailable")
    if account != ask["connection_ref"]:
        return Revoked("account_mismatch")
    if instance != ask["provider_instance"]:
        return Unknown("binding_mismatch")
    if not isinstance(usable, tuple):
        return Unknown(
            "credential_expired" if usable == "expired" else "credential_store_unavailable"
        )
    return connection, usable[0]


async def _ask(
    http: httpx.AsyncClient, request: _Request, headers: dict[str, str], pause_scope: str
) -> tuple[ResponseClass, Any, int]:
    """The outcome, the JSON body and the status of one request; status 0 without an answer."""
    try:
        response = await provider_reads.send(
            http, request.path, headers=headers, scope=pause_scope, query=request.query
        )
    except provider_reads.ProviderReadError as error:
        return ("rate_limited" if error.reason == "rate_limited" else "unavailable"), None, 0
    if response is None:
        return "unavailable", None, 0
    try:
        body = response.json()
    except ValueError:
        body = None
    outcome = classify_response(body, response.status_code, headers=response.headers)
    if outcome == "ok" and (response.status_code != 200 or body is None):
        return "failed", body, response.status_code
    return outcome, body, response.status_code


def _refused(
    outcome: ResponseClass, *, not_found: NotVisible | Revoked
) -> NotVisible | Revoked | Unknown:
    if outcome == "denied":
        return Revoked("provider_denied")
    if outcome == "not_found":
        return not_found
    return Unknown(_UNKNOWN_REASONS[outcome])
