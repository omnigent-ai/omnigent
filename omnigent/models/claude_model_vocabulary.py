"""Claude Code's model vocabulary, and how to speak it.

Omnigent routes to servable catalog ids (``databricks-claude-sonnet-5``),
but two Claude Code surfaces accept only the family *aliases*:

* the ``Agent`` / ``Task`` tool's ``model`` parameter — a closed enum
  (``sonnet``, ``opus``, ``haiku``, ``fable``), so a catalog id fails
  schema validation and the spawn dies before it starts;
* the ``/model`` slash command — an alias, the custom slot's exact id, or
  any id the session's own picker lists resolves offline with no
  validation; ANY other value, catalog id or canonical vendor id alike, is
  accepted only if a live one-token request to the configured endpoint
  succeeds, so it depends on the gateway answering mid-turn and fails as a
  network error otherwise.

A gateway that manages the picker names its rows by the id it serves
(``system.ai.glm-5-3``), family or not, and no alias spells those — so a
session's picker values are part of its vocabulary alongside the pinning.

Claude Code resolves each alias to a concrete id via the workspace's
``ANTHROPIC_DEFAULT_*_MODEL`` env (set by omnigent's launch config), so
inverting that mapping is exact — and only exact: a family segment alone
is not enough, because a workspace serving two generations of a family
pins the alias to the newer one, and speaking the alias would run a model
nobody routed to. Both surfaces fail OPEN on an id with no accepted
spelling: skip the switch rather than send something the CLI drops.

``--model`` at launch is a different contract: it takes any string
verbatim, so a session STARTS on an exact id without needing a pin.

Stdlib-only so hook subprocesses can import it on the spawn path.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from typing import Any

#: Family aliases both surfaces accept, longest-lived family first.
CLAUDE_MODEL_ALIASES: tuple[str, ...] = ("fable", "opus", "sonnet", "haiku")

#: Alias → env var Claude Code reads to pin that alias to one model id.
ALIAS_MODEL_ENV_VARS: dict[str, str] = {
    "fable": "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
}

#: Extra picker slot pinned to one exact id. ``/model`` accepts that id
#: offline, compared BYTE-EXACTLY (case included) against this value — so
#: translation returns the env's own spelling, never the caller's. The
#: Agent tool's enum has no such slot, so only ``/model`` uses it.
CUSTOM_MODEL_OPTION_ENV_VAR = "ANTHROPIC_CUSTOM_MODEL_OPTION"

#: Display name Claude Code labels the custom slot's ``/model`` picker row
#: with, e.g. ``"Sonnet 5"``. Cosmetic — the slot's id is what ``/model``
#: takes — so it is not part of the vocabulary below.
CUSTOM_MODEL_OPTION_NAME_ENV_VAR = "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME"

#: BACK-COMPAT. Omnigent's picker-row id for the custom slot. Named for the
#: model the slot first carried (Sonnet 5, which had no family alias of its
#: own), but a Smart Routing launch pins ITS model there, so the id does not
#: describe the contents — read the slot, never this name. Sessions persist
#: it as a model override, so retiring it needs a migration; slated for
#: removal in 0.10.0 along with the row, once the ``sonnet`` pin is Sonnet 5.
LEGACY_CUSTOM_SLOT_ROW_ID = "sonnet_5"

#: BACK-COMPAT. Spellings the pre-0.10 substring test read as "this is the
#: custom slot's model", kept because :func:`normalized_model_id` does not
#: fold a vendor-prefixed ``anthropic/claude-sonnet-5`` onto the catalog id
#: the slot holds. Consulted only after an exact match misses; retired with
#: :data:`LEGACY_CUSTOM_SLOT_ROW_ID` in 0.10.0.
LEGACY_CUSTOM_SLOT_SPELLINGS: tuple[str, ...] = ("sonnet-5", "sonnet_5")

#: Launch-env keys that define this session's model vocabulary.
MODEL_VOCABULARY_ENV_VARS: tuple[str, ...] = (
    *ALIAS_MODEL_ENV_VARS.values(),
    CUSTOM_MODEL_OPTION_ENV_VAR,
)

#: Catalog prefixes stripped before comparing ids. Must equal
#: :data:`omnigent.server.smart_routing.MODEL_ID_PREFIXES` (asserted by
#: ``test_catalog_prefixes_match_the_routing_defaults``); duplicated because
#: this module stays stdlib-only for hook subprocesses, which also means it
#: cannot honour a deployment's ``routing.model_prefix`` override.
_CATALOG_PREFIXES: tuple[str, ...] = ("databricks-", "system.ai.")

#: The vendor prefix every canonical Claude id starts with. Gateways spell
#: their own ids around this core, so it is what maps a served id back to the
#: canonical spelling Claude Code emits (see :func:`canonical_claude_id`).
_CANONICAL_ID_PREFIX = "claude-"
_SEGMENT_RE = re.compile(r"[^a-z0-9]+")


def prefix_folded_model_id(model: str) -> str:
    """Lower-case a model id and strip its catalog prefix, keeping ``[1m]``.

    The mechanical ``databricks-`` / ``system.ai.`` prefixes and case never
    distinguish models, but the ``[1m]`` marker does (a 1M-context request on
    the same model), so it survives this fold.

    :param model: Any model id or alias, e.g. ``"system.ai.claude-opus-4-8[1m]"``.
    :returns: The prefix-folded id, e.g. ``"claude-opus-4-8[1m]"``.
    """
    bare = model.strip().lower()
    for prefix in _CATALOG_PREFIXES:
        if bare.startswith(prefix):
            return bare[len(prefix) :]
    return bare


def qualified_claude_namesake(model: str, rows: Iterable[Mapping[str, Any]]) -> str | None:
    """The launch spelling of the one listed entry that is *model* in another namespace.

    A three-part name (``catalog.schema.model``) is the same model as any other
    three-part name with the same last segment, so a saved pick can name a model
    the catalog lists under a different namespace. The launch value is the
    matched spelling itself, as :func:`claude_catalog_launch_spelling` returns
    for an exactly listed row: the wire ``model`` when it matches (it is what
    ``--model`` takes), otherwise the picker ``id``. A ``[1m]`` picker id that
    matches a bare wire model therefore keeps its marker only when the pick
    spelled it, and a bare pick never takes a ``[1m]`` id.

    ``[1m]`` and suffixes such as ``-with-guardrails`` are part of the last
    segment, so they never match a different variant. ``None`` when the pick
    is not three-part, is itself listed, or matches zero or several rows.

    Only ``system.ai`` maps to another namespace, and only in one direction at
    a time: a ``system.ai.<model>`` pick may map to a listed ``<cat>.<sch>.<model>``,
    and a ``<cat>.<sch>.<model>`` pick may map only to a listed
    ``system.ai.<model>``. Two non-``system.ai`` namespaces never map, because a
    workspace can register its own service under a reused name. Only candidates
    in that direction count toward the uniqueness check.

    :param model: A saved pick, e.g. ``"system.ai.claude-haiku-5-5"``.
    :param rows: Catalog rows, e.g. ``[{"id": "haiku", "model": "cat.sch.claude-haiku-5-5"}]``.
    :returns: The namesake's launch spelling, or ``None``.
    """
    pick_parts = model.split(".")
    if len(pick_parts) != 3 or not all(part.strip() for part in pick_parts):
        return None
    match: str | None = None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        values = (row.get("id"), row.get("model"))
        if model in values:
            return None
        # Wire model first: when both spellings match, ``--model`` takes the wire id.
        matched = [
            value
            for value in (row.get("model"), row.get("id"))
            if _is_eligible_namesake(value, model)
        ]
        if not matched:
            continue
        if match is not None:
            return None
        match = str(matched[0]).strip()
    return match


def _is_eligible_namesake(value: object, model: str) -> bool:
    """Whether *value* is a namesake of the three-part *model* in the allowed direction.

    The same last segment is required, and exactly one of the two names must sit
    in the ``system.ai`` namespace (see :func:`qualified_claude_namesake`).
    """
    if not isinstance(value, str):
        return False
    parts = value.split(".")
    model_parts = model.split(".")
    if len(parts) != 3 or not all(part.strip() for part in parts) or parts[2] != model_parts[2]:
        return False
    value_is_system = parts[:2] == _SYSTEM_AI_NAMESPACE
    pick_is_system = model_parts[:2] == _SYSTEM_AI_NAMESPACE
    return value_is_system != pick_is_system


_SYSTEM_AI_NAMESPACE = ["system", "ai"]


def normalized_model_id(model: str) -> str:
    """Lower-case a model id, dropping catalog prefix and ``[1m]`` suffix.

    :param model: Any model id or alias.
    :returns: The comparable bare id, e.g. ``"claude-sonnet-5"``.
    """
    return prefix_folded_model_id(model).removesuffix("[1m]")


#: Claude Code's client-side 1M-window marker: it reads 1M only when the model
#: id carries this suffix (otherwise capping at 200K) and strips it before requests.
LONG_CONTEXT_MARKER = "[1m]"

#: Lowest version of each long-context family that Claude Code serves at 1M,
#: tracking its baked-in catalog: Sonnet opts in at 4.0, Opus at 4.6.
_MIN_LONG_CONTEXT_VERSION: dict[str, tuple[int, ...]] = {
    "sonnet": (4,),
    "opus": (4, 6),
}


def _supports_long_context(canonical: str) -> bool:
    """Whether a canonical Claude id names a model Claude Code serves at 1M.

    1M capability is per-model, not per-generation: Sonnet 3.7 and Opus 4.5 cap
    at 200K while a later sibling serves 1M. Marking a 200K-only id ``[1m]``
    would size the session past the model and overflow mid-session, so each
    family opts in only from its own minimum version.
    """
    segments = _SEGMENT_RE.split(canonical)
    for family, minimum in _MIN_LONG_CONTEXT_VERSION.items():
        if family not in segments:
            continue
        # Collect the leading run of version digits, treating a 4+-digit run
        # (a date like ``-20250514``) or a non-numeric vendor suffix (``-v1:0``)
        # as the boundary — neither is a Claude version component.
        version: list[int] = []
        for segment in segments:
            if segment.isdigit() and len(segment) < 4:
                version.append(int(segment))
            elif version:
                break
        return tuple(version) >= minimum
    return False


def model_id_with_1m_marker(model_id: str) -> str:
    """Add the ``[1m]`` window marker to a 1M-capable Opus/Sonnet id, else return it unchanged.

    Everything else passes through unchanged: non-Claude ids, bare family
    aliases, Haiku and other families, 200K-only Opus/Sonnet versions (Opus
    through 4.5, Sonnet through 3.7), and already-marked ids.
    """
    spelled = model_id.strip()
    canonical = canonical_claude_id(spelled)
    if (
        canonical is None
        or spelled.lower().endswith(LONG_CONTEXT_MARKER)
        or spelled.partition(":")[0].lower().endswith(LONG_CONTEXT_MARKER)
        or not _supports_long_context(canonical)
    ):
        return spelled
    # Append to the stripped id so the marker sits flush against it; Claude
    # Code strips the marker before requesting, and a stray space would leave
    # the gateway a trailing-space model name it cannot route.
    return f"{spelled}{LONG_CONTEXT_MARKER}"


def alias_pins(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Read the session's alias → model-id pinning.

    :param env: Environment mapping. ``None`` reads :data:`os.environ`.
    :returns: Alias → pinned model id, for the aliases that are pinned.
    """
    environ = os.environ if env is None else env
    pins: dict[str, str] = {}
    for alias, env_var in ALIAS_MODEL_ENV_VARS.items():
        pinned = environ.get(env_var, "").strip()
        if pinned:
            pins[alias] = pinned
    return pins


