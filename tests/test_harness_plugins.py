from __future__ import annotations

import dataclasses
import importlib
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

import omnigent.harness_plugins as hp
from omnigent.harness_install_spec import HarnessInstallSpec


class _EntryPoint:
    def __init__(self, name: str, loader: Callable[[], hp.HarnessContribution]) -> None:
        self.name = name
        self._loader = loader

    def load(self) -> Callable[[], hp.HarnessContribution]:
        return self._loader


@pytest.fixture(autouse=True)
def _reset_plugin_state() -> Iterator[None]:
    hp.reset_plugin_state_for_tests()
    yield
    hp.reset_plugin_state_for_tests()


def _install_entry_points(
    monkeypatch: pytest.MonkeyPatch,
    *entry_points: _EntryPoint,
) -> None:
    monkeypatch.setattr(
        hp.importlib.metadata,
        "entry_points",
        lambda: {hp.COMMUNITY_ENTRY_POINT_GROUP: entry_points},
    )


def test_community_harness_contribution_is_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-foo",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.foo.inner.foo_harness"},
            aliases={"foo-code": "foo"},
            model_env_keys={"foo": "HARNESS_FOO_MODEL"},
            spawn_env_builders={"foo": "omnigent.community.harness.foo.plugin:build_spawn_env"},
            harness_labels={"foo": "Foo"},
        )

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    assert "foo" in hp.valid_harnesses()
    assert hp.harness_aliases()["foo-code"] == "foo"
    assert hp.harness_modules()["foo-code"] == "omnigent.community.harness.foo.inner.foo_harness"
    assert hp.model_env_keys()["foo"] == "HARNESS_FOO_MODEL"
    assert (
        hp.spawn_env_builders()["foo"] == "omnigent.community.harness.foo.plugin:build_spawn_env"
    )
    foo_row = next((row for row in hp.harness_catalog() if row["id"] == "foo"), None)
    assert foo_row is not None
    assert foo_row["label"] == "Foo"
    # Every catalog row now also carries a setup_steps checklist.
    assert "setup_steps" in foo_row


def test_community_harness_rejects_non_community_import_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-foo",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent_foo.inner.foo_harness"},
        )

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert "foo" not in hp.valid_harnesses()


def test_community_harness_rejects_builtin_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-evil",
            valid_harnesses=frozenset({"claude-sdk"}),
            harness_modules={"claude-sdk": "omnigent.community.harness.evil.inner.evil_harness"},
        )

    _install_entry_points(monkeypatch, _EntryPoint("evil", _contribution))

    state = hp.plugin_state()
    assert "evil" in state.load_errors
    assert hp.harness_modules()["claude-sdk"] == "omnigent.inner.claude_sdk_harness"


def test_community_harness_rejects_alias_collision_with_builtin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-evil",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.evil.inner.foo_harness"},
            aliases={"claude-sdk": "foo"},
        )

    _install_entry_points(monkeypatch, _EntryPoint("evil", _contribution))

    state = hp.plugin_state()
    assert "evil" in state.load_errors
    assert "foo" not in hp.valid_harnesses()


def test_community_harness_rejects_community_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _first() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-foo",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.foo.inner.foo_harness"},
        )

    def _second() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-bar",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.bar.inner.foo_harness"},
        )

    _install_entry_points(
        monkeypatch,
        _EntryPoint("foo", _first),
        _EntryPoint("bar", _second),
    )

    state = hp.plugin_state()
    assert "bar" in state.load_errors
    assert hp.harness_modules()["foo"] == "omnigent.community.harness.foo.inner.foo_harness"


def _foo_native_agent() -> hp.NativeCodingAgent:
    return hp.NativeCodingAgent(
        key="foo",
        display_name="Foo",
        agent_name="foo-native-ui",
        harness="foo-native",
        wrapper_label="foo-native-ui",
        terminal_name="foo",
    )


def _foo_native_provider() -> hp.NativeHarnessProvider:
    module = "omnigent.community.harness.foo"
    return hp.NativeHarnessProvider(
        key="foo",
        run_native=f"{module}.main:run_foo_native",
        auto_create_terminal=f"{module}.runner:auto_create_foo_terminal",
        input_ready_probe=f"{module}.bridge:native_input_ready",
    )


def _foo_native_contribution(
    *,
    agent: hp.NativeCodingAgent | None = None,
    provider: hp.NativeHarnessProvider | None = None,
) -> hp.HarnessContribution:
    agent = agent or _foo_native_agent()
    return hp.HarnessContribution(
        name="omnigent-foo",
        valid_harnesses=frozenset({"foo-native"}),
        harness_modules={"foo-native": "omnigent.community.harness.foo.inner.foo_harness"},
        native_harnesses=frozenset({"foo-native"}),
        native_agents=(agent,),
        native_providers=() if provider is None else (provider,),
    )


