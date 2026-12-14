from __future__ import annotations

import pytest

from omnigent.models.claude_model_vocabulary import _CATALOG_PREFIXES as _CLAUDE_PREFIXES
from omnigent.models.codex_model_vocabulary import (
    _CATALOG_PREFIXES,
    EXTENDED_CATALOG_MODELS,
    EXTENDED_MODEL_DEFAULT_EFFORT,
    EXTENDED_MODEL_EFFORTS,
    bare_model_id,
    catalog_leaf_model_id,
    clamp_spawn_effort,
    codex_reachable_model_slug,
    codex_spawn_model,
    comparable_model_id,
    is_catalog_qualified,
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
        # codex rejects client-side.
        ("databricks-claude-sonnet-5", None),
        ("databricks-kimi-k2-6", None),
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


def test_identity_helpers_keep_qualified_services_distinct() -> None:
    """The identity fold stops at the catalog prefix, never at a schema.

    Spawn translation, launch pins and history checks read these helpers, so
    two differently-qualified services must never compare equal through
    them — only the row selectors fold onto the leaf.
    """
    assert bare_model_id("my_catalog.default.glm-5-3") == "my_catalog.default.glm-5-3"
    assert comparable_model_id("alpha.models.glm-5-3") != comparable_model_id(
        "beta.default.glm-5-3"
    )
    assert comparable_model_id("my_catalog.default.glm-5-2") != comparable_model_id("glm-5-2")


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        # A workspace whose model services live in a Unity Catalog schema
        # other than system.ai lists the model under its full three-part
        # name; the leaf key folds catalog and schema away like system.ai,
        # and the upper-case input carries the case fold in the same pass.
        ("MAIN.DEFAULT.GLM-5-3", "glm-5-3"),
        # Codex's own slugs keep their dotted version folded the way the
        # comparable fold does: leading segments carry a hyphen, so they are
        # never catalog/schema identifiers.
        ("gpt-5.6-luna", "gpt-5-6-luna"),
        # Two segments name no schema-qualified model, so nothing strips
        # beyond the dot fold itself.
        ("my_catalog.glm-5-3", "my_catalog-glm-5-3"),
    ],
)
def test_catalog_leaf_model_id_folds_a_catalog_schema_prefix(model: str, expected: str) -> None:
    assert catalog_leaf_model_id(model) == expected


def test_catalog_leaf_key_compares_all_spellings_of_one_service() -> None:
    """Either spelling of the same served model resolves onto the other."""
    for spellings in (
        ("system.ai.glm-5-3", "my_catalog.default.glm-5-3", "glm-5-3"),
        ("databricks-gpt-5-6-luna", "gpt-5.6-luna", "my_catalog.models.gpt-5-6-luna"),
    ):
        folded = {catalog_leaf_model_id(spelling) for spelling in spellings}
        assert len(folded) == 1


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


# A workspace whose model services live in a Unity Catalog schema other than
# system.ai: model/list spells every model with its full three-part name.
_UNITY_CATALOG: list[dict[str, object]] = [
    {"id": "my_catalog.default.glm-5-3", "model": "my_catalog.default.glm-5-3"},
    {"id": "my_catalog.default.kimi-k3", "model": "my_catalog.default.kimi-k3"},
]


def test_a_three_part_row_matches_a_pick_in_route_spelling() -> None:
    """The row's own slug is what launches; only the pick's spelling varies."""
    assert codex_reachable_model_slug("system.ai.glm-5-3", _UNITY_CATALOG) == (
        "my_catalog.default.glm-5-3"
    )
    assert codex_reachable_model_slug("databricks-glm-5-3", _UNITY_CATALOG) == (
        "my_catalog.default.glm-5-3"
    )
    assert codex_reachable_model_slug("glm-5-3", _UNITY_CATALOG) == ("my_catalog.default.glm-5-3")
    assert codex_reachable_model_slug("my_catalog.default.glm-5-3", _UNITY_CATALOG) == (
        "my_catalog.default.glm-5-3"
    )


