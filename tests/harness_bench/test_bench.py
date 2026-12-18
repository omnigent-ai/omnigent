"""Bench conformance tests.

Two layers, matching the design doc:

- **Offline** (always, no network/creds): registry membership, profile
  completeness, reconciliation semantics, community-profile resolution,
  and that the matrix renders. Fast enough for every PR.
- **Live** (gated on ``--profile`` + a runnable harness CLI): runs the
  full probe set against each official harness and asserts P0 dimensions
  match what the profile declares — i.e. no ``DRIFT`` and a working
  ``basic_turn``.
"""

from __future__ import annotations

import json

import pytest

from omnigent.runtime.harnesses import _HARNESS_MODULES
from tests.harness_bench.bench import BenchMatrix, run_bench, run_harness
from tests.harness_bench.driver import SdkInprocDriver
from tests.harness_bench.manifest import OFFICIAL_PROFILES
from tests.harness_bench.probes import ALL_PROBES
from tests.harness_bench.profile import BenchProfile, resolve_profile
from tests.harness_bench.report import render_json, render_markdown
from tests.harness_bench.verdict import Priority, Verdict, reconcile

_OFFICIAL = list(OFFICIAL_PROFILES.values())
_OFFICIAL_IDS = [p.harness for p in _OFFICIAL]

_FAKE_PROFILE = BenchProfile(
    harness="fake-community",
    model="databricks-claude-sonnet-4-6",
    env_prefix="HARNESS_FAKE_",
    marker="FAKE_OK",
)


@pytest.mark.parametrize("profile", _OFFICIAL, ids=_OFFICIAL_IDS)
def test_official_harness_registered(profile: BenchProfile) -> None:
    assert profile.harness in _HARNESS_MODULES, (
        f"{profile.harness!r} has a bench profile but is not in _HARNESS_MODULES"
    )


@pytest.mark.parametrize("profile", _OFFICIAL, ids=_OFFICIAL_IDS)
def test_profile_fields_wellformed(profile: BenchProfile) -> None:
    assert profile.model, "profile must declare a test model"
    assert profile.env_prefix.endswith("_"), "env_prefix must end with '_'"
    assert profile.marker, "profile must declare a marker"


@pytest.mark.parametrize("profile", _OFFICIAL, ids=_OFFICIAL_IDS)
def test_declared_covers_every_p0_dimension(profile: BenchProfile) -> None:
    for probe in ALL_PROBES:
        if probe.priority is Priority.P0:
            assert profile.declared_for(probe.name) is not Verdict.UNKNOWN, (
                f"{profile.harness!r} declares no verdict for P0 dimension {probe.name!r}"
            )


def test_streaming_capability_declares_binary_verdict() -> None:
    from omnigent.harness_plugins import harness_capabilities
    from tests.harness_bench.manifest import _declared_from_capabilities

    caps = harness_capabilities()
    for harness, cap in caps.items():
        declared = _declared_from_capabilities(harness).get("streaming")
        if declared is None:
            continue
        expected = Verdict.SUPPORTED if cap.streaming else Verdict.UNSUPPORTED
        assert declared is expected, (
            f"{harness!r}: streaming={cap.streaming} should declare {expected.name}, "
            f"got {declared.name}"
        )
        assert declared is not Verdict.PARTIAL, f"{harness!r}: PARTIAL is never a declared verdict"


def test_remaining_capabilities_map_to_declared_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.harness_capabilities import (
        AuthModel,
        EffortFamily,
        Elicitation,
        HarnessCapabilities,
        IntegrationMode,
        ModelFamily,
        Resume,
    )
    from tests.harness_bench import manifest

    capability = HarnessCapabilities(
        IntegrationMode.SDK_IN_PROCESS,
        Elicitation.NONE,
        Resume.NONE,
        EffortFamily.NONE,
        ModelFamily.MULTI,
        AuthModel.OWN_AUTH,
        subagents=False,
        interrupt=True,
        streaming=True,
        steering=True,
        live_queue=False,
        images=None,
        compaction=True,
    )
    monkeypatch.setattr(manifest, "harness_capabilities", lambda: {"fake": capability})

    declared = manifest._declared_from_capabilities("fake")

    assert declared["resume"] is Verdict.UNSUPPORTED
    assert declared["steering"] is Verdict.SUPPORTED
    assert declared["live_queue"] is Verdict.UNSUPPORTED
    assert "images" not in declared
    assert declared["compaction"] is Verdict.SUPPORTED


def test_reconcile_flags_concrete_mismatch() -> None:
    assert reconcile(Verdict.UNSUPPORTED, Verdict.SUPPORTED) is Verdict.DRIFT
    assert reconcile(Verdict.SUPPORTED, Verdict.UNSUPPORTED) is Verdict.DRIFT
    assert reconcile(Verdict.PARTIAL, Verdict.SUPPORTED) is Verdict.DRIFT


def test_reconcile_silent_when_either_side_inconclusive() -> None:
    assert reconcile(Verdict.SUPPORTED, Verdict.SUPPORTED) is Verdict.SUPPORTED
    assert reconcile(Verdict.SKIPPED, Verdict.SUPPORTED) is Verdict.SKIPPED
    assert reconcile(Verdict.SUPPORTED, Verdict.UNKNOWN) is Verdict.SUPPORTED


def test_resolve_official_and_community_and_unknown() -> None:
    assert resolve_profile("codex").harness == "codex"
    assert resolve_profile("tests.harness_bench.test_bench:_FAKE_PROFILE") is _FAKE_PROFILE
    with pytest.raises(KeyError):
        resolve_profile("no-such-harness")


