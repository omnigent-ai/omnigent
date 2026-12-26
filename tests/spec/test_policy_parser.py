"""
Tests for ``_parse_guardrails`` and helpers — spec-load
behavior for the policy system (POLICIES.md §3, §14).

Covers every YAML shape from §3.1 of the design doc. The
validator-layer rejections (empty lists, typo guards, unknown
types) live in ``test_policy_validator.py``; this file only
covers the happy-path parser behavior and the string-coercion
semantics. Invalid shapes that the parser raises on directly
(malformed dicts, missing required fields) live here because
they're parse-time errors.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.chrome_browser_desktop_binding import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    FOREIGN_INPUT_LABEL_KEY,
)
from omnigent.errors import OmnigentError
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
from omnigent.spec.parser import (
    _ConfigYamlLoader,
    _parse_condition,
    _parse_guardrails,
    parse,
    parse_default_policies,
)
from omnigent.spec.types import (
    DEFAULT_ASK_TIMEOUT,
    FunctionPolicySpec,
)
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEYS


def _yaml(text: str) -> Any:
    """
    Parse YAML text using the spec's custom loader.

    Needed so ``on:``, ``off:``, ``yes:``, ``no:`` stay strings
    (the loader strips the YAML 1.1 bool aliases — see
    :class:`_ConfigYamlLoader`). Without this, ``on: [request]``
    in test YAML would parse to ``{True: [...]}``.
    """
    return yaml.load(text, Loader=_ConfigYamlLoader)


# ── Top-level parse ────────────────────────────────────────


def test_parse_guardrails_none_returns_none() -> None:
    """Absent `guardrails:` block → ``None`` (no-op engine)."""
    assert _parse_guardrails(None) is None


def test_parse_guardrails_empty_dict_returns_empty_spec() -> None:
    """Empty guardrails block parses to a GuardrailsSpec
    with default ask_timeout and no labels / policies."""
    spec = _parse_guardrails({})
    assert spec is not None
    assert spec.ask_timeout == DEFAULT_ASK_TIMEOUT
    assert spec.labels is None
    assert spec.policies is None


def test_parse_guardrails_rejects_non_mapping() -> None:
    """`guardrails: [...]` or other non-dict → clear error."""
    with pytest.raises(OmnigentError, match=r"guardrails: must be a mapping"):
        _parse_guardrails([1, 2, 3])  # type: ignore[arg-type]


def test_parse_guardrails_ask_timeout_override() -> None:
    """Author-supplied `ask_timeout:` overrides the default."""
    spec = _parse_guardrails({"ask_timeout": 60})
    assert spec is not None
    assert spec.ask_timeout == 60


def test_parse_guardrails_ask_timeout_zero_rejected() -> None:
    """`ask_timeout: 0` → fail-loud at spec load (POLICIES.md §13).

    A zero timeout is ambiguous (instant-DENY vs. wait-forever).
    If this test starts passing silently with ``ask_timeout=0``
    on the result, the §13 rejection was removed — that would
    let broken configs reach runtime.
    """
    with pytest.raises(OmnigentError, match=r"ask_timeout must be > 0"):
        _parse_guardrails({"ask_timeout": 0})


def test_parse_guardrails_ask_timeout_negative_rejected() -> None:
    """Negative ask_timeout → same §13 rejection."""
    with pytest.raises(OmnigentError, match=r"ask_timeout must be > 0"):
        _parse_guardrails({"ask_timeout": -5})


def test_parse_guardrails_ask_timeout_non_integer_rejected() -> None:
    """Non-integer ask_timeout → loud error (no silent coercion)."""
    with pytest.raises(OmnigentError, match=r"ask_timeout must be an integer"):
        _parse_guardrails({"ask_timeout": "soon"})


# ── Label definitions ──────────────────────────────────────


def test_parse_labels_bare_string_shorthand() -> None:
    """`integrity: "1"` → LabelDef(initial="1", values=None)."""
    spec = _parse_guardrails(_yaml('labels: {integrity: "1"}'))
    assert spec is not None and spec.labels is not None
    d = spec.labels["integrity"]
    # Bare-string shorthand sets only `initial`; no schema declared.
    assert d.initial == "1"
    assert d.values is None


def test_parse_labels_schema_with_initial() -> None:
    """Full-schema dict: initial + values both land."""
    spec = _parse_guardrails(
        _yaml("""
labels:
  sensitivity:
    initial: public
    values: [public, internal, confidential]
