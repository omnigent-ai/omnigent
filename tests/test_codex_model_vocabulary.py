from __future__ import annotations

import pytest

from omnigent.models.claude_model_vocabulary import _CATALOG_PREFIXES as _CLAUDE_PREFIXES
from omnigent.models.codex_model_vocabulary import (
    _CATALOG_PREFIXES,
    EXTENDED_CATALOG_MODELS,
    EXTENDED_MODEL_DEFAULT_EFFORT,
    EXTENDED_MODEL_EFFORTS,
    bare_model_id,
    clamp_spawn_effort,
    codex_reachable_model_slug,
    codex_spawn_model,
    comparable_model_id,
)
from omnigent.util.reasoning_effort import clamp_effort_for_model

# A live ``model/list`` response from a databricks-gateway codex session:
# codex spells versions with dots, and the extended-catalog row keeps its
# catalog spelling because that IS codex's id for it.
_CATALOG: list[dict[str, object]] = [
    {"id": "gpt-5.6-sol", "model": "gpt-5.6-sol", "isDefault": True},
    {"id": "gpt-5.6-luna", "model": "gpt-5.6-luna"},
    {"id": "system.ai.glm-5-2", "model": "system.ai.glm-5-2"},
    {"id": "gpt-5.5", "model": "gpt-5.5"},
]


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        # Codex dots the version segment and keeps the tier hyphenated.
        ("databricks-gpt-5-6-luna", "gpt-5.6-luna"),
        ("databricks-gpt-5-6-sol", "gpt-5.6-sol"),
        ("databricks-gpt-5-6-terra", "gpt-5.6-terra"),
        ("databricks-gpt-5-5", "gpt-5.5"),
        ("databricks-gpt-5-2", "gpt-5.2"),
        # Already a slug, so translating is a no-op.
        ("gpt-5.6-luna", "gpt-5.6-luna"),
        # A tier hung off a major alone has no minor to dot, so its slug
        # keeps every segment hyphenated. The id is a shape placeholder,
        # not a shipped arm.
        ("system.ai.gpt-6-nova", "gpt-6-nova"),
        ("databricks-gpt-6-nova", "gpt-6-nova"),
        ("gpt-6-nova", "gpt-6-nova"),
        # A numeric second segment is still the minor version, not a tier.
        ("system.ai.gpt-6-1", "gpt-6.1"),
        # GLM is spawnable only under the id the gateway serves it as, which
        # is the slug omnigent writes into the session's catalog.
        ("databricks-glm-5-2", "system.ai.glm-5-2"),
        ("system.ai.glm-5-2", "system.ai.glm-5-2"),
        ("glm-5-2", "system.ai.glm-5-2"),
        # No slug at all: the caller falls open rather than sending a value
        # codex rejects client-side. A custom-catalog service is one of
        # these: translation declines, so a launch pin keeps the exact
        # spelling the profile resolved instead of rewriting it onto the
        # route.
        ("databricks-claude-sonnet-5", None),
        ("databricks-kimi-k2-6", None),
        ("my_catalog.default.glm-5-2", None),
        ("", None),
    ],
)
def test_codex_spawn_model_speaks_the_spawn_tools_vocabulary(
    model: str,
    expected: str | None,
) -> None:
    assert codex_spawn_model(model) == expected


@pytest.mark.parametrize(
    ("effort", "model", "expected"),
    [
        # Codex refuses xhigh/max for glm, so a session default coerces down.
        ("xhigh", "system.ai.glm-5-2", "medium"),
        ("max", "system.ai.glm-5-2", "medium"),
        # Inside the ladder: the caller's pick is kept.
        ("high", "system.ai.glm-5-2", "high"),
        ("low", "system.ai.glm-5-2", "low"),
        # A model with no declared ladder is not second-guessed.
        ("xhigh", "gpt-5.6-luna", "xhigh"),
        # Nothing to clamp.
        (None, "system.ai.glm-5-2", None),
        ("xhigh", None, "xhigh"),
    ],
)
def test_clamp_spawn_effort_keeps_the_pairing_servable(
    effort: str | None,
    model: str | None,
    expected: str | None,
) -> None:
    assert clamp_spawn_effort(effort, model) == expected


def test_codex_effort_clamp_matches_the_runtime_clamp() -> None:
    # The hook's stdlib-only copy must agree with the runtime's clamp, or a
    # spawn and a turn on the same model would disagree about the effort.
    for model in EXTENDED_CATALOG_MODELS.values():
        for effort in ("low", "medium", "high", "xhigh", "max"):
            assert clamp_spawn_effort(effort, model) == clamp_effort_for_model(effort, model)


def test_every_extended_model_declares_a_ladder_and_a_fallback() -> None:
    # A model added to codex's catalog without both is one codex will refuse
    # at some effort with nothing to coerce to.
    for bare in EXTENDED_CATALOG_MODELS:
        assert EXTENDED_MODEL_EFFORTS.get(bare)
        fallback = EXTENDED_MODEL_DEFAULT_EFFORT.get(bare)
        assert fallback in EXTENDED_MODEL_EFFORTS[bare]