def test_an_exact_row_wins_over_an_earlier_folded_alias() -> None:
    """A pick spelled like a listed row selects that row, not a sibling alias.

    One model can be listed under two spellings (its route and a full Unity
    Catalog name); the pick names the service it wants, and the folded match
    must not hand back the other row just because it comes first.
    """
    rows: list[dict[str, object]] = [
        {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3"},
        {"id": "my_catalog.default.glm-5-3", "model": "my_catalog.default.glm-5-3"},
    ]
    assert codex_reachable_model_slug("my_catalog.default.glm-5-3", rows) == (
        "my_catalog.default.glm-5-3"
    )
    # Row order must not change which service the pick names.
    assert codex_reachable_model_slug("my_catalog.default.glm-5-3", reversed(rows)) == (
        "my_catalog.default.glm-5-3"
    )
    assert codex_reachable_model_slug("system.ai.glm-5-3", reversed(rows)) == "system.ai.glm-5-3"
    # Two custom schemas sharing a leaf id stay distinct services.
    schemas: list[dict[str, object]] = [
        {"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"},
        {"id": "beta.default.glm-5-3", "model": "beta.default.glm-5-3"},
    ]
    assert codex_reachable_model_slug("beta.default.glm-5-3", schemas) == "beta.default.glm-5-3"
    assert codex_reachable_model_slug("beta.default.glm-5-3", reversed(schemas)) == (
        "beta.default.glm-5-3"
    )


def test_a_comparable_alias_beats_an_earlier_leaf_match() -> None:
    """Fold order: prefix/dot matches outrank catalog-leaf matches."""
    rows = [
        {"id": "beta.default.glm-5-3", "model": "beta.default.glm-5-3"},
        {"id": "system.ai.glm-5-3", "model": "system.ai.glm-5-3"},
    ]
    assert codex_reachable_model_slug("databricks-glm-5-3", rows) == "system.ai.glm-5-3"


def test_is_catalog_qualified_distinguishes_deployment_spellings() -> None:
    """Only a service's own ``<catalog>.<schema>.`` counts as qualification."""
    assert is_catalog_qualified("my_catalog.default.glm-5-3")
    assert is_catalog_qualified("MAIN.DEFAULT.GLM-5-3")
    # The route and endpoint prefixes are deployment spellings, not services.
    assert not is_catalog_qualified("system.ai.glm-5-3")
    assert not is_catalog_qualified("databricks-glm-5-3")
    assert not is_catalog_qualified("glm-5-3")
    # Two segments name no schema-qualified service.
    assert not is_catalog_qualified("my_catalog.glm-5-3")


def test_a_leaf_match_never_crosses_custom_catalogs() -> None:
    """A pick naming an unlisted custom service declines, not substitutes.

    Two differently-qualified ids sharing a leaf are distinct services, so
    the leaf tier must not hand one back for the other.
    """
    only_alpha = [{"id": "alpha.models.glm-5-3", "model": "alpha.models.glm-5-3"}]
    assert codex_reachable_model_slug("beta.default.glm-5-3", only_alpha) is None
    # A pick the deployment itself spells (route, endpoint, or bare) still
    # folds onto the custom-qualified row listing the same leaf.
    for pick in ("system.ai.glm-5-3", "databricks-glm-5-3", "glm-5-3"):
        assert codex_reachable_model_slug(pick, only_alpha) == "alpha.models.glm-5-3"


def test_an_id_no_row_names_is_not_reachable() -> None:
    """A pick outside the live catalog is a decline, not a switch to attempt."""
    assert codex_reachable_model_slug("databricks-claude-opus-5", _CATALOG) is None
    # A custom catalog's near-family miss stays a decline, not a loose match
    # onto the leaf it shares a family with.
    assert codex_reachable_model_slug("system.ai.kimi-k3-1-pro", _UNITY_CATALOG) is None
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
