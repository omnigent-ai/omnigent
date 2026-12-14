"""Live Databricks model discovery for native coding harnesses."""

from __future__ import annotations

import logging
import re
import warnings
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

import httpx

_logger = logging.getLogger(__name__)

CLAUDE_MODEL_FAMILIES: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku")

_MODEL_SERVICES_PATH = "/api/2.1/unity-catalog/model-services"
_ANTHROPIC_MODELS_PATH = "/ai-gateway/anthropic/v1/models"
_MODEL_SERVICE_PREFIX = "model-services/"
_SYSTEM_MODEL_PREFIX = "system.ai."
_MODEL_SERVICES_MAX_RESULTS = 1000
_MODEL_SERVICES_PARENT = "schemas/system.ai"
#: Wire API a model service must advertise for the codex Responses route to serve it.
_CODEX_RESPONSES_API_TYPE = "codex/v1/responses"
#: Wire API name and prefix a model service advertises for the native Gemini gateway route.
_GEMINI_API_TYPE = "gemini"
_GEMINI_API_TYPE_PREFIX = "gemini/"
_PAGE_SIZE = 100
_MAX_PAGES = 100
_HTTP_TIMEOUT_S = 10.0


#: Catalog spellings the same endpoint can be served under. Ordered by
#: Unity Catalog model-service ids are the routable v3 spelling. The legacy
#: ``databricks-`` form remains accepted for comparisons and compatibility.
_CATALOG_SPELLINGS: tuple[str, ...] = (_SYSTEM_MODEL_PREFIX, "databricks-")

# DATABRICKS-PATCH(codex-live-model-discovery)
#: ``gpt-5-6-sol`` → ``("gpt", "5", "6", "sol")``. Mirrors
#: ``codex_model_vocabulary._GPT_ID_RE`` without reaching into its privates.
_GPT_VERSIONED_ID_RE = re.compile(r"^(gpt|codex)-(\d+)-(\d+)(?:-([a-z0-9]+))?$")


def _bare_model_id(model_id: str) -> str:
    """Strip the catalog spelling so ids compare across vocabularies."""
    lowered = model_id.lower()
    for prefix in _CATALOG_SPELLINGS:
        if lowered.startswith(prefix):
            return lowered[len(prefix) :]
    return lowered


def _natural_model_key(model_id: str) -> tuple[tuple[int, str | int], ...]:
    """Return a comparison key that orders numeric model versions naturally.

    Keyed on the bare id so the catalog spelling never outranks the version.
    """
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in re.split(r"(\d+)", _bare_model_id(model_id))
        if part
    )


def _prefer_system_model_spelling(model_ids: Iterable[str]) -> list[str]:
    """Canonicalize model ids onto the Unity Catalog spelling.

    :param model_ids: Catalog ids from one or more listings, possibly naming
        the same endpoint under two spellings.
    :returns: One id per model, sorted, with ``system.ai.`` winning ties.
    """
    best: dict[str, str] = {}
    for model_id in model_ids:
        bare = _bare_model_id(model_id)
        if model_id.lower().startswith("databricks-"):
            model_id = f"{_SYSTEM_MODEL_PREFIX}{bare}"
        current = best.get(bare)
        if current is None or _spelling_rank(model_id) < _spelling_rank(current):
            best[bare] = model_id
    return sorted(best.values())


def _spelling_rank(model_id: str) -> int:
    """Rank a catalog spelling; lower wins."""
    lowered = model_id.lower()
    for rank, prefix in enumerate(_CATALOG_SPELLINGS):
        if lowered.startswith(prefix):
            return rank
    return len(_CATALOG_SPELLINGS)


def _claude_family_of(model_id: str, *, marker: str) -> str | None:
    """Return the Claude family *model_id* belongs to, if any."""
    _, separator, suffix = model_id.lower().partition(marker)
    if not separator:
        return None
    segments = suffix.split("-")
    return next((family for family in CLAUDE_MODEL_FAMILIES if family in segments), None)


def _models_by_claude_family(model_ids: list[str], *, marker: str) -> dict[str, str]:
    """Select the newest model id for every Claude family in *model_ids*."""
    result: dict[str, str] = {}
    for family in CLAUDE_MODEL_FAMILIES:
        candidates = [
            model_id
            for model_id in model_ids
            if _claude_family_of(model_id, marker=marker) == family
        ]
        if candidates:
            result[family] = max(candidates, key=_natural_model_key)
    return result