def test_resolve_registered_harness_by_name() -> None:
    """A registered harness with no official profile is resolvable by name.

    This is the "plugs in with no bench edit" path: an in-repo ACP/CLI-subprocess
    harness (not auto-derived, since that is native-tui-only) resolves via the
    registry fallback, deriving a profile from the capability model. ACP is an
    ACP_SUBPROCESS harness, so it lands on the SDK-wrap driver family
    (transport "sdk-inproc"), not native-tui.
    """
    from omnigent.harness_plugins import harness_modules

    if "acp" not in harness_modules():
        pytest.skip("acp harness not registered in this build")
    profile = resolve_profile("acp")
    assert profile.harness == "acp"
    assert profile.transport == "sdk-inproc"

    slug = resolve_profile("acp:qwen")
    assert slug.harness == "acp:qwen"
    assert slug.transport == "sdk-inproc"
    assert slug.env_prefix == "HARNESS_ACP_QWEN_"
    with pytest.raises(KeyError):
        resolve_profile("acp:")


def test_resolve_entry_point_plugin_and_alias() -> None:
    """An entry-point community plugin resolves by name AND by alias.

    ``omnigent-rovo`` registers ``rovo-cli`` (alias ``rovo``) via the
    ``omnigent.community.harness`` entry point and declares no capabilities
    entry — only a harness module + install spec. The registry fallback still
    binds it (keying off harness_modules, defaulting to the SDK family) and
    skip-gates on its install-spec binary. Gated on the plugin being installed
    so a build without it still passes.
    """
    from omnigent.harness_plugins import harness_aliases

    if harness_aliases().get("rovo") != "rovo-cli":
        pytest.skip("omnigent-rovo plugin not installed")
    by_alias = resolve_profile("rovo")
    by_name = resolve_profile("rovo-cli")
    assert by_alias.harness == "rovo-cli" == by_name.harness
    assert by_alias.transport == "sdk-inproc"
    assert by_alias.cli_binary == "acli"  # skip-gates on the Atlassian CLI
    assert by_alias.model


def test_registry_profile_happy_path_no_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry fallback's positive path, independent of any optional plugin.

    Fakes a registered CLI-subprocess harness (+ alias + install-spec binary) so
    the name/alias resolution, the integration_mode -> sdk-inproc mapping, and
    the install-spec skip-gate are exercised even in a build without
    omnigent-rovo. Guards the coverage the plugin tests skip-gate away.
    """
    from types import SimpleNamespace

    import tests.harness_bench.manifest as man
    from omnigent.harness_capabilities import AuthModel, IntegrationMode

    class _Spec:
        binary = "fakebin"

    caps = SimpleNamespace(
        integration_mode=IntegrationMode.CLI_SUBPROCESS,
        auth=AuthModel.OWN_AUTH,
        streaming=True,
        interrupt=True,
    )
    monkeypatch.setattr(man, "harness_modules", lambda: {"fake-cli": "pkg.fake"})
    monkeypatch.setattr(man, "harness_aliases", lambda: {"fake": "fake-cli"})
    monkeypatch.setattr(man, "harness_capabilities", lambda: {"fake-cli": caps})
    monkeypatch.setattr(man, "harness_install_keys", lambda: {"fake-cli": "fake"})
    monkeypatch.setattr(man, "install_specs", lambda: {"fake": _Spec()})

    for name in ("fake-cli", "fake"):
        p = man._registry_profile(name)
        assert p is not None and p.harness == "fake-cli"
        assert p.transport == "sdk-inproc"
        assert p.cli_binary == "fakebin"
        assert p.model  # always non-empty (agent registration requires a model)


def test_registry_refuses_native_server_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A MODELED mode the bench has no driver for is refused, not mis-bound.

    NATIVE_SERVER (e.g. opencode-native) has no bench driver. The fallback must
    return None (-> resolve_profile KeyError) rather than silently degrade to
    the sdk-inproc default, which would bind a vendor-server harness to the SDK
    drivers and drop its skip-gate.
    """
    from types import SimpleNamespace

    import tests.harness_bench.manifest as man
    from omnigent.harness_capabilities import AuthModel, IntegrationMode

    caps = SimpleNamespace(
        integration_mode=IntegrationMode.NATIVE_SERVER,
        auth=AuthModel.OWN_AUTH,
        streaming=False,
        interrupt=False,
    )
    monkeypatch.setattr(man, "harness_modules", lambda: {"srv": "pkg.srv"})
    monkeypatch.setattr(man, "harness_aliases", dict)
    monkeypatch.setattr(man, "harness_capabilities", lambda: {"srv": caps})
    assert man._registry_profile("srv") is None


def test_infra_failure_reason_classifies_auth_and_ignores_capability_gaps() -> None:
    from tests.harness_bench.driver import TurnResult, infra_failure_reason

    auth = TurnResult(
        failed=True,
        error={
            "code": "RuntimeError",
            "message": "unexpected status 403 Forbidden: Invalid Token",
        },
    )
    reason = infra_failure_reason(auth)
    assert reason is not None
    assert "403" in reason

    assert infra_failure_reason(TurnResult(failed=True, error="model refused the tool")) is None
    assert infra_failure_reason(TurnResult(completed=True, text="ok")) is None
    text_auth = infra_failure_reason(
        TurnResult(completed=True, text="[API Error: 403 Invalid Token]")
    )
    assert text_auth is not None and "403" in text_auth

    for msg in (
        "inner executor error: provider auth command `sh` produced an empty token",
        "PiExecutor(gateway=True) could not fetch a gateway token for the workspace host.",
        "Failed to resolve external API key auth",
    ):
        result = TurnResult(failed=True, error={"message": msg})
        assert infra_failure_reason(result) is not None, msg