""")
    )
    assert spec is not None and spec.labels is not None
    d = spec.labels["sensitivity"]
    assert d.initial == "public"
    assert d.values == ["public", "internal", "confidential"]


def test_parse_labels_schema_without_initial() -> None:
    """`{values: [...]}` without initial —
    label is unset until a policy writes it (§10)."""
    spec = _parse_guardrails(
        _yaml("""
labels:
  role:
    values: [admin, user]
""")
    )
    assert spec is not None and spec.labels is not None
    d = spec.labels["role"]
    assert d.initial is None
    assert d.values == ["admin", "user"]


def test_parse_labels_empty_dict_rejected() -> None:
    """`integrity: {}` → typo guard (POLICIES.md §13).

    An empty dict declaring neither `initial` nor `values`
    is almost always an unfinished edit.
    """
    with pytest.raises(OmnigentError, match=r"empty dict"):
        _parse_guardrails(_yaml("labels: {integrity: {}}"))


def test_parse_labels_initial_not_in_values_rejected() -> None:
    """`initial: "5"` with `values: ["1", "2"]` → fail at load."""
    with pytest.raises(OmnigentError, match=r"initial.*not in declared .values."):
        _parse_guardrails(
            _yaml("""
labels:
  level:
    initial: "5"
    values: ["1", "2"]
""")
        )


def test_parse_labels_values_non_list_rejected() -> None:
    """`values: 1` → clear error (must be a list)."""
    with pytest.raises(OmnigentError, match=r"values. must be a list"):
        _parse_guardrails(
            _yaml("""
labels:
  x:
    values: 1
""")
        )


# ── Policy types — FunctionPolicy ──────────────────────────


def test_parse_function_policy_short_form() -> None:
    """Bare-string `function:` path → FunctionRef with no arguments."""
    spec = _parse_guardrails(
        _yaml("""
policies:
  simple:
    type: function
    on: [request]
    function: myorg.policies.check
""")
    )
    assert spec is not None and spec.policies is not None
    p = spec.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.name == "simple"
    assert p.function is not None
    assert p.function.path == "myorg.policies.check"
    assert p.function.arguments is None


def test_parse_function_policy_handler_alias() -> None:
    """`handler:` is accepted as an alias for `function:`.

    The proto/service-policies convention uses ``handler:`` while
    the original omnigent YAML uses ``function:``. Both must
    resolve to the same :class:`FunctionPolicySpec`.
    """
    spec = _parse_guardrails(
        _yaml("""
policies:
  admin_check:
    type: function
    on: [request]
    handler: myorg.policies.admin_check
""")
    )
    assert spec is not None and spec.policies is not None
    p = spec.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.name == "admin_check"
    assert p.function is not None
    assert p.function.path == "myorg.policies.admin_check"
    assert p.function.arguments is None


def test_parse_function_policy_dict_form_with_arguments() -> None:
    """`function: {path, arguments}` → factory form."""
    spec = _parse_guardrails(
        _yaml("""
policies:
  rate:
    type: function
    on: [tool_call]
    function:
      path: myorg.policies.rate_limit
      arguments:
        limit: 10
""")
    )
    assert spec is not None and spec.policies is not None
    p = spec.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.function is not None
    assert p.function.path == "myorg.policies.rate_limit"
    # arguments are stored as-is for the factory to consume.
    assert p.function.arguments == {"limit": 10}


def test_parse_function_policy_missing_function_rejected() -> None:
    """Function policy without `function:` field → loud error."""
    with pytest.raises(OmnigentError, match=r"function. policies require"):
        _parse_guardrails(
            _yaml("""
policies:
  broken:
    type: function
    on: [request]
""")
        )


def test_parse_function_policy_dict_missing_path_rejected() -> None:
    """`function: {arguments: {...}}` (no path) → loud error."""
    with pytest.raises(OmnigentError, match=r"function.path. must be a"):
        _parse_guardrails(
            _yaml("""
policies:
  broken:
    type: function
    on: [request]
    function:
      arguments: {limit: 1}
""")
        )


def test_parse_function_policy_arguments_non_dict_rejected() -> None:
    """`function.arguments: [1, 2]` → loud error."""
    with pytest.raises(OmnigentError, match=r"function.arguments. must be a mapping"):
        _parse_guardrails(
            _yaml("""
policies:
  broken:
    type: function
    on: [request]
    function:
      path: myorg.x
      arguments: [1, 2]
""")
        )


def test_parse_function_policy_factory_params_sibling() -> None:
    """`handler:` + sibling `factory_params:` folds into `function.arguments`.

    This is the ``handler`` + ``factory_params`` shape shared with the
    runtime Policy entity and the ``/v1/policies`` API. It must produce
    the same :class:`FunctionRef` as the inline ``function: {path,
    arguments}`` form so a spec bundle / server ``--config`` accepts it.
    """
    spec = _parse_guardrails(
        _yaml("""