def _all_claude_models(model_ids: list[str], *, marker: str) -> tuple[str, ...]:
    """Keep every Claude-family id in *model_ids*, newest first per family."""
    claude_ids = [
        model_id
        for model_id in model_ids
        if _claude_family_of(model_id, marker=marker) is not None
    ]
    return tuple(sorted(claude_ids, key=_natural_model_key, reverse=True))


def preferred_served_claude_model(
    served_ids: Iterable[str], *, preferred_model_id: str
) -> str | None:
    """Choose a served Claude id closest to *preferred_model_id*.

    Equivalent ``databricks-`` and ``system.ai.`` spellings identify the same
    endpoint. Otherwise, the newest served model in the requested family wins.
    Cross-family fallback is the caller's job (tier precedence lives there),
    so no same-family match returns ``None``.

    :param served_ids: Model ids an authoritative workspace listing returned.
    :param preferred_model_id: The implicit catalog default to match.
    :returns: A served id, or ``None`` when no compatible Claude id is known.
    """
    preferred_family = _claude_family_of(preferred_model_id, marker="claude-")
    if preferred_family is None:
        return None
    claude_ids = _prefer_system_model_spelling(
        model_id
        for model_id in served_ids
        if _claude_family_of(model_id, marker="claude-") is not None
    )
    if not claude_ids:
        return None
    preferred_bare_id = _bare_model_id(preferred_model_id)
    equivalent = next(
        (model_id for model_id in claude_ids if _bare_model_id(model_id) == preferred_bare_id),
        None,
    )
    if equivalent is not None:
        return equivalent
    return _models_by_claude_family(claude_ids, marker="claude-").get(preferred_family)


def _reported_api_types(service: dict[str, object]) -> tuple[bool, set[str]]:
    """Return ``(has_explicit_list, normalized_values)`` for ``supported_api_types``."""
    api_types = service.get("supported_api_types")
    if api_types is None or api_types == []:
        return False, set()
    if not isinstance(api_types, list):
        return True, set()
    reported = {value.strip().lower() for value in api_types if isinstance(value, str)}
    return True, reported


def _advertises_api_type(service: dict[str, object], api_type: str) -> bool:
    """Whether *service* serves *api_type*, compared trimmed and case-insensitively.

    A missing, ``null`` or empty ``supported_api_types`` counts as yes, matching
    listings that predate the field; any other non-list value counts as no.
    """
    has_explicit, reported = _reported_api_types(service)
    if not has_explicit:
        return True
    return api_type.lower() in reported


def _is_gemini_service(service: dict[str, object], model_id: str) -> bool:
    """Whether *service* supports the native Gemini gateway wire protocol."""
    has_explicit, reported = _reported_api_types(service)
    if not has_explicit:
        return _bare_model_id(model_id).startswith("gemini-")
    return any(
        value == _GEMINI_API_TYPE or value.startswith(_GEMINI_API_TYPE_PREFIX)
        for value in reported
    )


def _workspace_headers(token: str, workspace_id: str | None = None) -> dict[str, str]:
    """Bearer headers plus the workspace selector unified hosts require.

    A host fronting many workspaces routes workspace-scoped APIs by the
    ``X-Databricks-Org-Id`` header; without it the request is redirected to
    the login page instead of answered.
    """
    headers = {"Authorization": f"Bearer {token}"}
    if workspace_id:
        from omnigent.cli_auth import DATABRICKS_ORG_ID_HEADER

        headers[DATABRICKS_ORG_ID_HEADER] = workspace_id
    return headers