def model_vocabulary_env(options: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Rebuild a session's model vocabulary from its picker rows.

    The native model picker's rows ARE the launch env's pinning read back
    out: a row keyed by a family alias is that alias's pin, and any other
    row occupies the single custom slot. This lets a process that never
    saw the terminal's env (the server) ask
    :func:`claude_model_command_arg` the same question the executor will.

    Rows that only restate their own key (a direct Claude login's curated
    ``opus`` / ``sonnet`` rows) pin nothing — Claude resolves those
    itself — so they are skipped rather than read as a pin onto an alias.

    :param options: Picker rows, e.g.
        ``[{"id": "opus", "model": "databricks-claude-opus-5"}]``.
    :returns: A vocabulary env mapping, e.g.
        ``{"ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-5"}``.
        Empty when the rows pin no concrete model ids.
    """
    env: dict[str, str] = {}
    for option in options:
        if not isinstance(option, Mapping):
            continue
        row_id = option.get("id")
        model = option.get("model")
        if not isinstance(model, str) or not model.strip():
            continue
        if model.strip().lower() in CLAUDE_MODEL_ALIASES or model == row_id:
            continue
        key = ALIAS_MODEL_ENV_VARS.get(row_id if isinstance(row_id, str) else "")
        if key is None:
            key = CUSTOM_MODEL_OPTION_ENV_VAR
        env.setdefault(key, model.strip())
    return env


def picker_command_values(options: Iterable[Mapping[str, Any]]) -> list[str]:
    """Read the ``/model`` spellings a session's picker rows accept verbatim.

    A picker row's id IS the value the CLI's own picker sets, so the rows
    are this session's vocabulary read back out — including the ids a
    gateway-managed picker lists for models of no Claude family, which no
    alias and no pin spells.

    :param options: Picker rows, e.g. ``[{"id": "system.ai.glm-5-3"}]``.
    :returns: The row ids in picker order, deduplicated, without the
        picker's own ``default`` choice (a launch with no model, not an
        id).
    """
    values: list[str] = []
    for option in options:
        if not isinstance(option, Mapping):
            continue
        value = option.get("id")
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if value.lower() == "default" or value in values:
            continue
        values.append(value)
    return values


def picker_value_for_model(model: str, values: Iterable[str]) -> str | None:
    """Which of a session's picker values spells *model*.

    Prefix-folded first, so a ``[1m]`` row and its plain sibling stay
    distinct models; only then marker-blind, so a routed id spelled
    without the marker still finds the row that serves it.

    :param model: Model id from a routing decision or a picker pick.
    :param values: The session's picker values (:func:`picker_command_values`).
    :returns: The picker's own spelling, or ``None`` when no row spells it.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    candidates = [value for value in values if isinstance(value, str) and value.strip()]
    folded = prefix_folded_model_id(model)
    for value in candidates:
        if prefix_folded_model_id(value) == folded:
            return value
    normalized = normalized_model_id(model)
    for value in candidates:
        if normalized_model_id(value) == normalized:
            return value
    return None