policies:
  rate:
    type: function
    handler: myorg.policies.rate_limit
    factory_params:
      limit: 50
""")
    )
    assert spec is not None and spec.policies is not None
    p = spec.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.function is not None
    assert p.function.path == "myorg.policies.rate_limit"
    assert p.function.arguments == {"limit": 50}


def test_parse_function_policy_factory_params_with_function_string() -> None:
    """`function:` bare string + sibling `factory_params:` also folds."""
    spec = _parse_guardrails(
        _yaml("""
policies:
  cost:
    type: function
    function: omnigent.policies.builtins.cost.cost_budget
    factory_params:
      max_cost_usd: 5.0
      ask_thresholds_usd: [1.0]
""")
    )
    assert spec is not None and spec.policies is not None
    p = spec.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.function is not None
    assert p.function.path == "omnigent.policies.builtins.cost.cost_budget"
    assert p.function.arguments == {"max_cost_usd": 5.0, "ask_thresholds_usd": [1.0]}


def test_parse_function_policy_factory_params_non_dict_rejected() -> None:
    """`factory_params: [1, 2]` → loud error."""
    with pytest.raises(OmnigentError, match=r"factory_params. must be a mapping"):
        _parse_guardrails(
            _yaml("""
policies:
  broken:
    type: function
    handler: myorg.x
    factory_params: [1, 2]
""")
        )


def test_parse_function_policy_factory_params_and_arguments_conflict() -> None:
    """Both `function.arguments` and sibling `factory_params:` → loud error."""
    with pytest.raises(OmnigentError, match=r"not both"):
        _parse_guardrails(
            _yaml("""
policies:
  broken:
    type: function
    function:
      path: myorg.x
      arguments: {limit: 1}
    factory_params:
      limit: 2
""")
        )


def test_parse_default_policies_accepts_factory_params() -> None:
    """Server `--config` policies share the parser, so the
    `handler` + `factory_params` shape folds there too."""
    policies = parse_default_policies(
        _yaml("""
session_cost_guard:
  type: function
  handler: omnigent.policies.builtins.cost.cost_budget
  factory_params:
    max_cost_usd: 5.0
    ask_thresholds_usd: [1.0]
""")
    )
    assert len(policies) == 1
    p = policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.function is not None
    assert p.function.path == "omnigent.policies.builtins.cost.cost_budget"
    assert p.function.arguments == {"max_cost_usd": 5.0, "ask_thresholds_usd": [1.0]}


def test_parse_policies_preserve_yaml_order() -> None:
    """Policies land in the list in their YAML declaration
    order — the engine iterates in this order per §4. If
    this breaks, DENY short-circuiting and ASK ordering
    would both silently reorder."""
    spec = _parse_guardrails(
        _yaml("""
policies:
  first:
    type: function
    on: [request]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
  second:
    type: function
    on: [request]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
  third:
    type: function
    on: [request]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
""")
    )
    names = [p.name for p in spec.policies]
    assert names == ["first", "second", "third"]


def test_parse_policy_unknown_type_rejected() -> None:
    """`type: weird` → clear error listing the accepted value."""
    with pytest.raises(OmnigentError, match=r"must be 'function'"):
        _parse_guardrails(
            _yaml("""
policies:
  p:
    type: weird
    on: [request]
""")
        )


def test_parse_policy_missing_type_rejected() -> None:
    """Every policy must declare `type:` — the dispatcher
    uses it to pick the concrete `PolicySpec` subclass. A
    missing type is an unfinished edit, not a default."""
    with pytest.raises(OmnigentError, match=r"missing required field .type"):
        _parse_guardrails(
            _yaml("""
policies:
  p:
    on: [request]
""")
        )


# ── Per-policy `ask_timeout` override ──────────────────────


def test_parse_per_policy_ask_timeout() -> None:
    """A policy may override the spec-wide `ask_timeout:` via
    its own field — validates the per-policy override wiring
    lands on `PolicySpec.ask_timeout`. Needed so
    :func:`_await_elicitation` can read the override off the
    deciding policy's spec."""
    spec = _parse_guardrails(
        _yaml("""
policies:
  long_review:
    type: function
    on: [response]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
    ask_timeout: 300
""")
    )
    assert spec.policies[0].ask_timeout == 300