def test_comparable_model_id_folds_prefix_dots_and_case() -> None:
    assert comparable_model_id("databricks-gpt-5-6-luna") == "gpt-5-6-luna"
    assert comparable_model_id("gpt-5.6-luna") == "gpt-5-6-luna"
    assert comparable_model_id("system.ai.glm-5-2") == "glm-5-2"
    assert comparable_model_id("Databricks-GPT-5-6-Sol[1M]") == "gpt-5-6-sol"
    # The identity fold stops at the catalog prefix, never at a schema:
    # spawn translation, launch pins and history checks read these helpers,
    # so two differently-qualified services never compare equal through
    # them — only the row selectors fold onto the leaf.
    assert bare_model_id("my_catalog.default.glm-5-3") == "my_catalog.default.glm-5-3"
    assert comparable_model_id("alpha.models.glm-5-3") != comparable_model_id(
        "beta.default.glm-5-3"
    )
    assert comparable_model_id("my_catalog.default.glm-5-2") != comparable_model_id("glm-5-2")


def test_catalog_id_translates_to_the_codex_slug() -> None:
    assert codex_reachable_model_slug("databricks-gpt-5-6-luna", _CATALOG) == "gpt-5.6-luna"
    assert codex_reachable_model_slug("databricks-gpt-5-6-sol", _CATALOG) == "gpt-5.6-sol"
    assert codex_reachable_model_slug("databricks-gpt-5-5", _CATALOG) == "gpt-5.5"


def test_a_codex_slug_translates_to_itself() -> None:
    assert codex_reachable_model_slug("gpt-5.6-luna", _CATALOG) == "gpt-5.6-luna"


def test_an_extended_catalog_id_is_already_the_slug() -> None:
    """glm is listed under its catalog spelling, so it must survive intact."""
    assert codex_reachable_model_slug("system.ai.glm-5-2", _CATALOG) == "system.ai.glm-5-2"
    assert codex_reachable_model_slug("glm-5-2", _CATALOG) == "system.ai.glm-5-2"