async def test_offline_render_produces_matrix() -> None:
    matrix = await run_bench(_OFFICIAL, live=False)
    assert not matrix.has_drift
    assert all(
        cell.observed in {Verdict.SKIPPED, Verdict.NOT_APPLICABLE}
        for report in matrix.reports
        for cell in report.cells
    )
    md = render_markdown(matrix)
    assert "Harness capability matrix" in md
    for profile in _OFFICIAL:
        assert profile.harness in md
    assert "`claude-sdk [full-server]`" in md
    assert "`claude-native [native]`" in md
    payload = json.loads(render_json(matrix))
    assert {h["harness"] for h in payload["harnesses"]} == {p.harness for p in _OFFICIAL}
    by_harness = {h["harness"]: h for h in payload["harnesses"]}
    assert by_harness["claude-sdk"]["resolved_transport"] == "full-server"
    assert by_harness["claude-native"]["resolved_transport"] == "native-tui"


def test_grid_already_shown_only_for_grid_drawing_sink() -> None:
    """_grid_already_shown is True only for a sink that painted the grid."""
    from tests.harness_bench.__main__ import _grid_already_shown
    from tests.harness_bench.events import LineSink

    assert _grid_already_shown(None) is False
    assert _grid_already_shown(LineSink(lambda _m: None)) is False

    class _GridSink:
        drew_grid = True

    assert _grid_already_shown(_GridSink()) is True


def test_progress_sink_receives_selected_probes(monkeypatch) -> None:
    from tests.harness_bench import __main__ as cli

    captured = []
    sentinel = object()
    monkeypatch.setattr(
        "tests.harness_bench.richreport.rich_sink_or_none",
        lambda *, force, probes: (captured.extend(probes), sentinel)[1],
    )
    selected = [ALL_PROBES[0], ALL_PROBES[3]]
    assert cli._select_progress_sink(True, probes=selected) is sentinel
    assert captured == selected


async def test_render_table_grid_false_drops_grid_keeps_footer() -> None:
    """grid=False omits the heading + glyph rows but keeps the legend/notes.

    This is what the CLI emits when the rich live table already painted the grid
    on the same terminal: the report should add the per-cell explanations, not
    reprint the grid.
    """
    from tests.harness_bench.report import render_table

    matrix = await run_bench(_OFFICIAL, live=False)
    full = render_table(matrix, declared=True, grid=True)
    footer = render_table(matrix, declared=True, grid=False)

    assert "Harness capability matrix" in full
    assert "claude-sdk" in full
    assert "Harness capability matrix" not in footer
    assert "claude-sdk" not in footer
    assert "Legend:" in footer
    assert footer.strip().startswith("Legend:")


async def test_run_harness_emits_structured_events_and_linesink_adapts() -> None:
    """run_harness emits typed events; a bare-callable progress adapts to LineSink.

    Uses a fake driver so no creds/subprocess are needed: a basic turn passes,
    which lets every probe run and produce a ProbeFinished.
    """
    from tests.harness_bench.driver import ForkResult, TurnResult
    from tests.harness_bench.events import (
        HarnessFinished,
        HarnessStarted,
        ProbeFinished,
        ProbeStarted,
        ProgressSink,
    )

    class _CaptureSink:
        def __init__(self) -> None:
            self.events: list = []

        def emit(self, event) -> None:
            self.events.append(event)

        def close(self) -> None:
            pass

    assert isinstance(_CaptureSink(), ProgressSink)  # structural conformance

    class _OKDriver:
        transport = "sdk-inproc"

        def __init__(self, profile: BenchProfile, *, databricks_profile: str) -> None:
            pass

        @staticmethod
        def unavailable(profile: BenchProfile, *, databricks_profile: str | None) -> str | None:
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

        async def run_basic_turn(self, marker: str) -> TurnResult:
            return TurnResult(completed=True, text=marker)

        async def run_streaming_turn(self) -> TurnResult:
            return TurnResult(completed=True, text_delta_count=5)

        async def run_reasoning_turn(self) -> TurnResult:
            return TurnResult(completed=True, reasoning_delta_count=2)

        async def run_tool_turn(self, *, deny: bool) -> TurnResult:
            return TurnResult(completed=True)

        async def run_fork_turn(self, marker: str) -> ForkResult:
            return ForkResult(created=True, history_copied=True, recalled=True)

        async def run_interrupt_turn(self) -> TurnResult:
            return TurnResult(cancelled=True)

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _OKDriver,
    )
    try:
        profile = BenchProfile(
            harness="fake-sdk", model="m", env_prefix="HARNESS_FAKE_SDK_", marker="FAKE_OK"
        )
        sink = _CaptureSink()
        await run_harness(profile, databricks_profile="oss", live=True, progress=sink)
    finally:
        monkeypatch.undo()

    kinds = [type(e).__name__ for e in sink.events]
    assert kinds[0] == "HarnessStarted"
    assert isinstance(sink.events[0], HarnessStarted)
    assert kinds[-1] == "HarnessFinished"
    assert isinstance(sink.events[-1], HarnessFinished)
    assert any(isinstance(e, ProbeStarted) for e in sink.events)
    finished = [e for e in sink.events if isinstance(e, ProbeFinished)]
    assert {e.probe for e in finished} >= {"basic_turn", "streaming"}
    mcp = next(e for e in finished if e.probe == "omnigent_mcp")
    assert mcp.verdict is Verdict.NOT_APPLICABLE

    lines: list[str] = []
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _OKDriver,
    )
    try:
        await run_harness(profile, databricks_profile="oss", live=True, progress=lines.append)
    finally:
        monkeypatch.undo()
    assert any("Basic turn" in ln for ln in lines)


