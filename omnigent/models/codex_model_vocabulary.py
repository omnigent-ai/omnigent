"""Codex's model vocabulary, and how to speak it.

Omnigent routes to servable catalog ids (``databricks-gpt-5-6-luna``), but
codex names the same model ``gpt-5.6-luna`` — the version segment is dotted
where the catalog hyphenates it. Two paths need the translation, and they need
it from opposite directions:

**Spawns** (``spawn_agent``). Codex validates ``model`` **client-side**,
against its own bundled catalog, before any request leaves the CLI. A catalog
id is rejected outright (probed live on codex 0.145.0)::

    Unknown model `databricks-gpt-5-6-luna` for spawn_agent.
    Available models: gpt-5.6-sol, gpt-5.6-terra, gpt-5.6-luna, gpt-5.5, gpt-5.2

The same validation caps the effort per model, again client-side::

    Reasoning effort `xhigh` is not supported for model `system.ai.glm-5-2`.
    Supported reasoning efforts: low, medium, high

so a session default of ``xhigh`` kills a GLM spawn unless the spawn's own
``reasoning_effort`` is clamped alongside its model. Models outside codex's
bundled catalog (GLM) have no slug until the session's codex-home extends the
catalog — see :data:`EXTENDED_CATALOG_MODELS`. :func:`codex_spawn_model`
returns ``None`` for anything else, and the caller falls open rather than
sending a value the CLI drops.

**Turns** (``thread/setModel`` on a live thread). Here codex is its own
vocabulary authority: the live ``model/list`` response IS the mapping, so
:func:`codex_reachable_model_slug` hardcodes no model id. Extended-catalog
rows (``system.ai.glm-5-2``) are listed under the catalog spelling, so they
translate to themselves; a workspace whose model services live in a Unity
Catalog schema other than system.ai lists the same model under its full
three-part name (``<catalog>.<schema>.<id>``), which matches through the
catalog-leaf fold (:func:`catalog_leaf_model_id`).

An id no row matches is not reachable from this pane, and the function returns
``None`` rather than the id: the routing decision comes from a server-side
gateway map that can name a model this pane's gateway does not actually serve,
and switching onto one of those is a silent drop at the next turn. Declining
the switch keeps the pane on a model it can run and puts the reason where
someone can read it — the same posture the claude side takes when a routed
model has no spelling its picker accepts.

Stdlib-only so hook subprocesses can import it on the spawn/routing paths.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any, TypeVar

#: Catalog prefixes stripped before comparing ids. Same list as
#: :data:`omnigent.models.claude_model_vocabulary._CATALOG_PREFIXES`, and equal to
#: :data:`omnigent.server.smart_routing.MODEL_ID_PREFIXES` (both asserted by
#: ``tests/test_codex_model_vocabulary.py``); duplicated because this module
#: stays stdlib-only for hook subprocesses, which also means it cannot honour
#: a deployment's ``routing.model_prefix`` override.
#: The prefix a gateway model ROUTE carries, as opposed to a serving
#: endpoint's ``databricks-``; the extended catalog's ids are spelled with it.
_MODEL_ROUTE_PREFIX = "system.ai."
_CATALOG_PREFIXES: tuple[str, ...] = ("databricks-", _MODEL_ROUTE_PREFIX)

#: One leading segment of a Unity Catalog three-part name: catalog and schema
#: identifiers are plain (letters, digits, underscore — no hyphen, no dot), so
#: codex's own slugs (``gpt-5.6-luna``) and vendor ids (``openai/gpt-4o``)
#: never qualify. Catalog/schema segments are plain identifiers; model leaves
#: retain punctuation.
_CATALOG_SCHEMA_SEGMENT_RE = re.compile(r"[a-z0-9_]+")


def _split_catalog_schema_prefix(bare: str) -> tuple[str | None, str]:
    """Split a bare id's leading ``<catalog>.<schema>.`` off, when it has both.

    A workspace whose model services live in a Unity Catalog schema other
    than system.ai lists the same model under its full three-part name, so
    ``my_catalog.default.glm-5-3`` and ``system.ai.glm-5-3`` name one model.
    Only two plain identifier segments qualify: anything else (a codex slug,
    a two-segment id, a segment with a hyphen) is returned unsplit.

    :param bare: A lower-cased id with the catalog prefix already stripped.
    :returns: ``("<catalog>.<schema>", model_id)`` when both leading segments
        are plain identifiers, else ``(None, bare)``.
    """
    catalog, dot, rest = bare.partition(".")
    if not dot or _CATALOG_SCHEMA_SEGMENT_RE.fullmatch(catalog) is None:
        return None, bare
    schema, dot, model_id = rest.partition(".")
    if not dot or _CATALOG_SCHEMA_SEGMENT_RE.fullmatch(schema) is None or not model_id:
        return None, bare
    return f"{catalog}.{schema}", model_id


def _strip_catalog_schema_prefix(bare: str) -> str:
    """Drop a leading ``<catalog>.<schema>.`` from a bare model id."""
    return _split_catalog_schema_prefix(bare)[1]


#: A bare gpt id, split into family, major, optional minor, and optional
#: tier — ``gpt-5-6-luna`` → ``("gpt", "5", "6", "luna")``. Codex dots the
#: version only when there is a minor, and keeps the tier hyphenated, so an
#: arm whose tier hangs off a major alone carries no dot at all.
_GPT_ID_RE = re.compile(r"^(gpt|codex)-(\d+)(?:-(\d+))?(?:-([a-z0-9]+))?$")

#: Models the gateway serves that codex's bundled catalog does not carry, so
#: omnigent adds them to the session's own catalog (``model_catalog_json``)
#: to make them spawnable. Bare id → the exact slug the entry is written
#: under, which is also the id the gateway serves the model as.
_GLM_ARM = "glm-5-2"
EXTENDED_CATALOG_MODELS: dict[str, str] = {_GLM_ARM: f"{_MODEL_ROUTE_PREFIX}{_GLM_ARM}"}
# MLflow reports this arm as text-only. Codex otherwise clones the GPT image
# capability into its extended catalog and lets view_image poison the next turn.
EXTENDED_MODEL_INPUT_MODALITIES: dict[str, tuple[str, ...]] = {_GLM_ARM: ("text",)}

#: Efforts each extended model's catalog entry declares. Codex refuses any
#: other value for that model, so this is both the entry's ladder and the
#: clamp the spawn hook applies. Cheapest-safe fallback first.
EXTENDED_MODEL_EFFORTS: dict[str, tuple[str, ...]] = {_GLM_ARM: ("low", "medium", "high")}

#: Effort an extended model falls back to when the session asks for one its
#: ladder bars. Must agree with
#: :data:`omnigent.util.reasoning_effort._MODEL_EFFORT_FALLBACK` (asserted by
#: ``test_codex_effort_clamp_matches_the_runtime_clamp``).
EXTENDED_MODEL_DEFAULT_EFFORT: dict[str, str] = {_GLM_ARM: "medium"}


def bare_model_id(model: str) -> str:
    """Strip a catalog prefix and fold case, keeping codex's punctuation.

    :param model: Any model id, e.g. ``"databricks-gpt-5-6-luna"``.
    :returns: The bare id, e.g. ``"gpt-5-6-luna"``. A codex slug keeps its
        dotted version (``"gpt-5.6-luna"``); use :func:`comparable_model_id`
        to fold the two spellings together. A Unity Catalog three-part name
        keeps its catalog and schema; use :func:`catalog_leaf_model_id` to
        fold those onto the same leaf as the route spelling.
    """
    bare = model.strip().lower().removesuffix("[1m]")
    for prefix in _CATALOG_PREFIXES:
        if bare.startswith(prefix):
            return bare[len(prefix) :]
    return bare


def comparable_model_id(model: str) -> str:
    """Fold a model id to the spelling codex ids compare in.

    Comparison only, never a value to send anywhere: codex writes version
    numbers with dots (``gpt-5.6-luna``) where the catalog writes dashes
    (``databricks-gpt-5-6-luna``), and the prefix/case folding is the shared
    catalog rule.

    :param model: Any model id, catalog or codex spelling.
    :returns: The comparable bare id, e.g. ``"gpt-5-6-luna"``.
    """
    return bare_model_id(model).replace(".", "-")


def catalog_leaf_model_id(model: str) -> str:
    """Fold a model id onto its leaf, for catalog-qualified spellings.

    :func:`comparable_model_id`'s fold plus a leading ``<catalog>.<schema>.``
    strip, so a workspace that lists a model under its full Unity Catalog
    name compares onto the same leaf as the route spelling
    (``my_catalog.default.glm-5-3`` and ``system.ai.glm-5-3`` both fold to
    ``glm-5-3``). A list-selection key only, never a value to send anywhere:
    the identity helpers stay prefix-only so spawn translation, launch pins
    and history checks never conflate two differently-qualified services.

    :param model: Any model id, catalog or codex spelling.
    :returns: The comparable leaf id, e.g. ``"glm-5-3"``.
    """
    return _strip_catalog_schema_prefix(bare_model_id(model)).replace(".", "-")


def is_catalog_qualified(model: str) -> bool:
    """Whether *model* carries its own ``<catalog>.<schema>.`` qualification.

    The system route and the ``databricks-`` endpoint prefix are deployment
    spellings of a model, not the service's own qualification, so they do
    not count. Two differently-qualified ids name different services even
    when their leaves match, so the row selectors' leaf tier never matches
    one against the other.

    :param model: Any model id, catalog or codex spelling.
    :returns: ``True`` for ``"my_catalog.default.glm-5-3"``, ``False`` for
        ``"system.ai.glm-5-3"`` and ``"glm-5-3"``.
    """
    return _split_catalog_schema_prefix(bare_model_id(model))[0] is not None


def codex_spawn_model(model: str) -> str | None:
    """Translate a servable model id into codex's ``spawn_agent`` slug.

    :param model: Servable catalog id, e.g. ``"databricks-gpt-5-6-luna"``.
    :returns: The slug codex's spawn tool accepts, e.g.
        ``"gpt-5.6-luna"``, or ``"gpt-6-tier"`` for an arm with no minor;
        ``None`` when the id has no slug in codex's catalog (Kimi), so the
        caller can fall open instead of sending a value the CLI rejects.
    """
    bare = comparable_model_id(model)
    extended = EXTENDED_CATALOG_MODELS.get(bare)
    if extended is not None:
        return extended
    match = _GPT_ID_RE.match(bare)
    if match is None:
        return None
    family, major, minor, tier = match.groups()
    slug = f"{family}-{major}.{minor}" if minor else f"{family}-{major}"
    return f"{slug}-{tier}" if tier else slug


def clamp_spawn_effort(effort: str | None, model: str | None) -> str | None:
    """Coerce a spawn's ``reasoning_effort`` to one *model* accepts.

    Codex validates the pairing client-side, so an effort outside the
    model's ladder fails the spawn rather than degrading it. A model with no
    declared ladder keeps whatever the caller asked for.

    :param effort: The spawn's requested effort, or ``None`` when it named
        none (codex then applies the model's catalog default, which is
        already inside the ladder — nothing to clamp).
    :param model: The spawn's model, after translation.
    :returns: The effort to send, or ``None`` to leave it unset.
    """
    if effort is None or model is None:
        return effort
    bare = comparable_model_id(model)
    supported = EXTENDED_MODEL_EFFORTS.get(bare)
    if supported is None or effort in supported:
        return effort
    return EXTENDED_MODEL_DEFAULT_EFFORT.get(bare, effort)


_T = TypeVar("_T")


def select_model_row(
    model: str,
    candidates: Iterable[tuple[Iterable[str], _T]],
) -> _T | None:
    """Pick the listed row that names *model*, in three preference tiers.

    An exact (case-insensitive) spelling match outranks every folded alias,
    so a request naming one of two listed spellings of the same model
    selects the row it named, whichever order the list carries. Below that,
    the prefix/dot fold (:func:`comparable_model_id`) outranks the
    catalog-leaf fold (:func:`catalog_leaf_model_id`), so a same-service
    alias beats a different-catalog leaf match. Qualification is decided
    per row, from every spelling that row is known by: a request that is
    itself catalog-qualified leaf-matches only rows none of whose
    spellings is qualified, so a row whose alias column names a different
    custom service never stands in for the bare leaf, and a request naming
    a service the list does not carry selects nothing rather than another
    catalog's row. A leaf shared by rows under two or more different
    qualifications names no single service, so it also selects nothing;
    one leaf row, or several sharing one qualification, still match.

    :param model: The requested id, in any spelling.
    :param candidates: ``(spellings, result)`` pairs, one per listed row:
        *spellings* are the ids that row is known by (non-string and blank
        spellings are skipped), and *result* is what the caller receives
        when that row is selected.
    :returns: The selected row's *result* — the first exact match, else the
        first comparable match, else the first unambiguous leaf match — or
        ``None`` when no row names the model in any tier (an empty list
        included), or *model* is not a non-blank string.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    exact = model.strip().lower()
    target = comparable_model_id(model)
    leaf = catalog_leaf_model_id(model)
    qualified = is_catalog_qualified(model)
    folded: _T | None = None
    leafed: _T | None = None
    leaf_qualifications: frozenset[str] | None = None
    leaf_ambiguous = False
    for spellings, result in candidates:
        row_spellings = [s for s in spellings if isinstance(s, str) and s.strip()]
        # A row counts as qualified when ANY of its spellings is: the bare
        # alias a mixed row carries does not un-qualify the custom service
        # its other spelling names.
        row_qualifications = frozenset(
            qualification
            for qualification in (
                _split_catalog_schema_prefix(bare_model_id(spelling))[0]
                for spelling in row_spellings
            )
            if qualification is not None
        )
        for spelling in row_spellings:
            if spelling.strip().lower() == exact:
                return result
            if folded is None and comparable_model_id(spelling) == target:
                folded = result
            if catalog_leaf_model_id(spelling) == leaf and not (qualified and row_qualifications):
                if leafed is None:
                    leafed = result
                    leaf_qualifications = row_qualifications
                elif row_qualifications != leaf_qualifications:
                    # Rows under different catalog qualifications share the
                    # leaf, so the request names no single one of them.
                    leaf_ambiguous = True
    if folded is not None:
        return folded
    return None if leaf_ambiguous else leafed