def _list_model_service_ids(
    client: httpx.Client,
    workspace_url: str,
    headers: dict[str, str],
    *,
    api_type: str | None = None,
    service_filter: Callable[[dict[str, object], str], bool] | None = None,
) -> list[str]:
    """List Databricks-managed ``system.ai`` model-service identifiers.

    :param api_type: When set, keep only services that advertise it, e.g.
        ``"codex/v1/responses"`` (see :func:`_advertises_api_type`).
    :param service_filter: Optional predicate receiving each service dict and its
        normalized ``system.ai`` model identifier.
    """
    model_ids: list[str] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    for _ in range(_MAX_PAGES):
        params: dict[str, str] = {
            "max_results": str(_MODEL_SERVICES_MAX_RESULTS),
            "parent": _MODEL_SERVICES_PARENT,
        }
        if page_token is not None:
            params["page_token"] = page_token
        response = client.get(
            f"{workspace_url.rstrip('/')}{_MODEL_SERVICES_PATH}",
            headers=headers,
            params=params,
        )
        response.raise_for_status()
        payload: object = response.json()
        if not isinstance(payload, dict):
            raise ValueError("Databricks model-services response must be an object")
        services = payload.get("model_services")
        if isinstance(services, list):
            for service in services:
                if not isinstance(service, dict):
                    continue
                raw_name = service.get("name")
                if not isinstance(raw_name, str):
                    continue
                if api_type is not None and not _advertises_api_type(service, api_type):
                    continue
                model_id = raw_name.strip()
                if model_id.startswith(_MODEL_SERVICE_PREFIX):
                    model_id = model_id[len(_MODEL_SERVICE_PREFIX) :]
                if not model_id.startswith(_SYSTEM_MODEL_PREFIX):
                    continue
                if service_filter is not None and not service_filter(service, model_id):
                    continue
                model_ids.append(model_id)
        raw_next = payload.get("next_page_token")
        if not isinstance(raw_next, str) or not raw_next:
            break
        if raw_next in seen_tokens:
            raise ValueError("Databricks model-services pagination repeated a page token")
        seen_tokens.add(raw_next)
        page_token = raw_next
    else:
        # Exhausted the page budget with a next-page token still pending: the
        # listing is partial, so the newest model of a family could be missed.
        _logger.warning(
            "Databricks model-services listing truncated after %d pages; "
            "discovery may miss newer models",
            _MAX_PAGES,
        )
    return sorted(set(model_ids))


def _list_anthropic_gateway_ids(
    client: httpx.Client,
    workspace_url: str,
    headers: dict[str, str],
) -> list[str]:
    """List legacy Databricks Anthropic-gateway model identifiers."""
    response = client.get(
        f"{workspace_url.rstrip('/')}{_ANTHROPIC_MODELS_PATH}",
        headers=headers,
    )
    response.raise_for_status()
    payload: object = response.json()
    if not isinstance(payload, dict):
        raise ValueError("Databricks Anthropic models response must be an object")
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    return [
        model_id
        for item in data
        if isinstance(item, dict)
        and isinstance((model_id := item.get("id")), str)
        and model_id
        and not model_id.endswith("-anthropic")
    ]


@dataclass(frozen=True)
class DatabricksClaudeCatalog:
    """Every Claude endpoint a workspace serves, plus the family picks.

    :param families: Family alias → newest routable id, e.g.
        ``{"opus": "system.ai.claude-opus-5"}``. What the launch env pins
        each Claude Code alias to.
    :param model_ids: Every Claude-family id the workspace serves, newest
        first, e.g. ``("system.ai.claude-opus-5",
        "system.ai.claude-opus-4-8")``. A superset of ``families``: an
        older generation is still servable and still routable, it just
        does not own an alias.
    """

    families: dict[str, str]
    model_ids: tuple[str, ...]


def discover_databricks_claude_catalog(
    workspace_url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
    workspace_id: str | None = None,
) -> DatabricksClaudeCatalog:
    """Discover every Claude endpoint a Databricks workspace serves.

    Both listings are consulted, because a workspace can serve the same
    endpoint under both spellings (``system.ai.claude-opus-5`` from Unity
    Catalog model services, ``databricks-claude-opus-5`` from the Anthropic AI
    Gateway) and answering with whichever listing happened to succeed makes the
    catalog nondeterministic. Duplicates collapse onto the ``system.ai.``
    spelling used by Unity Catalog model services v3.

    The gateway listing is therefore issued even when Unity Catalog already
    named Claude models — short-circuiting on the UC hit would cost one HTTP
    round trip less per launch, but UC only ever spells ids ``system.ai.``, so
    the spelling a consumer sees would depend on whether the (transiently
    failing) UC call answered.

    :param workspace_url: Workspace origin, e.g. ``"https://example.com"``.
    :param token: Workspace bearer token.
    :param transport: Optional HTTP transport used by tests.
    :param workspace_id: Optional workspace selector for a host that fronts
        many workspaces; sent as the ``X-Databricks-Org-Id`` header.
    :returns: The workspace's Claude catalog. Empty ``families`` with empty
        ``model_ids`` is authoritative: the model-services listing answered
        successfully and no Claude models are exposed.
    :raises httpx.HTTPError: When the primary listing fails and the fallback
        cannot compensate (it fails too, or exposes no Claude models).
    :raises ValueError: Same contract for malformed responses.
    """
    headers = _workspace_headers(token, workspace_id)
    primary_error: Exception | None = None
    gateway_error: Exception | None = None
    model_service_ids: list[str] = []
    gateway_ids: list[str] = []
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        try:
            model_service_ids = _list_model_service_ids(client, workspace_url, headers)
        except (httpx.HTTPError, ValueError) as exc:
            primary_error = exc
        try:
            gateway_ids = _list_anthropic_gateway_ids(client, workspace_url, headers)
        except (httpx.HTTPError, ValueError) as exc:
            gateway_error = exc

    if primary_error is not None and gateway_error is not None:
        raise gateway_error from primary_error

    merged = _prefer_system_model_spelling([*model_service_ids, *gateway_ids])
    models = _models_by_claude_family(merged, marker="claude-")
    if models:
        return DatabricksClaudeCatalog(
            families=models,
            model_ids=_all_claude_models(merged, marker="claude-"),
        )
    if primary_error is not None:
        # Neither listing named a Claude model and the authoritative one failed
        # — an empty result here is NOT authoritative (e.g. a transient UC 503
        # plus an unused legacy gateway). Surface the primary failure so callers
        # fall back to cached models instead of treating the workspace as having
        # none.
        raise primary_error
    # A successful permission-aware UC listing is authoritative even when the
    # compatibility endpoint is not enabled.
    return DatabricksClaudeCatalog(families={}, model_ids=())


