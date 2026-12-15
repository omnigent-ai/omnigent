from __future__ import annotations

import pytest

from omnigent.models.claude_model_vocabulary import _CATALOG_PREFIXES as _CLAUDE_PREFIXES
from omnigent.models.codex_model_vocabulary import (
    _CATALOG_PREFIXES,
    EXTENDED_CATALOG_MODELS,
    EXTENDED_MODEL_DEFAULT_EFFORT,
    EXTENDED_MODEL_EFFORTS,
    clamp_spawn_effort,
    codex_reachable_model_slug,
    codex_spawn_model,
    comparable_model_id,
    qualified_codex_namesake,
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


def test_qualified_namesake_is_not_a_routing_alias() -> None:
    pick = "system.ai.gpt-6-1-sol"
    slug = "my_catalog.my_schema.gpt-6-1-sol"
    rows = [{"id": slug, "model": slug}]
    assert qualified_codex_namesake(pick, rows) == slug
    assert qualified_codex_namesake("system.ai.gpt-6-2-sol", rows) is None
    assert (
        qualified_codex_namesake(pick, [*rows, {"id": "other_catalog.other_schema.gpt-6-1-sol"}])
        is None
    )
    assert codex_reachable_model_slug(pick, rows) is None


def test_qualified_namesake_maps_only_across_system_ai() -> None:
    custom_pick = "my_catalog.my_schema.gpt-6-1-sol"
    system_rows = [{"id": "system.ai.gpt-6-1-sol"}]
    other_rows = [{"id": "other_catalog.other_schema.gpt-6-1-sol"}]
    # A system pick maps to a listed custom namespace, and a custom pick to system.ai.
    assert qualified_codex_namesake("system.ai.gpt-6-1-sol", other_rows) == other_rows[0]["id"]
    assert qualified_codex_namesake(custom_pick, system_rows) == system_rows[0]["id"]
    # Two custom namespaces never map, even though the leaf matches.
    assert qualified_codex_namesake(custom_pick, other_rows) is None
    assert codex_reachable_model_slug("system.ai.gpt-6-1-sol", other_rows) is None
    # A custom pick ignores another custom namesake when system.ai is listed.
    assert (
        qualified_codex_namesake(custom_pick, [*system_rows, *other_rows])
        == (system_rows[0]["id"])
    )
    # Two custom namesakes make a system pick ambiguous.
    custom_rows = [{"id": "my_catalog.my_schema.gpt-6-1-sol"}, *other_rows]
    assert qualified_codex_namesake("system.ai.gpt-6-1-sol", custom_rows) is None
    # A listed pick is never remapped.
    assert qualified_codex_namesake("system.ai.gpt-6-1-sol", [*system_rows, *other_rows]) is None
    assert qualified_codex_namesake(custom_pick, [*system_rows, {"id": custom_pick}]) is None
    assert (
        qualified_codex_namesake("system.ai.gpt-6-2-sol", [{"id": "system.ai.gpt-6-2-sol"}])
        is None
    )


@pytest.mark.parametrize("pick", ["gpt-6-1-sol", "a..gpt-6-1-sol", "a. .gpt-6-1-sol"])
def test_qualified_namesake_rejects_nonqualified_picks(pick: str) -> None:
    assert qualified_codex_namesake(pick, [{"id": "system.ai.gpt-6-1-sol"}]) is None


def test_qualified_namesake_returns_row_id_for_a_matching_model_field() -> None:
    pick = "system.ai.gpt-6-1-sol"
    rows = [{"id": " custom ", "model": "my_catalog.my_schema.gpt-6-1-sol"}]
    assert qualified_codex_namesake(pick, rows) == "custom"
    assert codex_reachable_model_slug(pick, rows) is None
    custom_pick = "my_catalog.my_schema.gpt-6-1-sol"
    assert qualified_codex_namesake(custom_pick, [{"id": " custom ", "model": pick}]) == "custom"
    assert (
        qualified_codex_namesake(custom_pick, [{"id": "other_catalog.other_schema.gpt-6-1-sol"}])
        is None
    )
    assert qualified_codex_namesake(pick, [{"model": rows[0]["model"]}]) is None
    assert qualified_codex_namesake(pick, [{"id": "my_catalog..gpt-6-1-sol"}]) is None
    assert qualified_codex_namesake(pick, [{"id": ".my_schema.gpt-6-1-sol"}]) is None
    assert (
        qualified_codex_namesake(
            pick, [*rows, {"model": "other_catalog.other_schema.gpt-6-1-sol"}]
        )
        is None
    )