def test_parse_per_policy_ask_timeout_zero_rejected() -> None:
    """Per-policy `ask_timeout: 0` → same §13 rejection as
    spec-level: the zero-is-ambiguous rule applies at both
    layers. If only the spec-level check existed, authors
    could smuggle a broken `0` through a per-policy override."""
    with pytest.raises(OmnigentError, match=r"ask_timeout. must be > 0"):
        _parse_guardrails(
            _yaml("""
policies:
  p:
    type: function
    on: [request]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
    ask_timeout: 0
""")
        )


# ── Integration with top-level parse() ─────────────────────


@pytest.fixture()
def agent_dir_with_guardrails(tmp_path: Path) -> Path:
    """Write a full config.yaml that exercises the
    guardrails block alongside other top-level sections.

    This is the closest thing to an integration test for
    Phase 0 — verifies the full parse() path wires
    guardrails into AgentSpec without breaking other
    sections.
    """
    (tmp_path / "config.yaml").write_text("""
spec_version: 1
name: guardrails-demo
llm:
  model: openai/gpt-4o
guardrails:
  labels:
    integrity: "1"
  policies:
    taint_web:
      type: function
      on: [tool_call:web_search]
      function: tests.runtime.policies.conftest._always_allow_taint_integrity
      set_labels: [integrity]
  ask_timeout: 45
""")
    return tmp_path


def test_full_parse_loads_guardrails(agent_dir_with_guardrails: Path) -> None:
    """Top-level parse() populates AgentSpec.guardrails."""
    spec = parse(agent_dir_with_guardrails)
    assert spec.guardrails is not None
    assert spec.guardrails.ask_timeout == 45
    assert spec.guardrails.labels is not None
    assert spec.guardrails.labels["integrity"].initial == "1"
    assert len(spec.guardrails.policies) == 1
    p = spec.guardrails.policies[0]
    assert isinstance(p, FunctionPolicySpec)
    assert p.name == "taint_web"
    # Function policies ignore `on:` at the spec level — the
    # callable self-selects via event type. `on` is None.
    assert p.on is None


def test_full_parse_without_guardrails(tmp_path: Path) -> None:
    """AgentSpec.guardrails is None when the block is absent —
    runtime builds a no-op engine (§10 zero-policy case)."""
    (tmp_path / "config.yaml").write_text("""
spec_version: 1
name: no-guardrails
""")
    spec = parse(tmp_path)
    assert spec.guardrails is None


# ── YAML 1.1 `on:` trap regression guard ───────────────────


def test_yaml_on_key_stays_string() -> None:
    """The custom ``_ConfigYamlLoader`` must NOT convert
    ``on:`` into a boolean key. If this regresses, every
    policy in a real config.yaml would silently lose its
    phase selectors (``on: [request]`` → ``True: [...]``).

    This is the single most load-bearing invariant of the
    policy spec parser — document explicitly so any future
    loader change breaks loudly here.
    """
    raw = _yaml("""
policies:
  p:
    type: function
    on: [request, response]
    function:
      path: omnigent.policies.builtins.prompt.prompt_policy
      arguments:
        prompt: "Test."
""")
    # `on` MUST be a string key. If this assertion fails, the
    # loader reverted to PyYAML's default YAML 1.1 bool
    # aliases — ``on`` / ``off`` / ``yes`` / ``no`` would
    # be coerced to booleans.
    assert "on" in raw["policies"]["p"]
    assert True not in raw["policies"]["p"]


def test_yaml_true_false_still_booleans() -> None:
    """The narrowing must not break ``true`` / ``false`` —
    other parts of the spec rely on YAML booleans parsing
    as Python booleans."""
    raw = _yaml("enabled: true\ndisabled: false")
    # These must remain booleans (the rest of the spec
    # consumes them via ``bool(...)``).
    assert raw["enabled"] is True
    assert raw["disabled"] is False


# ── `_parse_condition` string coercion ─────────────────────


def test_parse_condition_none() -> None:
    """Omitted condition → None (always-match)."""
    assert _parse_condition(None, policy_name="p") is None


def test_parse_condition_empty_dict_returns_none() -> None:
    """
    ``condition: {}`` is treated identically to an omitted
    ``condition:`` field — both mean "always match".

    Claim: an empty-dict condition parses to the same ``None``
    value as a missing condition, so downstream label-gate
    evaluation takes the same always-match short-circuit.
    Regression pin for the spec-load path: an author writing
    ``condition: {}`` in YAML must not be rejected — earlier
    revisions raised :class:`OmnigentError` here, breaking
    specs like ``examples/secure_research_agent.yaml``.
    """
    assert _parse_condition({}, policy_name="p") is None


