"""Omnigent compatibility surface — bundled for surgical removal.

🚨 **TECH DEBT — REMOVE WHEN OMNIGENT COMPAT WORKSTREAM ENDS.**
This entire module exists *only* to support the Omnigent
integration (see ``designs/OMNIGENT_INTEGRATION.md``). It
consolidates every omnigent-specific addition that would otherwise
be scattered across ``validator.py``, ``spec/__init__.py``, and
``runtime/workflow.py``.

When Omnigent is consolidated (phase 6 of the integration design),
deleting Omnigent support means:

1. Delete this file.
2. Remove the few lines in ``validator.py``,
   ``spec/__init__.py``, and ``runtime/workflow.py`` that import
   from it (each has a single import + a single call site —
   grep for ``_omnigent_compat`` to find them).
3. Delete ``omnigent/spec/omnigent.py`` (the bidirectional
   translator).
4. The Omnigent executor module is already gone (it held an
   experimental executor ABC that has since been removed), so
   there is nothing left to delete here.
5. Remove ``ExecutorSpec.config`` from
   ``omnigent/spec/types.py`` (the only field that couldn't
   move here because Python dataclasses don't support
   externally-added fields).

That's it. No grep-the-codebase exercise; the surface is
intentionally tiny.

**Do NOT** treat this module as a general-purpose extension point
for new executor types. Add concrete typed fields and dedicated
validator branches instead.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import yaml

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.harness_plugins import (
    accepted_harnesses,
    missing_install_packages,
    valid_harnesses,
)
from omnigent.harness_plugins import (
    harness_aliases as registry_harness_aliases,
)
from omnigent.util import yaml_load

if TYPE_CHECKING:
    from omnigent.spec.types import AgentSpec
    from omnigent.spec.validator import ValidationResult


# ── Constants ──────────────────────────────────────────────────


# Value placed in :attr:`AgentSpec.executor.type` so the runtime
# selects ``OmnigentExecutor``. Single source of truth — every
# omnigent-aware site imports from here, no string duplication.
OMNIGENT_EXECUTOR_TYPE = "omnigent"


# Harness identifiers accepted by ``executor.config.harness`` when
# ``executor.type == "omnigent"``. Matches the set of internal-loop
# harnesses ``OmnigentExecutor`` wraps. ``databricks`` is
# intentionally excluded — omnigent has a native databricks
# adapter, so an omnigent+databricks
# pairing is a spec misconfiguration. See
# designs/OMNIGENT_INTEGRATION.md §1.
#
# ``open-responses`` is the OpenAI Responses-API harness that
# ``omnigent.inner.open_responses_sdk.OpenResponsesExecutor``
# implements; the executor_factory resolves it when the YAML
# declares ``harness: open-responses``, so the adapter must
# accept it too. It was missing from the initial allowlist, which
# made ``examples/terminal_workers.yaml``
# fail at spec-load with a "must be one of [...], got
# 'open-responses'" error.
#
# ``opencode-native`` is the native OpenCode server bridge (runner-owned
# ``opencode serve`` + SSE forwarder); its ``opencode`` / ``native-opencode``
# spellings are accepted aliases below.
OMNIGENT_HARNESSES = frozenset(
    {
        "antigravity",
        "antigravity-native",
        "claude-native",
        "claude-sdk",
        "codex",
        "codex-native",
        "copilot",
        "cursor",
        "kimi",
        "kimi-native",
        "cursor-native",
        "kiro-native",
        "goose",
        "goose-native",
        "hermes",
        "hermes-native",
        "openai-agents",
        "open-responses",
        "opencode-native",
        "pi",
        "pi-native",
        "qwen",
        "qwen-native",
    },
)
# User-facing aliases accepted in specs and normalized before runtime dispatch.
OMNIGENT_HARNESS_ALIASES = frozenset(
    {
        "claude",
        "native-kiro",
        "native-pi",
        "native-antigravity",
        "native-goose",
        "openai-agents-sdk",
        "agy",
        "google-antigravity",
        "kimi-code",
        "qwen-code",
        "opencode",
        "native-opencode",
        "native-hermes",
        "github-copilot",
        "native-kimi",
    }
)
_OMNIGENT_ACCEPTED_HARNESSES = OMNIGENT_HARNESSES | OMNIGENT_HARNESS_ALIASES

# Dynamic registry overlay. The literals above remain as readable documentation
# for the built-in set, while the exported constants reflect installed
# community harness plugins.
OMNIGENT_HARNESSES = valid_harnesses()
OMNIGENT_HARNESS_ALIASES = frozenset(registry_harness_aliases())
_OMNIGENT_ACCEPTED_HARNESSES = accepted_harnesses()


# Top-level YAML keys that identify an omnigent single-file
# agent spec. ``name`` is always required. The system-prompt key
# may be either ``prompt:`` (legacy omnigent) or
# ``instructions:`` (cross-format alias added to match native AP
# YAML). At least one must be present so the agent has a system
# prompt; YAMLs with neither still fail loud at translation time
# (the resulting agent would have no instructions, which is
# nearly always a typo).
_OMNIGENT_NAME_KEY = "name"
_OMNIGENT_SYSTEM_PROMPT_KEYS = frozenset({"prompt", "instructions"})
_OMNIGENT_DISCRIMINATOR_KEY = "spec_version"


# ── Validator: omnigent executor branch ──────────────────────


def validate_omnigent_executor(
    spec: AgentSpec,
    result: ValidationResult,
) -> None:
    """
    Validate fields for ``executor.type: omnigent``.

    The omnigent executor wraps an omnigent harness subprocess.
    ``executor.config.harness`` is optional — when absent, the
    omnigent factory selects a default. When set, it must be one
    of :data:`OMNIGENT_HARNESSES`. ``executor.config.profile`` is
    always optional and names a Databricks credential profile when
    the harness routes through Databricks.

    The omnigent harness manages its own context window, so
    ``compaction`` is invalid.

    :param spec: The agent spec to check.
    :param result: Accumulator for any validation errors found.
    """
    if spec.compaction is not None:
        result.add(
            "compaction",
            f"not supported when executor.type is {OMNIGENT_EXECUTOR_TYPE!r}"
            " — harness manages context internally",
        )
    harness = spec.executor.config.get("harness")
    if "context_files" in spec.executor.config:
        if not isinstance(spec.executor.config["context_files"], bool):
            result.add("executor.config.context_files", "must be a boolean")
        if harness not in ("pi", "pi-native"):
            result.add(
                "executor.config.context_files", "only supported with harness 'pi' or 'pi-native'"
            )
    allowed_harnesses = spec.executor.config.get("allowed_harnesses", [])
    if not isinstance(allowed_harnesses, list) or not all(
        isinstance(entry, str) for entry in allowed_harnesses
    ):
        result.add("executor.config.allowed_harnesses", "must be a list of harness names")
    if not isinstance(spec.executor.config.get("inherit_parent_harness", False), bool):
        result.add("executor.config.inherit_parent_harness", "must be a boolean")
    if "system_prompt_mode" in spec.executor.config:
        if spec.executor.config["system_prompt_mode"] not in ("append", "replace"):
            result.add("executor.config.system_prompt_mode", "must be 'append' or 'replace'")
        if harness not in ("pi", "pi-native"):
            result.add(
                "executor.config.system_prompt_mode",
                "only supported with harness 'pi' or 'pi-native'",
            )
        elif (
            harness == "pi-native"
            and spec.executor.config["system_prompt_mode"] == "replace"
            and not (spec.instructions or "").strip()
        ):
            result.add(
                "instructions",
                "pi-native system_prompt_mode='replace' requires non-empty authored instructions",
            )
    if not harness:
        result.add(
            "executor.config.harness",
            f"required when executor.type is {OMNIGENT_EXECUTOR_TYPE!r} — "
            f"must be one of {sorted(_OMNIGENT_ACCEPTED_HARNESSES)}",
        )
    elif canonicalize_harness(harness) not in OMNIGENT_HARNESSES:
        package = missing_install_packages().get(harness) or missing_install_packages().get(
            canonicalize_harness(harness) or harness
        )
        install_hint = f"; install `{package}` to add this harness" if package else ""
        result.add(
            "executor.config.harness",
            f"must be one of {sorted(_OMNIGENT_ACCEPTED_HARNESSES)}, got {harness!r}"
            f"{install_hint}",
        )


# ── YAML detection + loading ───────────────────────────────────


def is_omnigent_yaml(path: Path) -> bool:
    """
    Return ``True`` if *path* is an omnigent single-file YAML spec.

    Detection rule (from OMNIGENT_INTEGRATION design):

    - The file extension is ``.yaml`` or ``.yml``.
    - The top-level YAML document is a mapping.
    - The mapping has both ``name`` AND ``prompt`` keys.
    - The mapping does NOT have a ``spec_version`` key (which would
      identify an omnigent spec).

    Malformed YAML or non-mapping root documents return ``False`` —
    the caller (``load``) then takes its existing path and raises an
    informative error downstream.

    :param path: Path to a file on disk, already known to exist.
    :returns: ``True`` when *path* is an omnigent YAML per the rule
        above, ``False`` otherwise.
    """
    if path.suffix.lower() not in {".yaml", ".yml"}:
        return False
    try:
        raw = yaml_load.load(path.read_text())
    except yaml.YAMLError:
        return False
    if not isinstance(raw, dict):
        return False
    if _OMNIGENT_DISCRIMINATOR_KEY in raw:
        return False
    if _OMNIGENT_NAME_KEY not in raw:
        return False
    # At least one system-prompt key must be present.
    return bool(_OMNIGENT_SYSTEM_PROMPT_KEYS.intersection(raw.keys()))


def diagnose_yaml_rejection(path: Path) -> str:
    """
    Explain why *path* failed :func:`is_omnigent_yaml`.

    Used by ``omnigent.spec.load`` to produce an actionable error
    message when a ``.yaml`` / ``.yml`` file is passed in but
    doesn't satisfy the omnigent-YAML detection rule. Without
    this, ``load`` falls through to the tarball-extraction branch
    and emits ``"dest is required when loading from a tarball"`` —
    technically correct (the path isn't a known YAML shape and
    isn't a directory) but useless to the user, who edited a YAML
    file and wants to know what's wrong with it.

    The return value is a single-line human-readable diagnosis
    suitable for embedding in an :class:`OmnigentError` message.

    :param path: A file path that already failed
        :func:`is_omnigent_yaml`. Caller is responsible for
        ensuring ``path.exists()`` and ``path.is_file()``.
    :returns: A short diagnostic string explaining the rejection,
        e.g. ``"missing required key 'prompt'"``,
        ``"top-level YAML must be a mapping (got list)"``, or
        ``"YAML parse error at line 3"``.
    """
    if path.suffix.lower() not in {".yaml", ".yml"}:
        return f"file extension is {path.suffix!r}, expected '.yaml' or '.yml'"
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:
        # Strip trailing whitespace so the message stays one line —
        # PyYAML embeds the source location in its error string,
        # which is exactly what the user needs to fix the typo.
        return f"YAML parse error: {exc!s}".replace("\n", " ").rstrip()
    if raw is None:
        return "file is empty (or contains only YAML comments / null)"
    if not isinstance(raw, dict):
        return (
            f"top-level YAML must be a mapping (got "
            f"{type(raw).__name__}); expected keys 'name' and 'prompt'"
        )
    if _OMNIGENT_DISCRIMINATOR_KEY in raw:
        return (
            "file declares 'spec_version' which marks it as an omnigent "
            "spec — omnigent specs must live in a directory with a "
            "'config.yaml' (and any bundled assets), not as a single "
            "YAML file. Either remove 'spec_version' (to use the "
            "omnigent single-file format) or move the YAML into a "
            "bundle directory named 'config.yaml'."
        )
    if _OMNIGENT_NAME_KEY not in raw:
        return "missing required key 'name'. An omnigent YAML must declare a top-level 'name'."
    if not _OMNIGENT_SYSTEM_PROMPT_KEYS.intersection(raw.keys()):
        return (
            "missing system-prompt key. An omnigent YAML must declare "
            "either 'prompt:' (inline text) or 'instructions:' (path to "
            "a sibling file or inline text) at the top level."
        )
    # Should be unreachable: if all checks pass, ``is_omnigent_yaml``
    # would have returned True. Guard against a future divergence
    # between the two functions.
    return "unknown reason — file passes all known checks (likely an internal bug)"


def load_omnigent_yaml(
    path: Path,
    *,
    expand_env: bool = True,
    enforce_handler_allowlist: bool = False,
    prune_invalid_sub_agents: bool = False,
) -> AgentSpec:
    """
    Load an omnigent YAML and translate it to an
    :class:`AgentSpec`.

    Pipeline: ``omnigent.loader.load_agent_def(path)`` →
    :func:`omnigent.spec.omnigent.agent_def_to_agent_spec` →
    :func:`omnigent.spec.validator.validate`. Validation failure
    raises :class:`OmnigentError` so the caller sees the specific
    field that doesn't translate (per the fail-loud discipline).

    :param path: Path to an omnigent YAML file. Caller has
        already verified via :func:`is_omnigent_yaml`.
    :param expand_env: Whether to expand executor auth environment
        references. Must be ``False`` for tenant-supplied bundles.
    :param enforce_handler_allowlist: Forwarded to
        :func:`omnigent.inner.loader.load_agent_def` — when ``True``,
        unregistered ``type: function`` policy handlers are rejected
        before the loader resolves/calls them (bundle-upload
        guard). See :func:`omnigent.spec.load`.
    :param prune_invalid_sub_agents: When ``True``, sub-agents that
        fail validation are dropped (and their ``tools.agents``
        references removed) instead of failing the whole load, with a
        WARNING logged per drop. The root agent must still validate.
        See :func:`omnigent.spec.load` for the full rationale — this
        is the execution-path backwards-compatibility guard.
    :returns: A validated :class:`AgentSpec` with
        ``executor.type == OMNIGENT_EXECUTOR_TYPE``.
    :raises OmnigentError: If the synthesized spec fails
        validation (e.g. policy translation gap), or if the
        ``omnigent`` package is not installed in the current
        Python environment.
    """
    try:
        from omnigent.inner.loader import load_agent_def
    except ImportError as exc:
        # Agent-plane can be pip-installed without the omnigent
        # source alongside (the repo layout has them as siblings,
        # but editable installs of omnigent into a fresh env
        # don't pull omnigent in). Surface a clear install hint
        # instead of a bare ``ModuleNotFoundError``.
        raise OmnigentError(
            "loading omnigent-format YAMLs requires the "
            "``omnigent`` package to be importable. Install it "
            "(``pip install -e <omnigent-root>`` from the "
            "repo, or add the root to PYTHONPATH) and retry. The "
            "failing import was: "
            f"{exc}",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    from omnigent.inner.loader import _OmnigentYamlLoader
    from omnigent.spec.omnigent import agent_def_to_agent_spec
    from omnigent.spec.validator import validate

    agent_def = load_agent_def(
        path,
        expand_env=expand_env,
        enforce_handler_allowlist=enforce_handler_allowlist,
    )
    # Read the raw YAML alongside so the translator can preserve
    # policy-level YAML fields that the omnigent loader drops
    # (label policies in particular compile to synthetic
    # FunctionPolicy callables, losing ``condition``,
    # ``match_tools``, ``action``, ``reason``, ``set_labels``).
    # Non-mapping roots are tolerated as an empty dict — the
    # omnigent loader would already have rejected them above.
    # Use _OmnigentYamlLoader (not yaml.safe_load) so this raw
    # read resolves booleans the same way load_agent_def's YAML
    # parsing did — both loaders keep on/off as plain strings
    # instead of the YAML 1.1 bool aliases.
    raw = yaml_load.load(path.read_text(), _OmnigentYamlLoader) or {}
    if not isinstance(raw, dict):
        raw = {}
    spec = agent_def_to_agent_spec(agent_def, raw_yaml=raw)
    if prune_invalid_sub_agents:
        # Local import avoids a module-load cycle: spec/__init__ imports
        # this module at import time, so it cannot be imported at the top
        # here. Drops sub-agents this client can't validate (version skew)
        # before the root validation gate below; see omnigent.spec.load.
        from omnigent.spec import _prune_invalid_sub_agents

        _prune_invalid_sub_agents(spec)
    result = validate(spec)
    if not result.valid:
        errors = "; ".join(f"{e.path}: {e.message}" for e in result.errors)
        message = f"invalid agent spec synthesized from omnigent YAML: {errors}"
        # An unrecognized harness *value* usually means this client
        # (the omnigent runner validating the spec) is older than the
        # server that produced it: the server knows a harness this
        # runner's allowlist doesn't. Surface that so the operator
        # checks for a version skew before assuming the spec is wrong.
        #
        # The ``"must be one of"`` prefix is the wording emitted by
        # ``validate_omnigent_executor`` (same module) for an
        # out-of-allowlist harness. It deliberately does NOT match the
        # sibling "required when executor.type is 'omnigent' — must be
        # one of ..." message for a *missing* harness, which is a plain
        # authoring mistake, not a version skew. Producer and matcher
        # live in this file, so the coupling stays local; if that
        # message is reworded, update both together.
        if any(
            e.path == "executor.config.harness" and e.message.startswith("must be one of")
            for e in result.errors
        ):
            message += (
                "\n\nNote: if this harness is valid on a newer Omnigent server, "
                "this client (runner) may be older than the server that produced "
                "the spec — upgrade the runner to pick up newer harnesses."
            )
        raise OmnigentError(message, code=ErrorCode.INVALID_INPUT)
    if enforce_handler_allowlist:
        # Apply the parsed-spec guard to both uploaded bundle formats.
        from omnigent.spec import _reject_unregistered_spec_policy_handlers

        _reject_unregistered_spec_policy_handlers(spec)
    return spec