async def test_run_bench_jobs_preserves_order(monkeypatch: pytest.MonkeyPatch) -> None:
    """--jobs > 1 runs harnesses concurrently but keeps report order == input order."""
    import asyncio as _asyncio

    from tests.harness_bench.driver import ForkResult, TurnResult

    class _SlowDriver:
        transport = "sdk-inproc"

        def __init__(self, profile: BenchProfile, *, databricks_profile: str) -> None:
            self._h = profile.harness

        @staticmethod
        def unavailable(profile: BenchProfile, *, databricks_profile: str | None) -> str | None:
            return None

        async def __aenter__(self):
            await _asyncio.sleep(0.02 if self._h.endswith("1") else 0.01)
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

        async def run_basic_turn(self, marker: str) -> TurnResult:
            return TurnResult(completed=True, text=marker)

        async def run_streaming_turn(self) -> TurnResult:
            return TurnResult(completed=True, text_delta_count=3)

        async def run_reasoning_turn(self) -> TurnResult:
            return TurnResult(completed=True, reasoning_delta_count=2)

        async def run_tool_turn(self, *, deny: bool) -> TurnResult:
            return TurnResult(completed=True)

        async def run_fork_turn(self, marker: str) -> ForkResult:
            return ForkResult(created=True, history_copied=True, recalled=True)

        async def run_interrupt_turn(self) -> TurnResult:
            return TurnResult(cancelled=True)

    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _SlowDriver,
    )
    profiles = [
        BenchProfile(harness=f"fake-{i}", model="m", env_prefix=f"HARNESS_F{i}_", marker="X")
        for i in range(3)
    ]
    matrix = await run_bench(profiles, databricks_profile="oss", live=True, jobs=3)
    assert [r.profile.harness for r in matrix.reports] == ["fake-0", "fake-1", "fake-2"]


async def test_parallel_full_server_shares_one_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """A parallel full-server run builds ONE shared server, reused by every harness.

    Verifies the shared-server optimization: instead of N server+runner boots,
    one SharedFullServer is entered once and each harness registers its own
    agent+session on it.
    """
    from tests.harness_bench.driver import ForkResult, TurnResult

    built: list[object] = []

    class _FakeShared:
        def __init__(self, env: object) -> None:
            built.append(self)
            self.registered: list[str] = []

        def __enter__(self):
            return self

        def __exit__(self, *exc: object) -> None:
            pass

        def register_agent(self, profile, *, policy_action: str | None = None) -> str:
            self.registered.append(profile.harness)
            return f"bench-{profile.harness}"

        def create_session(self, agent_name: str) -> str:
            return f"sess-{agent_name}"

    class _FSDriver:
        transport = "full-server"

        def __init__(self, profile, *, databricks_profile: str, shared=None) -> None:
            self._profile = profile
            self._shared = shared

        @staticmethod
        def unavailable(profile, *, databricks_profile):
            return None

        async def __aenter__(self):
            assert self._shared is not None  # parallel run injected the shared server
            self._shared.register_agent(self._profile, policy_action=None)
            self._shared.create_session(f"bench-{self._profile.harness}")
            return self

        async def __aexit__(self, *exc: object) -> None:
            pass

        async def run_basic_turn(self, marker: str) -> TurnResult:
            return TurnResult(completed=True, text=marker)

        async def run_streaming_turn(self) -> TurnResult:
            return TurnResult(completed=True, text_delta_count=3)

        async def run_reasoning_turn(self) -> TurnResult:
            return TurnResult(completed=True, reasoning_delta_count=2)

        async def run_tool_turn(self, *, deny: bool) -> TurnResult:
            return TurnResult(completed=True, tool_call_denied=deny)

        async def run_fork_turn(self, marker: str) -> ForkResult:
            return ForkResult(created=True, history_copied=True, recalled=True)

        async def run_interrupt_turn(self) -> TurnResult:
            return TurnResult(cancelled=True)

    monkeypatch.setattr("tests.harness_bench.bench.SharedFullServer", _FakeShared)
    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _FSDriver,
    )
    monkeypatch.setattr("tests.harness_bench.bench.bench_creds_skip_reason", lambda p: None)
    monkeypatch.setattr("tests.harness_bench.bench.resolve_bench_env", lambda p: object())

    profiles = [
        BenchProfile(
            harness=f"fs-{i}",
            model="m",
            env_prefix=f"HARNESS_FS{i}_",
            marker="X",
            transport="full-server",
        )
        for i in range(3)
    ]
    matrix = await run_bench(
        profiles, databricks_profile="oss", live=True, jobs=3, transport="full-server"
    )
    assert len(built) == 1
    assert sorted(built[0].registered) == ["fs-0", "fs-1", "fs-2"]
    assert [r.profile.harness for r in matrix.reports] == ["fs-0", "fs-1", "fs-2"]


def test_cli_writes_report_file(tmp_path) -> None:
    """`--report PATH` writes the matrix; format follows the extension."""
    from tests.harness_bench.__main__ import main

    md = tmp_path / "matrix.md"
    rc = main(["--no-live", "--report", str(md)])
    assert rc == 0
    text = md.read_text()
    assert "Harness capability matrix" in text and "| Harness |" in text

    js = tmp_path / "matrix.json"
    main(["--no-live", "--report", str(js)])
    payload = json.loads(js.read_text())
    assert payload.get("harnesses")