def test_selection_prefers_exact_then_comparable_then_leaf() -> None:
    """A pick spelled like a listed row selects that row, whichever fold competes.

    An exact (case-insensitive) match — on either of a row's spellings —
    outranks every folded alias, and the prefix/dot fold outranks the
    catalog-leaf fold. A pick naming one of two listed services selects it,
    whichever order the rows carry.
    """
    # An exact match wins over an earlier row with the SAME folded key, so
    # only the exact tier can tell these apart.
    same_key: list[dict[str, object]] = [
        {"id": "databricks-glm-5-3", "model": "databricks-glm-5-3"},
        {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3"},
    ]
    assert codex_reachable_model_slug("SYSTEM.AI.GLM-5-3", same_key) == "system.ai.glm-5-3"
    # ... including through a row's secondary ``model`` spelling, which
    # competes with other rows' ids: the request names row A's servable id,
    # not row B's bare id that folds onto the same leaf.
    secondary: list[dict[str, object]] = [
        {"id": "x-route", "model": "system.ai.glm-5-3"},
        {"id": "glm-5-3", "model": "glm-5-3"},
    ]
    assert codex_reachable_model_slug("SYSTEM.AI.GLM-5-3", secondary) == "x-route"
    # ... and over an earlier folded alias of the same model listed under a
    # full Unity Catalog name, whichever order the rows carry.
    rows: list[dict[str, object]] = [
        {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3"},
        {"id": "my_catalog.default.glm-5-3", "model": "my_catalog.default.glm-5-3"},
    ]
    assert codex_reachable_model_slug("my_catalog.default.glm-5-3", rows) == (
        "my_catalog.default.glm-5-3"
    )
    assert codex_reachable_model_slug("my_catalog.default.glm-5-3", reversed(rows)) == (
        "my_catalog.default.glm-5-3"
    )
    assert codex_reachable_model_slug("system.ai.glm-5-3", reversed(rows)) == "system.ai.glm-5-3"
    # Fold order: the prefix/dot fold outranks the catalog-leaf fold, so a
    # same-service alias beats a different-catalog leaf match listed first.
    alias_first: list[dict[str, object]] = [
        {"id": "beta.default.glm-5-3", "model": "beta.default.glm-5-3"},
        {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3"},
    ]
    assert codex_reachable_model_slug("databricks-glm-5-3", alias_first) == "system.ai.glm-5-3"
    # A pick naming one of two listed services selects it exactly, whichever
    # order the rows carry.
    schemas: list[dict[str, object]] = [
        {"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"},
        {"id": "beta.default.glm-5-3", "model": "beta.default.glm-5-3"},
    ]
    assert codex_reachable_model_slug("beta.default.glm-5-3", schemas) == "beta.default.glm-5-3"
    assert codex_reachable_model_slug("beta.default.glm-5-3", reversed(schemas)) == (
        "beta.default.glm-5-3"
    )


def test_a_leaf_fallback_matches_every_spelling_of_one_service() -> None:
    """A pick the deployment itself spells folds onto the row listing that leaf.

    Route, endpoint, and bare spellings resolve onto a custom-qualified
    row; several rows sharing one qualification — including one known only
    through a secondary ``model`` spelling — still match; and a qualified
    pick folds onto a row whose spellings are all unqualified.
    """
    only_alpha = [{"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"}]
    for pick in ("SYSTEM.AI.GLM-5-3", "databricks-glm-5-3", "glm-5-3"):
        assert codex_reachable_model_slug(pick, only_alpha) == "alpha.models.glm-5-3"
    same_qualification: list[dict[str, object]] = [
        {"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"},
        {"id": "x-route", "model": "alpha.models.glm-5-3"},
    ]
    assert codex_reachable_model_slug("system.ai.glm-5-3", same_qualification) == (
        "alpha.models.glm-5-3"
    )
    # The reverse direction: a qualified pick folds onto a row whose
    # spellings are all unqualified.
    unqualified_only: list[dict[str, object]] = [{"id": "glm-5-3", "model": "databricks-glm-5-3"}]
    assert codex_reachable_model_slug("beta.default.glm-5-3", unqualified_only) == "glm-5-3"


def test_selection_refuses_conflating_differently_qualified_services() -> None:
    """The leaf tier never stands one custom service in for another.

    A pick naming an unlisted custom service declines, a leaf shared by two
    different catalog qualifications names no single service, a bare alias
    does not un-qualify a row whose other spelling names a different
    custom service, and a two-segment id names no schema-qualified service.
    """
    only_alpha = [{"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"}]
    assert codex_reachable_model_slug("beta.default.glm-5-3", only_alpha) is None
    # A leaf shared by two different catalog qualifications names no single
    # service, so a pick spelled by neither declines, whichever row comes
    # first.
    schemas: list[dict[str, object]] = [
        {"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"},
        {"id": "beta.default.glm-5-3", "model": "beta.default.glm-5-3"},
    ]
    assert codex_reachable_model_slug("system.ai.glm-5-3", schemas) is None
    assert codex_reachable_model_slug("system.ai.glm-5-3", reversed(schemas)) is None
    # Qualification is decided per row: a bare alias spelling does not
    # un-qualify a row whose other spelling names a different custom
    # service, so a qualified pick matches neither arrangement of it.
    mixed_alias_rows: list[list[dict[str, object]]] = [
        [{"id": "glm-5-3", "model": "alpha.models.glm-5-3"}],
        [{"id": "alpha.models.glm-5-3", "model": "glm-5-3"}],
    ]
    for alias_row in mixed_alias_rows:
        assert codex_reachable_model_slug("beta.default.glm-5-3", alias_row) is None
    # Two segments name no schema-qualified service, so nothing strips.
    assert codex_reachable_model_slug("my_catalog.glm-5-3", only_alpha) is None


def test_an_id_no_row_names_is_not_reachable() -> None:
    """A pick outside the live catalog is a decline, not a switch to attempt."""
    assert codex_reachable_model_slug("databricks-claude-opus-5", _CATALOG) is None
    # An empty catalog names nothing, so nothing is reachable through it.
    assert codex_reachable_model_slug("databricks-gpt-5-6-luna", []) is None
    assert codex_reachable_model_slug("", _CATALOG) is None


def test_a_row_naming_a_separate_servable_id_matches_on_either_side() -> None:
    options = [{"id": "gpt-5.5", "model": "databricks-gpt-5-5"}]

    assert codex_reachable_model_slug("databricks-gpt-5-5", options) == "gpt-5.5"
    assert codex_reachable_model_slug("gpt-5.5", options) == "gpt-5.5"


def test_malformed_rows_are_skipped() -> None:
    options: list[object] = ["nonsense", {"model": "gpt-5.6-luna"}, {"id": "  "}]

    assert codex_reachable_model_slug("databricks-gpt-5-6-luna", options) is None  # type: ignore[arg-type]


def test_catalog_prefixes_match_the_claude_vocabulary() -> None:
    # Both hook-side vocabularies strip the same prefixes; a drift would make
    # one harness resolve an id the other cannot.
    assert _CATALOG_PREFIXES == _CLAUDE_PREFIXES


def test_catalog_prefixes_match_the_routing_defaults() -> None:
    """This module duplicates the prefix list to stay stdlib-only; keep it equal."""
    from omnigent.server.smart_routing import MODEL_ID_PREFIXES

    assert _CATALOG_PREFIXES == MODEL_ID_PREFIXES