def discover_databricks_claude_models(
    workspace_url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, str]:
    """Discover the live Claude family mapping for a Databricks workspace.

    .. deprecated:: 0.8.0
        Use :func:`discover_databricks_claude_catalog` and read its
        ``families``, which also carries every servable id. Removed in
        ``v0.10.0``.

    :param workspace_url: Workspace origin, e.g. ``"https://example.com"``.
    :param token: Workspace bearer token.
    :param transport: Optional HTTP transport used by tests.
    :returns: Family aliases mapped to routable model ids. An empty mapping is
        authoritative: the listing answered and no Claude models are exposed.
    :raises httpx.HTTPError: Same contract as the catalog lookup.
    :raises ValueError: Same contract as the catalog lookup.
    """
    warnings.warn(
        "discover_databricks_claude_models() is deprecated and will be removed in "
        "v0.10.0; call discover_databricks_claude_catalog() and read .families.",
        DeprecationWarning,
        stacklevel=2,
    )
    return discover_databricks_claude_catalog(
        workspace_url,
        token,
        transport=transport,
    ).families


# DATABRICKS-PATCH(codex-live-model-discovery)
def discover_databricks_codex_models(
    workspace_url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
    workspace_id: str | None = None,
) -> tuple[str, ...]:
    """Discover every codex-compatible model a Databricks workspace serves.

    Unity Catalog model services is the only listing that reports what the
    codex Responses route will serve, so ids are ``system.ai.`` by
    construction — unlike the Claude catalog above, which also has a legacy
    gateway listing to merge in. A model must advertise the codex Responses API:
    a GPT-named model such as ``gpt-oss-120b`` that serves only chat routes
    cannot run a codex turn.

    :param workspace_url: Workspace origin, e.g. ``"https://example.com"``.
    :param token: Workspace bearer token.
    :param transport: Optional HTTP transport used by tests.
    :param workspace_id: Optional workspace selector for a host that fronts
        many workspaces; sent as the ``X-Databricks-Org-Id`` header.
    :returns: Codex-servable model ids, best default first, e.g.
        ``("system.ai.gpt-5-6-sol", "system.ai.gpt-5-5")``. An empty tuple is
        authoritative: the listing answered and exposes no codex model.
    :raises httpx.HTTPError: When the listing cannot be read.
    :raises ValueError: When the listing is malformed.
    """
    from omnigent.models.model_override import is_codex_compatible_model

    headers = _workspace_headers(token, workspace_id)
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        model_ids = _list_model_service_ids(
            client, workspace_url, headers, api_type=_CODEX_RESPONSES_API_TYPE
        )
    codex_ids = [model_id for model_id in model_ids if is_codex_compatible_model(model_id)]
    return tuple(sorted(codex_ids, key=_codex_preference_rank, reverse=True))


def discover_databricks_gemini_models(
    workspace_url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
    workspace_id: str | None = None,
) -> tuple[str, ...]:
    """List model services accepted by the native Gemini gateway route."""
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        models = _list_model_service_ids(
            client,
            workspace_url,
            _workspace_headers(token, workspace_id),
            service_filter=_is_gemini_service,
        )
    return tuple(models)