def test_dimension_selection_includes_basic_prerequisite() -> None:
    from tests.harness_bench.__main__ import _resolve_probes

    probes = _resolve_probes(["reasoning", "streaming,tool-calling"])
    assert [probe.name for probe in probes] == [
        "basic_turn",
        "streaming",
        "reasoning",
        "tool_calling",
    ]


def test_dimension_selection_deduplicates_and_preserves_registry_order() -> None:
    from tests.harness_bench.__main__ import _resolve_probes

    probes = _resolve_probes(["reasoning,basic-turn", "reasoning"])
    assert [probe.name for probe in probes] == ["basic_turn", "reasoning"]


def test_unknown_dimension_is_a_cli_error(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.harness_bench.__main__ import main

    assert main(["--no-live", "--dimension", "telepathy"]) == 2
    assert "unknown --dimension 'telepathy'" in capsys.readouterr().err


def test_harness_model_override_and_dimension_slice_reach_report(capsys) -> None:
    from tests.harness_bench.__main__ import main

    assert (
        main(
            [
                "--no-live",
                "--harness",
                "codex=system.ai.gpt-5-6-sol",
                "--dimension",
                "reasoning",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    harness = payload["harnesses"][0]
    assert harness["model"] == "system.ai.gpt-5-6-sol"
    assert [cell["dimension"] for cell in harness["cells"]] == ["basic_turn", "reasoning"]


def test_multi_harness_specs_keep_models_attached(capsys) -> None:
    from tests.harness_bench.__main__ import main

    assert (
        main(
            [
                "--no-live",
                "--harness",
                "codex=system.ai.gpt-5-6-sol",
                "--harness",
                "claude-sdk=databricks-claude-opus-4-8",
                "--dimension",
                "reasoning",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    models = {harness["harness"]: harness["model"] for harness in payload["harnesses"]}
    assert models == {
        "codex": "system.ai.gpt-5-6-sol",
        "claude-sdk": "databricks-claude-opus-4-8",
    }


def test_multi_harness_specs_allow_default_and_custom_models(capsys) -> None:
    from tests.harness_bench.__main__ import main

    assert (
        main(
            [
                "--no-live",
                "--harness",
                "codex=system.ai.gpt-5-6-sol",
                "--harness",
                "claude-sdk",
                "--json",
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    models = {harness["harness"]: harness["model"] for harness in payload["harnesses"]}
    assert models["codex"] == "system.ai.gpt-5-6-sol"
    assert models["claude-sdk"] == OFFICIAL_PROFILES["claude-sdk"].model


def test_harness_spec_rejects_empty_model(capsys: pytest.CaptureFixture[str]) -> None:
    from tests.harness_bench.__main__ import main

    assert main(["--no-live", "--harness", "codex="]) == 2
    assert "--harness 'codex' has an empty model override" in capsys.readouterr().err


@pytest.fixture
def databricks_profile(request: pytest.FixtureRequest) -> str:
    profile = request.config.getoption("--profile")
    if not profile:
        pytest.skip("live bench requires --profile <name>")
    return str(profile)


@pytest.mark.parametrize("profile", _OFFICIAL, ids=_OFFICIAL_IDS)
async def test_live_harness_matches_declared(
    profile: BenchProfile, databricks_profile: str
) -> None:
    reason = SdkInprocDriver.unavailable(profile, databricks_profile=databricks_profile)
    if reason is not None:
        pytest.skip(f"{profile.harness}: {reason}")

    report = await run_harness(profile, databricks_profile=databricks_profile, live=True)

    basic = next(c for c in report.cells if c.probe_name == "basic_turn")
    if basic.observed is Verdict.SKIPPED:
        pytest.skip(f"{profile.harness}: {basic.note}")
    assert basic.observed is Verdict.SUPPORTED, (
        f"{profile.harness}: basic turn did not work ({basic.note}); "
        "the whole harness looks broken, not one capability"
    )
    drifted = [c for c in report.cells if c.is_drift]
    assert not drifted, (
        f"{profile.harness}: observed behavior drifted from the declared matrix: "
        + "; ".join(
            f"{c.title} declared {c.declared.name} but observed {c.observed.name} ({c.note})"
            for c in drifted
        )
    )


async def test_full_server_async_shims_delegate_to_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """The FullServerDriver async protocol methods delegate to the sync ones.

    The live gated tests exercise the sync entry points; this covers the
    asyncio.to_thread shims (and __aenter__/__aexit__) offline so a regression
    in the async binding is caught without a server+runner. Builds no driver
    state — every sync method is stubbed.
    """
    from tests.harness_bench.driver import ForkResult, TurnResult
    from tests.harness_bench.full_server_driver import FullServerDriver
    from tests.harness_bench.profile import BenchProfile

    profile = BenchProfile(harness="stub", model="m", env_prefix="HARNESS_STUB_", marker="STUB_OK")
    driver = FullServerDriver(profile, databricks_profile="oss")
    calls: list[str] = []

    def _stub(name: str, **kw: object):
        calls.append(f"{name}:{kw}")
        return TurnResult(completed=True)

    def _fork_stub(marker: str):
        calls.append(f"fork:{marker}")
        return ForkResult(created=True, history_copied=True, recalled=True)

    monkeypatch.setattr(driver, "__enter__", lambda: (calls.append("enter"), driver)[1])
    monkeypatch.setattr(driver, "__exit__", lambda *a: calls.append("exit"))
    monkeypatch.setattr(driver, "run_turn", lambda prompt, **kw: _stub("run_turn", prompt=prompt))
    monkeypatch.setattr(driver, "streaming_probe_turn", lambda **kw: _stub("streaming"))
    monkeypatch.setattr(driver, "reasoning_probe_turn", lambda: _stub("reasoning"))
    monkeypatch.setattr(driver, "tool_probe_turn", lambda **kw: _stub("tool", **kw))
    monkeypatch.setattr(driver, "fork_probe_turn", _fork_stub)
    monkeypatch.setattr(driver, "interrupt_probe_turn", lambda **kw: _stub("interrupt"))

    async with driver as d:
        assert d is driver
        assert (await d.run_basic_turn("STUB_OK")).completed
        assert (await d.run_streaming_turn()).completed
        assert (await d.run_reasoning_turn()).completed
        assert (await d.run_tool_turn(deny=True)).completed
        assert (await d.run_fork_turn("STUB_OK")).recalled
        assert (await d.run_interrupt_turn()).completed

    assert calls[0] == "enter" and calls[-1] == "exit"
    assert any(c.startswith("tool:") and "True" in c for c in calls)


async def test_provisioning_failure_skips_and_tears_down(monkeypatch: pytest.MonkeyPatch) -> None:
    """A driver that raises in __aenter__ yields a skip AND is torn down.

    Provisioning spawns a server + daemon before the step that can fail (an
    own-auth native whose terminal never wires up), so the failure path must
    call __aexit__ or those subprocesses leak for the rest of a multi-harness
    run. Asserts both: the harness is a capability-neutral skip, and teardown ran.
    """
    torn_down: list[bool] = []

    class _FailingDriver:
        transport = "stub"

        def __init__(self, profile: BenchProfile, *, databricks_profile: str) -> None:
            pass

        @staticmethod
        def unavailable(profile: BenchProfile, *, databricks_profile: str | None) -> str | None:
            return None

        async def __aenter__(self):
            raise RuntimeError("native forwarder did not wire up within 90.0s")

        async def __aexit__(self, *exc: object) -> None:
            torn_down.append(True)

    profile = BenchProfile(
        harness="stub-native", model="m", env_prefix="HARNESS_STUB_NATIVE_", marker="X"
    )
    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _FailingDriver,
    )

    report = await run_harness(profile, databricks_profile="oss", live=True)

    assert report.skipped_reason is not None and "provisioning failed" in report.skipped_reason
    assert all(c.observed in {Verdict.SKIPPED, Verdict.NOT_APPLICABLE} for c in report.cells)
    assert torn_down == [True], "provisioning-failure path must tear down the driver"


async def test_expected_provisioning_error_logged_quietly(
    monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    """A ProvisioningError skips at INFO (no traceback); a generic error warns.

    The branch split keeps the matrix readable: a known-unrunnable environment
    (own-auth native not logged in) logs only its reason, while an unexpected
    exception keeps its full stack so a genuine driver bug can't hide behind a
    green-looking skip.
    """
    import logging

    from tests.harness_bench.driver import ProvisioningError

    def _driver_raising(exc: Exception):
        class _D:
            transport = "stub"

            def __init__(self, profile, *, databricks_profile: str) -> None:
                pass

            @staticmethod
            def unavailable(profile, *, databricks_profile):
                return None

            async def __aenter__(self):
                raise exc

            async def __aexit__(self, *e: object) -> None:
                pass

        return _D

    profile = BenchProfile(harness="stub", model="m", env_prefix="HARNESS_STUB_", marker="X")

    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _driver_raising(
            ProvisioningError("cli not logged in")
        ),
    )
    with caplog.at_level(logging.INFO, logger="tests.harness_bench.bench"):
        await run_harness(profile, databricks_profile="oss", live=True)
    provisioning_logs = [r for r in caplog.records if "stub" in r.getMessage()]
    assert provisioning_logs, "expected a log line for the skip"
    assert all(r.levelno == logging.INFO and r.exc_info is None for r in provisioning_logs)

    caplog.clear()
    monkeypatch.setattr(
        "tests.harness_bench.bench.resolve_driver_class",
        lambda p, *, override=None, fast=False: _driver_raising(RuntimeError("boom")),
    )
    with caplog.at_level(logging.INFO, logger="tests.harness_bench.bench"):
        await run_harness(profile, databricks_profile="oss", live=True)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and any(r.exc_info is not None for r in warnings), (
        "an unexpected provisioning failure must keep its traceback"
    )


def test_native_tui_registered_and_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    """native-tui is in the registry and derives any native-tui harness."""
    from tests.harness_bench.native_tui_driver import NativeTuiDriver, native_vendor
    from tests.harness_bench.transport import driver_registry, resolve_driver_class

    assert driver_registry()["native-tui"] is NativeTuiDriver

    claude_native = BenchProfile(
        harness="claude-native", model="m", env_prefix="HARNESS_CLAUDE_NATIVE_", marker="X"
    )
    assert resolve_driver_class(claude_native, override="native-tui") is NativeTuiDriver

    assert native_vendor("claude-native") is not None
    cursor = native_vendor("cursor-native")
    assert cursor is not None and cursor.own_auth is True

    assert native_vendor("claude-sdk") is None
    codex_sdk = BenchProfile(harness="codex", model="m", env_prefix="X_", marker="X")
    assert NativeTuiDriver.unavailable(codex_sdk, databricks_profile="oss") is not None

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setattr("tests.harness_bench.runtime_env._profile_from_config", lambda: None)
    # An omnigent-credential native (claude-native routes its model through the
    # gateway) still skips when no creds resolve.
    assert NativeTuiDriver.unavailable(claude_native, databricks_profile=None) is not None

    # An own_auth native (agy logs its own model in) is NOT skipped for missing
    # gateway creds — the creds gate is bypassed; only a missing vendor CLI can.
    agy_native = BenchProfile(
        harness="antigravity-native",
        model="m",
        env_prefix="HARNESS_ANTIGRAVITY_NATIVE_",
        marker="X",
    )
    assert native_vendor("antigravity-native").own_auth is True
    agy_reason = NativeTuiDriver.unavailable(agy_native, databricks_profile=None)
    assert agy_reason is None or "gateway creds" not in agy_reason


def test_transport_resolution_family_default_and_fast() -> None:
    """SDK family defaults to full-server; --fast downgrades it; natives unaffected.

    This is the core of the "full-server by default, --fast to opt out" model:
    the profile's transport is a family marker, and the effective driver comes
    from family + flags (see resolve_transport_name).
    """
    from tests.harness_bench.transport import resolve_transport_name

    sdk = BenchProfile(
        harness="codex", model="m", env_prefix="X_", marker="X", transport="sdk-inproc"
    )
    native = BenchProfile(
        harness="claude-native", model="m", env_prefix="X_", marker="X", transport="native-tui"
    )

    assert resolve_transport_name(sdk, override=None, fast=False) == "full-server"
    assert resolve_transport_name(sdk, override=None, fast=True) == "sdk-inproc"

    assert resolve_transport_name(native, override=None, fast=False) == "native-tui"
    assert resolve_transport_name(native, override=None, fast=True) == "native-tui"

    assert resolve_transport_name(sdk, override="sdk-inproc", fast=False) == "sdk-inproc"
    assert resolve_transport_name(sdk, override="native-tui", fast=True) == "native-tui"


async def test_native_provisioning_http_error_becomes_provisioning_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An HTTP failure in native provisioning surfaces as a ProvisioningError.

    goose-native's terminal-ensure can 500 (the vendor cannot start a thread) —
    an environment/server-state gap, not a bench bug. __aenter__ must convert
    the raw httpx error into a ProvisioningError so run_harness logs it quietly
    (one INFO line) instead of dumping a traceback.
    """
    import httpx

    from tests.harness_bench.driver import ProvisioningError
    from tests.harness_bench.native_tui_driver import NativeTuiDriver

    profile = BenchProfile(
        harness="claude-native",
        model="m",
        env_prefix="HARNESS_CLAUDE_NATIVE_",
        marker="X",
        transport="native-tui",
    )
    driver = NativeTuiDriver(profile, databricks_profile="oss")

    def _boom() -> None:
        request = httpx.Request("POST", "http://localhost/resources/terminals")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError("500", request=request, response=response)

    monkeypatch.setattr(driver, "_provision", _boom)
    with pytest.raises(ProvisioningError) as exc_info:
        await driver.__aenter__()
    assert "500" in str(exc_info.value)


def test_full_server_skips_native_with_accurate_message() -> None:
    """full-server rejects a native profile by naming the native transport.

    A native harness forced onto full-server (via --transport) cannot run
    there (bundle registration, not host-daemon provisioning). The skip must
    name native-tui as the answer, not misreport the 'sdk-inproc' driver.
    """
    from tests.harness_bench.full_server_driver import FullServerDriver

    claude_native = BenchProfile(
        harness="claude-native",
        model="m",
        env_prefix="HARNESS_CLAUDE_NATIVE_",
        marker="X",
        transport="native-tui",
    )
    reason = FullServerDriver.unavailable(claude_native, databricks_profile="oss")
    assert reason is not None
    assert "native-tui" in reason and "sdk-inproc" not in reason


@pytest.fixture
def _no_gateway_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Present a box with no Databricks profile and no ambient OPENAI_* creds."""
    import tests.harness_bench.runtime_env as runtime_env

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setattr(runtime_env, "_profile_from_config", lambda: None)


def test_live_runs_an_own_auth_native_without_gateway_creds(
    _no_gateway_creds: None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--live`` on an own_auth native must not be refused for missing creds.

    A cursor/pi/kimi native logs its own model in through the vendor CLI, so the
    run never reaches the gateway. ``NativeTuiDriver.unavailable`` already
    waives the check for those; when the CLI's own gate does not, every
    own_auth native is unreachable on a box with no Databricks or OpenAI
    credentials — which is most contributors' boxes.
    """
    from tests.harness_bench.__main__ import main

    reached: list[bool] = []

    async def _fake_run_bench(*args: object, **kwargs: object) -> BenchMatrix:
        reached.append(bool(kwargs.get("live")))
        return BenchMatrix(reports=[])

    monkeypatch.setattr("tests.harness_bench.__main__.run_bench", _fake_run_bench)

    assert main(["--live", "--harness", "pi-native", "--dimension", "basic_turn"]) == 0
    assert reached == [True]
    assert "needs resolvable gateway creds" not in capsys.readouterr().err


def test_live_is_still_refused_when_a_selected_harness_needs_the_gateway(
    _no_gateway_creds: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The waiver is per-run, not blanket.

    claude-native takes an Omnigent-supplied credential, so a selection that
    names it — alone, or mixed with own_auth natives — still has to resolve the
    gateway. Same for the SDK family, and for an own_auth native forced onto
    full-server, where turns route through the server again.
    """
    from tests.harness_bench.__main__ import main

    assert main(["--live", "--harness", "claude-native", "--dimension", "basic_turn"]) == 2
    assert main(["--live", "--harness", "pi-native", "--harness", "claude-sdk"]) == 2
    assert main(["--live", "--harness", "pi-native", "--transport", "full-server"]) == 2
    assert capsys.readouterr().err.count("needs resolvable gateway creds") == 3


def test_omitting_live_still_renders_declared_only_without_creds(
    _no_gateway_creds: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """The waiver must not turn a plain run into a surprise live one.

    Auto-live is keyed on the gateway, so on a credential-less box a bare
    invocation renders the declared matrix. Waiving the gateway for own_auth
    natives here would silently start launching vendor CLIs for someone who
    never asked to.
    """
    from tests.harness_bench.__main__ import main

    assert main(["--harness", "pi-native", "--dimension", "basic_turn"]) == 0
    assert "declared, not observed" in capsys.readouterr().out


def test_native_profile_gates_on_the_binary_omnigent_launches() -> None:
    """Every native TUI profile skip-gates on its install-spec binary.

    The availability probe must look for the CLI omnigent actually installs
    and launches. A profile derived by name-mangling the harness slug reports
    a correctly set-up machine as missing the CLI (e.g. probing `antigravity`
    when the installed binary is `agy`), sending users to reinstall a tool
    they already have.
    """
    from omnigent.onboarding.harness_install import required_cli_for_harness
    from tests.harness_bench.manifest import _native_tui_harnesses

    for harness in _native_tui_harnesses():
        spec = required_cli_for_harness(harness)
        if spec is None:
            continue  # no declared CLI; the slug-derived fallback is all we have
        profile = resolve_profile(harness)
        assert profile.cli_binary == spec.binary, (
            f"{harness} probes {profile.cli_binary!r} but omnigent launches {spec.binary!r}"
        )


def test_antigravity_native_profile_probes_agy() -> None:
    """The Antigravity native harness gates on `agy`, its real binary name.

    Antigravity installs no `antigravity` binary; the launcher runs `agy`
    (see omnigent/antigravity_native_launch.py), so the bench must probe that.
    """
    profile = resolve_profile("antigravity-native")
    assert profile.cli_binary == "agy"


def test_copilot_registered_as_official_profile() -> None:
    """Copilot is an official SDK-family profile resolvable by name and alias."""
    from tests.harness_bench.transport import resolve_transport_name

    assert "copilot" in OFFICIAL_PROFILES
    profile = resolve_profile("copilot")
    assert resolve_profile("github-copilot") is profile
    assert profile.harness == "copilot"
    assert not profile.model.startswith("databricks-")
    assert profile.env_prefix == "HARNESS_COPILOT_"
    assert profile.marker == "COPILOT_E2E_OK"
    assert profile.cli_binary is None
    assert profile.required_module == "copilot"
    assert profile.transport == "sdk-inproc"
    assert profile.implementation == "SDK in-process"
    assert profile.auth == "Own auth (vendor login / API key)"
    assert resolve_transport_name(profile, override=None, fast=False) == "full-server"
    assert resolve_transport_name(profile, override=None, fast=True) == "sdk-inproc"


def test_copilot_capability_to_probe_mapping() -> None:
    """Copilot's declared verdicts match its registry capabilities and probe set."""
    from omnigent.harness_plugins import harness_capabilities

    profile = resolve_profile("copilot")
    caps = harness_capabilities()["copilot"]

    assert profile.declared_for("basic_turn") is Verdict.SUPPORTED
    assert profile.declared_for("tool_calling") is Verdict.SUPPORTED
    assert profile.declared_for("policy_deny") is Verdict.SUPPORTED
    assert profile.declared_for("streaming") is (
        Verdict.SUPPORTED if caps.streaming else Verdict.UNSUPPORTED
    )
    assert profile.declared_for("interrupt") is (
        Verdict.SUPPORTED if caps.interrupt else Verdict.UNSUPPORTED
    )
    assert profile.declared_for("model_override") is Verdict.SUPPORTED
    assert profile.declared_for("resume") is Verdict.SUPPORTED

    for unclaimed in (
        "fork_replay",
        "reasoning",
        "omnigent_mcp",
        "policy_allow",
        "policy_ask",
        "cost_tracking",
    ):
        assert profile.declared_for(unclaimed) is Verdict.UNKNOWN


def test_required_module_unavailable_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK drivers skip cleanly when a profile's optional Python SDK is absent."""
    import importlib.util

    from tests.harness_bench.full_server_driver import FullServerDriver

    monkeypatch.setenv("OPENAI_API_KEY", "local-fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)

    profile = resolve_profile("copilot")
    sdk_reason = SdkInprocDriver.unavailable(profile, databricks_profile=None)
    fs_reason = FullServerDriver.unavailable(profile, databricks_profile=None)

    assert sdk_reason is not None and "copilot" in sdk_reason
    assert fs_reason is not None and "copilot" in fs_reason


def test_copilot_legacy_sdk_unavailable_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy or mixed Copilot SDK installs are reported unavailable even when importable."""
    import importlib.metadata
    import importlib.util

    from tests.harness_bench.full_server_driver import FullServerDriver

    monkeypatch.setenv("OPENAI_API_KEY", "local-fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object())

    def fake_legacy_version(name: str) -> str:
        if name == "github-copilot-sdk":
            return "1.0.0"
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_legacy_version)

    profile = resolve_profile("copilot")
    sdk_reason = SdkInprocDriver.unavailable(profile, databricks_profile=None)
    fs_reason = FullServerDriver.unavailable(profile, databricks_profile=None)

    assert sdk_reason is not None and "github-copilot-sdk" in sdk_reason
    assert fs_reason is not None and "github-copilot-sdk" in fs_reason

    def fake_sdk2_version(name: str) -> str:
        if name == "microsoft-copilot-sdk":
            return "2.0.0"
        raise importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(importlib.metadata, "version", fake_sdk2_version)

    assert SdkInprocDriver.unavailable(profile, databricks_profile=None) is None
    assert FullServerDriver.unavailable(profile, databricks_profile=None) is None