def codex_reachable_model_slug(
    model: str,
    options: Iterable[Mapping[str, Any]],  # type: ignore[explicit-any]  # raw model/list rows
) -> str | None:
    """Translate a routed model id into the ``model/list`` row that serves it.

    Doubles as the reachability check for a routed switch: the live catalog is
    the only authority on what this pane can be moved onto, so "no row names
    it" is the answer, not a reason to send the id anyway.

    :param model: Model id from a routing decision, e.g.
        ``"databricks-gpt-5-6-luna"``.
    :param options: Raw ``model/list`` rows, e.g.
        ``[{"id": "gpt-5.6-luna", "model": "gpt-5.6-luna"}]``.
    :returns: The selected row's ``id`` (:func:`select_model_row`), or
        ``None`` when no row names the same model.
    """

    def _rows() -> Iterator[tuple[Iterator[str], str]]:
        for option in options:
            if not isinstance(option, Mapping):
                continue
            slug = option.get("id")
            if not isinstance(slug, str) or not slug.strip():
                continue
            # ``model`` is the servable id behind the row when codex reports one
            # separately from its own slug; matching either side keeps the
            # translation working whichever spelling the deployment lists.
            spellings = (s for s in (slug, option.get("model")) if isinstance(s, str))
            yield spellings, slug.strip()

    return select_model_row(model, _rows())