def _codex_preference_rank(model_id: str) -> tuple[int, int, int, int, str]:
    """Order codex-servable ids newest generation first.

    The listing says what a workspace *can* serve, not which to start on, and a
    name sort has no opinion either (it ranks ``kimi-k3`` over every GPT).
    Versioned ``gpt``/``codex`` ids sort first, newest generation first and
    untiered ahead of a same-generation tier; then the rest by name, for
    determinism. :func:`order_by_codex_catalog` refines this with Codex's own
    ranking when its catalog is readable.

    :param model_id: A servable id, e.g. ``"system.ai.gpt-5-6-sol"``.
    :returns: A sort key; compare descending.
    """
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    bare = comparable_model_id(model_id)
    match = _GPT_VERSIONED_ID_RE.match(bare)
    if match is None:
        return (0, 0, 0, 0, bare)
    _family, major, minor, tier = match.groups()
    return (1, int(major), int(minor), 0 if tier else 1, tier or "")


def order_by_codex_catalog(
    model_ids: Sequence[str], catalog_models: Sequence[object]
) -> tuple[str, ...]:
    """Put the servable ids Codex's own catalog ranks first, in Codex's order.

    Codex starts on its lowest-``priority`` visible catalog row, so this ranks
    servable ids the way an unpinned Codex launch would. Ids the catalog does
    not carry keep their relative order after the ranked ones.

    :param model_ids: Servable ids, e.g. ``("system.ai.gpt-5-6-sol",)``.
    :param catalog_models: The ``models`` rows of ``codex debug models``, e.g.
        ``[{"slug": "gpt-6.1-sol", "priority": 1, "visibility": "list"}]``.
    :returns: *model_ids* reordered.
    """
    from omnigent.models.codex_model_vocabulary import comparable_model_id

    visible: list[tuple[float, int, str]] = []
    for index, row in enumerate(catalog_models):
        if not isinstance(row, dict) or row.get("visibility") == "hide":
            continue
        slug = row.get("slug")
        priority = row.get("priority")
        if not isinstance(slug, str) or not slug:
            continue
        rank = priority if isinstance(priority, (int, float)) else float("inf")
        visible.append((rank, index, comparable_model_id(slug)))
    codex_rank: dict[str, int] = {}
    for position, (_priority, _index, bare) in enumerate(sorted(visible)):
        codex_rank.setdefault(bare, position)
    unranked = len(codex_rank)
    return tuple(
        sorted(
            model_ids,
            key=lambda model_id: codex_rank.get(comparable_model_id(model_id), unranked),
        )
    )


def select_servable_model(requested: str, servable: Iterable[str]) -> str | None:
    """Resolve *requested* against the ids a workspace actually serves.

    Compared on the bare id with codex's dotted versions folded, so a request
    naming the legacy ``databricks-`` spelling or a codex slug resolves to the
    ``system.ai.`` id serving that same model — only the served spelling is
    routable.

    :param requested: Model id in any vocabulary, e.g.
        ``"databricks-gpt-5-6-luna"`` or ``"gpt-5.6-luna"``.
    :param servable: Ids the workspace serves, e.g. the result of
        :func:`discover_databricks_codex_models`.
    :returns: The servable id for *requested*, or ``None`` when the workspace
        serves no such model. A served id spelled exactly like *requested*
        (case-insensitively) wins over a folded alias, so an explicitly
        selected service is never swapped for a differently-spelled sibling.
        Ties below the exact match resolve in fold order — the prefix/dot
        fold first, then the catalog-leaf fold for ids a workspace lists
        under a full Unity Catalog name. The leaf tier never matches two
        differently-qualified ids against each other, so a request naming
        a service the workspace does not serve passes through for the
        caller to decline.
    """
    from omnigent.models.codex_model_vocabulary import (
        catalog_leaf_model_id,
        comparable_model_id,
        is_catalog_qualified,
    )

    wanted = comparable_model_id(requested)
    leaf = catalog_leaf_model_id(requested)
    exact = requested.strip().lower()
    requested_qualified = is_catalog_qualified(requested)
    folded: str | None = None
    leafed: str | None = None
    for model_id in servable:
        if model_id.strip().lower() == exact:
            return model_id
        if folded is None and comparable_model_id(model_id) == wanted:
            folded = model_id
        if (
            leafed is None
            and catalog_leaf_model_id(model_id) == leaf
            and not (requested_qualified and is_catalog_qualified(model_id))
        ):
            leafed = model_id
    return folded if folded is not None else leafed