def test_parse_condition_scalar_values_coerced_to_string() -> None:
    """Unquoted YAML ints / bools coerce to strings — labels
    are always string-valued in storage, so a condition
    written as ``{integrity: 0}`` would otherwise silently
    mismatch the stored ``"0"``. See POLICIES.md §14."""
    out = _parse_condition({"integrity": 0}, policy_name="p")
    # Key stays string (already is); value coerced from int
    # 0 to "0" to match stored label format.
    assert out == {"integrity": "0"}


def test_parse_condition_list_values_coerced_to_strings() -> None:
    """List-of-values condition → every element coerced."""
    out = _parse_condition({"role": ["admin", 1, True]}, policy_name="p")
    # Every element becomes its str() form — covers mixed
    # YAML shapes like ``[admin, 1]`` where `admin` is already
    # a string but `1` is an int.
    assert out == {"role": ["admin", "1", "True"]}


def test_parse_condition_non_mapping_rejected() -> None:
    """`condition: [foo, bar]` → loud rejection. Only a dict
    makes sense for a label-gate (key = label name, value =
    expected value or whitelist)."""
    with pytest.raises(OmnigentError, match=r"must be a mapping"):
        _parse_condition(["integrity", "0"], policy_name="p")  # type: ignore[arg-type]


def test_parse_function_policy_warns_on_ignored_response_on_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An authored ``on: [response]`` on a ``type: function`` policy is
    discarded (the callable self-selects its phases at runtime) — the
    parser must say so instead of silently misleading the bundle author
    into believing an output gate is bound."""
    with caplog.at_level("WARNING", logger="omnigent.spec"):
        spec = _parse_guardrails(
            _yaml("""
policies:
  output_gate:
    type: function
    on: [response]
    function: myorg.policies.check
""")
        )
    assert spec is not None and spec.policies is not None
    assert spec.policies[0].on is None
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelname == "WARNING" and "output_gate" in rec.message
    ]
    assert warnings, "expected a warning naming the policy whose on: was discarded"
    assert "ignored" in warnings[0].message


def test_parse_function_policy_warns_on_ignored_llm_response_on_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``on: [llm_response]`` is the other output phase an author might
    expect to bind — it is discarded just as silently, so it must warn
    the same way ``response`` does."""
    with caplog.at_level("WARNING", logger="omnigent.spec"):
        spec = _parse_guardrails(
            _yaml("""
policies:
  llm_output_gate:
    type: function
    on: [llm_response]
    function: myorg.policies.check
""")
        )
    assert spec is not None and spec.policies is not None
    assert spec.policies[0].on is None
    warnings = [
        rec
        for rec in caplog.records
        if rec.levelname == "WARNING" and "llm_output_gate" in rec.message
    ]
    assert warnings, "expected a warning naming the policy whose on: was discarded"
    assert "ignored" in warnings[0].message


def test_parse_function_policy_no_warning_for_non_output_on_field(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A ``tool_call`` annotation (or no ``on:`` at all) warns nothing —
    self-selection is the documented contract and a tool-phase note is
    harmless documentation, not a policy hole."""
    with caplog.at_level("WARNING", logger="omnigent.spec"):
        spec = _parse_guardrails(
            _yaml("""
policies:
  annotated:
    type: function
    on: [tool_call]
    function: myorg.policies.check
  quiet:
    type: function
    function: myorg.policies.check
""")
        )
    assert spec is not None and spec.policies is not None
    assert not [
        rec for rec in caplog.records if rec.levelname == "WARNING" and "ignored" in rec.message
    ]


@pytest.mark.parametrize(
    "key",
    [
        TURN_LEVEL_CAP_LABEL,
        *sorted(PROJECT_IDENTITY_LABEL_KEYS),
        "Omnigent.Project_Identity_Id",
        "omnigent.role_permission_config",
        "omnigent.role_permission_mode",
        "omnigent.role_person_permission",
        "Omnigent.Role_Person_Permission",
        CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
        FOREIGN_INPUT_LABEL_KEY,
        # Every key under the Chrome browser's prefix, in any letter case.
        "omnigent.chrome_browser.provenance_tracked.v2",
        "omnigent.chrome_browser.provenance_tracked",
        "Omnigent.Chrome_Browser.Any_Later_Key",
    ],
)
@pytest.mark.parametrize("definition", ["1", {"initial": "1"}, {"values": ["1", "2"]}])
def test_declarative_labels_cannot_declare_server_owned_labels(definition: Any, key: str) -> None:
    with pytest.raises(OmnigentError, match="server-internal"):
        _parse_guardrails({"labels": {key: definition}})