def claude_model_alias(
    model: str,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Translate a servable model id into Claude's alias vocabulary.

    An exact hit on the pinning is authoritative. The id's own family
    segment names the alias only when NOTHING is pinned at all (a direct
    Anthropic login, where the alias resolves to the vendor's own model
    of that family). Once this session pins aliases, a family segment is
    not enough: an unpinned alias resolves to a canonical vendor id the
    gateway rejects, and a MISMATCHED pin is worse — the alias resolves
    to the pinned id, so the pane runs a model nobody routed to while
    the record claims the routed one (workspace serving both
    ``claude-opus-4-8`` and ``claude-opus-5``, ``opus`` pinned to the
    latter, ``claude-opus-4-8`` routed).

    :param model: Model id from a routing decision, or an alias already.
    :param env: Environment mapping holding the alias pinning. ``None``
        reads :data:`os.environ` — a hook subprocess inherits the CLI's.
    :returns: An accepted alias, or ``None`` when the id maps to nothing
        Claude would accept; callers must then leave the model alone.
    """
    if not isinstance(model, str) or not model.strip():
        return None
    candidate = model.strip().lower()
    if candidate in CLAUDE_MODEL_ALIASES:
        return candidate
    # Bracket variants of the family aliases (``sonnet[1m]``) are settable
    # aliases in their own right — the harness enumerates them in /model's
    # usage line and resolves the marker itself (the family pin plus the
    # marker on a pinned env). Stepping one down to its family would
    # silently drop the marker; refusing it blocks a switch the pane accepts.
    base, bracket, marker = candidate.partition("[")
    if bracket and marker.endswith("]") and base in CLAUDE_MODEL_ALIASES:
        return candidate
    pins = alias_pins(env)
    normalized = normalized_model_id(model)
    for alias, pinned in pins.items():
        if normalized_model_id(pinned) == normalized:
            return alias
    if pins:
        # Every pinned alias was compared exactly above, so reaching here
        # means the routed id is not what any alias resolves to.
        return None
    segments = set(_SEGMENT_RE.split(normalized))
    for alias in CLAUDE_MODEL_ALIASES:
        if alias in segments:
            return alias
    return None


def claude_model_command_arg(
    model: str,
    env: Mapping[str, str] | None = None,
    *,
    picker_values: Iterable[str] = (),
) -> str | None:
    """Translate a model id into a ``/model`` argument.

    The session's own picker values come first — they are the CLI's
    enumeration of what ``/model`` takes, and the only vocabulary that
    spells a managed model of no Claude family. Otherwise the alias
    vocabulary of :func:`claude_model_alias`, plus the extra picker slot:
    ``/model`` takes that exact id, so a routed model pinned there is
    applied precisely instead of stepping down to its family alias.

    :param model: Model id from a routing decision, or an alias already.
    :param env: Environment mapping holding the session's pinning.
        ``None`` reads :data:`os.environ`.
    :param picker_values: This session's picker values, when known, e.g.
        ``("system.ai.claude-opus-4-8[1m]", "system.ai.glm-5-3")``.
    :returns: The ``/model`` argument, or ``None`` when the id maps to
        nothing the command accepts (the caller must skip the switch —
        an unaccepted value silently keeps the current model).
    """
    if not isinstance(model, str) or not model.strip():
        return None
    picked = picker_value_for_model(model, picker_values)
    if picked is not None:
        return picked
    environ = os.environ if env is None else env
    custom = environ.get(CUSTOM_MODEL_OPTION_ENV_VAR, "").strip()
    if custom and normalized_model_id(custom) == normalized_model_id(model):
        return custom
    candidate = model.strip()
    if not alias_pins(env) and candidate.lower().startswith("claude-"):
        # A full Anthropic model id names an EXACT generation, and ``/model``
        # on an unpinned (canonical-endpoint) session accepts full ids
        # verbatim — the same spelling the harness's own enumeration
        # resolves. Stepping down to the family alias here would switch to
        # claude's CURRENT generation of that family instead (picking
        # "Opus 4.8 (1M context)" used to type ``/model opus`` and land on
        # Opus 5).
        return candidate
    return claude_model_alias(model, env)


def _model_version_key(model: str) -> tuple[tuple[int, str | int], ...]:
    """Order model ids naturally by their numeric segments (``4-8`` < ``5``)."""
    return tuple(
        (1, int(part)) if part.isdigit() else (0, part)
        for part in re.split(r"(\d+)", normalized_model_id(model))
        if part
    )


def served_alias_pins(model_ids: Iterable[str]) -> dict[str, str]:
    """Map each family alias to the newest served id of that family.

    A gateway that serves Claude under its own ids (``databricks-claude-opus-4-8``,
    ``anthropic/claude-opus-4-8``) leaves Claude Code's alias vocabulary
    unpinned, and an unpinned alias resolves to a canonical vendor id the
    gateway rejects. Every alias surface — the refusal-fallback, ``/model``,
    ``Agent``-tool spawns — then fails ``model_not_found``. This picks, per
    family, the id the gateway actually serves so the launch env can pin it.

    :param model_ids: The ids a gateway's model listing reports.
    :returns: Alias → served id, e.g. ``{"opus": "databricks-claude-opus-4-8"}``,
        for the families the listing serves. Ids of no Claude family are
        ignored.
    """
    pins: dict[str, str] = {}
    for model_id in model_ids:
        alias = claude_model_alias(model_id, env={})
        if alias not in ALIAS_MODEL_ENV_VARS:
            continue
        if alias not in pins or _model_version_key(model_id) > _model_version_key(pins[alias]):
            pins[alias] = model_id
    return pins


def canonical_claude_id(model_id: str) -> str | None:
    """The canonical vendor spelling a gateway's id wraps.

    Every canonical Claude id starts at :data:`_CANONICAL_ID_PREFIX`, and a
    gateway spells its own ids around that core. Claude Code canonicalizes the
    same way — by finding that substring — so this is also how a served id maps
    back to the spelling the CLI emits for it.

    :param model_id: A served id, e.g. ``"databricks-claude-opus-4-8"``.
    :returns: The canonical id (``"claude-opus-4-8"``), or ``None`` when
        *model_id* spells no Claude model (``"databricks-gpt-5-6"``).
    """
    comparable = model_id.strip().lower()
    index = comparable.rfind(_CANONICAL_ID_PREFIX)
    return comparable[index:] if index != -1 else None


def served_canonical_overrides(model_ids: Iterable[str]) -> dict[str, str]:
    """Map each canonical Claude id to the gateway's spelling of it.

    Claude Code names some models itself instead of through a family alias: its
    refusal-fallback re-issues a safeguard-flagged turn on a canonical id read
    from a route table internal to the CLI. A gateway that serves Claude under
    its own ids rejects that spelling with ``model_not_found``, so the flagged
    turn dies. Claude Code's ``modelOverrides`` setting exists for exactly this
    — it rewrites a canonical id to the provider's spelling on the way out.

    Deriving the map from the gateway's own listing keeps model ids out of
    Omnigent entirely: whichever model the CLI's table names, and whichever
    generation it moves to next, the rewrite covers it as long as the gateway
    serves that model.

    :param model_ids: The ids a gateway's model listing reports.
    :returns: Canonical id → served id, e.g.
        ``{"claude-opus-4-8": "databricks-claude-opus-4-8"}``, for served ids
        that spell a Claude model differently from its canonical form. Empty
        when the gateway already serves canonical spellings (nothing to
        rewrite) or serves no Claude model. When two served ids share a
        canonical form the first in the listing wins.
    """
    overrides: dict[str, str] = {}
    for model_id in model_ids:
        served = model_id.strip()
        canonical = canonical_claude_id(served)
        if canonical is None or canonical == served:
            continue
        overrides.setdefault(canonical, served)
    return overrides