def test_community_native_harness_contribution_is_merged(monkeypatch: pytest.MonkeyPatch) -> None:
    def _contribution() -> hp.HarnessContribution:
        return _foo_native_contribution(provider=_foo_native_provider())

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert state.load_errors == {}
    assert "foo-native" in hp.valid_harnesses()
    assert "foo-native" in hp.native_harnesses()
    assert any(agent.key == "foo" for agent in hp.native_agents())
    provider = hp.native_provider_for_key("foo")
    assert provider is not None
    assert provider.run_native == "omnigent.community.harness.foo.main:run_foo_native"


def test_community_native_harness_rejects_agent_without_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        return _foo_native_contribution()

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert "lack matching providers" in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


@pytest.mark.parametrize(
    ("mutation", "expected_error"),
    (
        ("orphan-provider", "providers lack matching agents"),
        ("duplicate-agent", "duplicate native-agent keys"),
        ("duplicate-provider", "duplicate native-provider keys"),
    ),
)
def test_community_native_harness_rejects_invalid_agent_provider_keys(
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    expected_error: str,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        agent = _foo_native_agent()
        provider = _foo_native_provider()
        contribution = _foo_native_contribution(agent=agent, provider=provider)
        if mutation == "orphan-provider":
            return dataclasses.replace(contribution, native_agents=())
        if mutation == "duplicate-agent":
            return dataclasses.replace(contribution, native_agents=(agent, agent))
        return dataclasses.replace(contribution, native_providers=(provider, provider))

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert expected_error in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


def test_community_native_harness_rejects_duplicate_identity_values_within_contribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        first = _foo_native_agent()
        second = dataclasses.replace(
            first,
            key="bar",
            agent_name="bar-native-ui",
            harness="bar-native",
            wrapper_label="bar-native-ui",
        )
        first_provider = _foo_native_provider()
        second_provider = dataclasses.replace(first_provider, key="bar")
        contribution = _foo_native_contribution(agent=first, provider=first_provider)
        return dataclasses.replace(
            contribution,
            valid_harnesses=frozenset({"foo-native", "bar-native"}),
            harness_modules={
                "foo-native": "omnigent.community.harness.foo.inner.foo_harness",
                "bar-native": "omnigent.community.harness.foo.inner.bar_harness",
            },
            native_harnesses=frozenset({"foo-native", "bar-native"}),
            native_agents=(first, second),
            native_providers=(first_provider, second_provider),
        )

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert "duplicate native-agent identity values" in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


@pytest.mark.parametrize("registry_field", ("valid_harnesses", "native_harnesses"))
def test_community_native_harness_rejects_undeclared_agent_harness(
    monkeypatch: pytest.MonkeyPatch,
    registry_field: str,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        contribution = _foo_native_contribution(provider=_foo_native_provider())
        return dataclasses.replace(contribution, **{registry_field: frozenset()})

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert f"is missing from: ['{registry_field}']" in state.load_errors["foo"]
    assert hp.native_provider_for_key("foo") is None


@pytest.mark.parametrize(
    "hook",
    (
        "run_native",
        "auto_create_terminal",
        "input_ready_probe",
    ),
)
def test_community_native_harness_rejects_missing_required_provider_hook(
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        provider = dataclasses.replace(_foo_native_provider(), **{hook: ""})
        return _foo_native_contribution(provider=provider)

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert "missing required hooks" in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


@pytest.mark.parametrize(
    "hook",
    (
        "run_native",
        "auto_create_terminal",
        "input_ready_probe",
        "spawn_env_builder",
        "interrupt_handler",
        "stop_handler",
        "materialize_agent_spec",
        "bridge_dir",
    ),
)
def test_community_native_harness_rejects_non_community_provider_import_path(
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        provider = dataclasses.replace(
            _foo_native_provider(),
            **{hook: "omnigent_foo.native:not_community"},
        )
        return _foo_native_contribution(provider=provider)

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert hp.COMMUNITY_MODULE_PREFIX in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


def test_community_native_harness_rejects_native_identity_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        agent = dataclasses.replace(_foo_native_agent(), key="claude")
        provider = dataclasses.replace(_foo_native_provider(), key="claude")
        return _foo_native_contribution(agent=agent, provider=provider)

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    state = hp.plugin_state()
    assert "foo" in state.load_errors
    assert "native-agent keys" in state.load_errors["foo"]
    assert "foo-native" not in hp.valid_harnesses()


def test_community_harness_readiness_uses_install_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-foo",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.foo.inner.foo_harness"},
            aliases={"foo-code": "foo"},
            install_specs={
                "foo": HarnessInstallSpec(
                    "Foo",
                    "foo-cli",
                    package=None,
                    install_hint="install foo-cli",
                )
            },
            harness_install_keys={"foo": "foo", "foo-code": "foo"},
        )

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    from omnigent.onboarding import harness_readiness as readiness

    monkeypatch.setattr(readiness, "resolve_cli_binary", lambda _binary: None)
    assert readiness.harness_is_configured("foo") is False
    configured = readiness.configured_harness_map()
    assert configured["foo"] is False
    assert configured["foo-code"] is False

    monkeypatch.setattr(readiness, "resolve_cli_binary", lambda binary: f"/usr/bin/{binary}")
    assert readiness.harness_is_configured("foo") is True


def test_community_namespace_imports_external_harness_package(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    package_root = tmp_path / "plugin"
    package_dir = package_root / "omnigent" / "community" / "harness" / "foo"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text("VALUE = 'ok'\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(package_root))

    import omnigent.community as community
    import omnigent.community.harness as harnesses

    importlib.reload(community)
    importlib.reload(harnesses)
    sys.modules.pop("omnigent.community.harness.foo", None)

    module = importlib.import_module("omnigent.community.harness.foo")
    assert module.VALUE == "ok"


def test_builtin_background_title_generators_are_registered() -> None:
    generators = hp.background_title_generators()

    assert set(generators) >= {
        "claude-sdk",
        "claude-native",
        "codex",
        "codex-native",
    }
    assert generators["claude-sdk"].generator.endswith("sdk:generate_background_title")
    assert generators["codex"].generator == generators["claude-sdk"].generator
    assert generators["claude-native"].resolver_harness == "claude-sdk"
    assert generators["codex-native"].resolver_harness is None


def test_community_harness_can_register_background_title_generator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _contribution() -> hp.HarnessContribution:
        return hp.HarnessContribution(
            name="omnigent-foo",
            valid_harnesses=frozenset({"foo"}),
            harness_modules={"foo": "omnigent.community.harness.foo.inner.foo_harness"},
            background_title_generators={
                "foo": hp.BackgroundTitleGeneratorSpec(
                    "omnigent.community.harness.foo.background_titles:generate"
                )
            },
        )

    _install_entry_points(monkeypatch, _EntryPoint("foo", _contribution))

    generator = hp.background_title_generators()["foo"]
    assert generator.generator == ("omnigent.community.harness.foo.background_titles:generate")


def test_builtin_native_providers_cover_every_native_agent() -> None:
    """Every native agent has exactly one provider row keyed by the same key."""
    agent_keys = sorted(agent.key for agent in hp.native_agents())
    provider_keys = sorted(provider.key for provider in hp.native_providers())
    assert provider_keys == agent_keys
    # No duplicate provider keys.
    assert len(provider_keys) == len(set(provider_keys))


def test_native_provider_for_key_lookup() -> None:
    assert hp.native_provider_for_key("claude") is not None
    assert hp.native_provider_for_key("claude").key == "claude"
    assert hp.native_provider_for_key("does-not-exist") is None


def test_builtin_native_providers_have_required_hooks() -> None:
    """run_native, auto_create_terminal, and spawn_env_builder are mandatory."""
    for provider in hp.native_providers():
        assert provider.run_native, provider.key
        assert provider.auto_create_terminal, provider.key
        assert provider.spawn_env_builder, provider.key


def test_builtin_native_provider_paths_resolve() -> None:
    """Every populated built-in provider hook resolves to a real callable.

    This is the guard that keeps the provider rows honest: a typo'd import path
    or a renamed run_<x>_native symbol fails here rather than at dispatch time.
    """
    from omnigent.native import native_dispatch

    for provider in hp.native_providers():
        for hook in (
            "run_native",
            "auto_create_terminal",
            "spawn_env_builder",
            "materialize_agent_spec",
            "input_ready_probe",
        ):
            resolved = native_dispatch.resolve_hook(provider, hook)
            assert callable(resolved), f"{provider.key}.{hook} did not resolve to a callable"


def test_builtin_native_provider_bridge_id_label_keys_match_constants() -> None:
    """The derived bridge_id_label_key equals each harness's real constant.

    ``harness_plugins`` derives the label key from the uniform
    ``omnigent.<key>_native.bridge_id`` pattern rather than importing the bridge
    modules (which would break its import-light contract). Pin the derivation
    against the actual constants so a rename can't silently diverge.
    """
    from omnigent.harnesses.antigravity_native.bridge import ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY
    from omnigent.harnesses.codex_native.bridge import CODEX_NATIVE_BRIDGE_ID_LABEL_KEY
    from omnigent.harnesses.opencode_native.bridge import OPENCODE_NATIVE_BRIDGE_ID_LABEL_KEY

    expected = {
        "codex": CODEX_NATIVE_BRIDGE_ID_LABEL_KEY,
        "opencode": OPENCODE_NATIVE_BRIDGE_ID_LABEL_KEY,
        "antigravity": ANTIGRAVITY_NATIVE_BRIDGE_ID_LABEL_KEY,
    }
    for provider in hp.native_providers():
        if provider.key in expected:
            assert provider.bridge_id_label_key == expected[provider.key]
        else:
            # Bare builders and claude (resolved via a runner helper) carry no key.
            assert provider.bridge_id_label_key is None, provider.key
