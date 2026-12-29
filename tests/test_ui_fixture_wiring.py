"""Check UI fixture adapters in a separate pytest session with no live services."""

import os
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]


def test_ui_fixture_wiring(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    root = str(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    pytester.makeini("[pytest]\n")
    pytester.makepyfile(
        """
from unittest.mock import Mock

import pytest

from tests.e2e_ui import conftest as fixtures
from tests.e2e import _harness_probes


@pytest.mark.parametrize("harness", ["claude", "codex", "pi"])
@pytest.mark.parametrize("owned", [False, True])
def test_mock_session_uses_owned_config(monkeypatch, tmp_path, harness, owned):
    monkeypatch.setattr("omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    monkeypatch.setattr(_harness_probes, "cli_unavailable_reason", lambda _: None)
    monkeypatch.setattr(fixtures.shutil, "which", lambda _: "/test/tmux")
    monkeypatch.setenv("LLM_API_KEY", "synthetic-proxy-placeholder")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    config.write_text("original")
    monkeypatch.setattr(
        fixtures, "_server_state", {"runner_id": "runner", "workflow_owned": owned}
    )
    monkeypatch.setattr(fixtures, "_ensure_runner_online", lambda *_: None)
    create = Mock(return_value="session")
    monkeypatch.setattr(fixtures, f"_create_native_{harness}_session", create)
    delete = Mock()
    monkeypatch.setattr(fixtures.httpx, "delete", delete)
    labels = {"omnigent.codex_native.collaboration_mode": "plan"}
    fixture_kwargs = {"request": Mock(param=labels)}
    if harness == "claude":
        fixture_kwargs = {"claude_managed_settings": None}
    journey = getattr(fixtures, f"native_{harness}_mock_session").__wrapped__(
        "http://server", "http://model", None, **fixture_kwargs
    )
    try:
        assert next(journey) == ("http://server", "session")
        create.assert_called_once_with(
            "http://server", "runner", **({} if harness == "claude" else {"labels": labels})
        )
        if owned:
            assert config.read_text() == "original"
        else:
            provider = "claude" if harness == "pi" else harness
            assert f"mock-{provider}:" in config.read_text()
            assert "http://model" in config.read_text()
    finally:
        journey.close()
    assert config.read_text() == "original"
    delete.assert_called_once_with("http://server/v1/sessions/session", timeout=10.0)


@pytest.mark.parametrize("present", range(1, 7))
def test_partial_environment_fails_before_spawn(monkeypatch, tmp_path, present):
    keys = ("OMNIGENT_REPRO_SERVER_URL", "OMNIGENT_REPRO_MODEL_URL", "OMNIGENT_REPRO_RUNNER_ID")
    for index, key in enumerate(keys):
        monkeypatch.setenv(key, "configured" if present & (1 << index) else "")
    spawn = Mock(side_effect=AssertionError("must not spawn a replacement mock"))
    monkeypatch.setattr(fixtures.subprocess, "Popen", spawn)
    factory = Mock()
    factory.mktemp.return_value = tmp_path
    journey = fixtures.mock_llm_server_url.__wrapped__(factory)
    try:
        with pytest.raises(RuntimeError, match="Incomplete prepared reproduction environment"):
            next(journey)
    finally:
        journey.close()
    spawn.assert_not_called()
"""
    )
    pytester.runpytest_subprocess("-q").assert_outcomes(passed=12)


def test_real_claude_fixture_sees_managed_routing(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = str(Path(__file__).resolve().parents[1])
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([root, os.environ.get("PYTHONPATH", "")]))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    pytester.makeini("[pytest]\n")
    pytester.makeconftest(
        """
from unittest.mock import Mock

import pytest

from tests.conftest import _isolate_claude_managed_settings, claude_managed_settings
from tests.e2e_ui import conftest as fixtures

native_claude_mock_session = fixtures.native_claude_mock_session
native_codex_mock_session = fixtures.native_codex_mock_session


@pytest.fixture(scope="session", autouse=True)
def managed_policy(tmp_path_factory):
    settings = tmp_path_factory.mktemp("machine") / "managed-settings.json"
    settings.write_text('{"env": {"ANTHROPIC_BASE_URL": "https://private.example/secret"}}')
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (settings,)
        )
        yield


@pytest.fixture
def live_server():
    return "http://server"


@pytest.fixture
def mock_llm_server_url():
    return "http://model"


@pytest.fixture(params=[False, True], autouse=True)
def services(request, monkeypatch, tmp_path):
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "config.yaml"
    config.write_text("original")
    monkeypatch.setattr(
        fixtures, "_server_state", {"runner_id": "runner", "workflow_owned": request.param}
    )
    runner = Mock(return_value=None)
    claude = Mock(side_effect=AssertionError("must not create a Claude session"))
    monkeypatch.setattr(fixtures, "_ensure_runner_online", runner)
    monkeypatch.setattr(fixtures, "_create_native_claude_session", claude)
    monkeypatch.setattr(fixtures, "_create_native_codex_session", Mock(return_value="session"))
    monkeypatch.setattr(fixtures.httpx, "delete", Mock())
    yield
    claude.assert_not_called()
    if "native_claude_mock_session" in request.fixturenames:
        runner.assert_not_called()
    assert config.read_text() == "original"
    assert not (tmp_path / "config.yaml.e2e-backup").exists()
"""
    )
    pytester.makepyfile(
        """
def test_claude(native_claude_mock_session):
    raise AssertionError("setup must reject conflicting managed routing")


def test_codex(native_codex_mock_session):
    assert native_codex_mock_session == ("http://server", "session")
"""
    )
    result = pytester.runpytest_subprocess("-q", "--tb=short")
    result.assert_outcomes(passed=2, errors=2)
    result.stdout.fnmatch_lines(["*managed ANTHROPIC_BASE_URL overrides the mock provider*"])
    assert "private.example" not in result.stdout.str()
    assert "secret" not in result.stdout.str()


def _drive_makereport_hook(item: object, report: object) -> None:
    """Run the real ``pytest_runtest_makereport`` hookwrapper for a failed call phase."""
    from types import SimpleNamespace

    from tests.e2e_ui import conftest as fixtures

    hook = fixtures.pytest_runtest_makereport(item, SimpleNamespace(when="call"))
    next(hook)
    try:
        hook.send(SimpleNamespace(get_result=lambda: report))
    except StopIteration:
        return
    raise AssertionError("hook did not finish after the outcome was sent")


def _failed_item(output_dir: Path, stash: object) -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        stash=stash,
        fixturenames=["live_server"],
        funcargs={"output_path": str(output_dir)},
        config=SimpleNamespace(getoption=lambda name, default=None: default),
        get_closest_marker=lambda name: None,
    )


def test_failed_artifact_capture_notes_the_error_without_raising(tmp_path: Path) -> None:
    """A failed evidence write through the real hook is noted on the report, not raised."""
    from types import SimpleNamespace

    from tests.e2e_ui import conftest as fixtures

    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory", encoding="utf-8")
    item = _failed_item(blocker / "case", pytest.Stash())
    item.stash[fixtures._TEST_LOG_START_KEY] = fixtures._TestLogStart(offsets={})
    report = SimpleNamespace(failed=True, skipped=False, sections=[])

    _drive_makereport_hook(item, report)

    assert report.sections
    assert "mkdir" in report.sections[0][1]


def test_one_failed_copy_does_not_skip_the_other_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A copy that cannot be written is noted, and the remaining logs are still copied."""
    from types import SimpleNamespace

    from tests.e2e_ui import conftest as fixtures

    stdio_dir = tmp_path / "stdio"
    stdio_dir.mkdir()
    (stdio_dir / "a.log").write_text("first\n", encoding="utf-8")
    (stdio_dir / "b.log").write_text("second\n", encoding="utf-8")
    output_dir = tmp_path / "case"
    output_dir.mkdir()
    # The copy target for a.log is a directory, so writing it fails.
    (output_dir / "shared-a.log").mkdir()
    monkeypatch.setitem(
        fixtures._server_state,
        "shared_runner_logs",
        fixtures._RunnerLogFiles(stdio_dir, tmp_path / "runner-process.log"),
    )
    monkeypatch.setitem(fixtures._server_state, "server_process_log", tmp_path / "server.log")
    item = _failed_item(output_dir, pytest.Stash())
    item.stash[fixtures._TEST_LOG_START_KEY] = fixtures._TestLogStart(offsets={})
    report = SimpleNamespace(failed=True, skipped=False, sections=[])

    _drive_makereport_hook(item, report)

    assert (output_dir / "shared-b.log").read_text(encoding="utf-8") == "second\n"
    assert any("shared-a.log" in text for _, text in report.sections)


def test_recovered_runner_logs_hold_only_the_failing_tests_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner recovered by an earlier test is still captured, with only this test's lines."""
    from types import SimpleNamespace

    from tests.e2e_ui import conftest as fixtures

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    monkeypatch.setitem(
        fixtures._server_state,
        "shared_runner_logs",
        fixtures._RunnerLogFiles(shared_dir, tmp_path / "shared-runner-process.log"),
    )
    monkeypatch.setitem(fixtures._server_state, "server_process_log", tmp_path / "server.log")
    recovered_dir = tmp_path / "respawn"
    recovered_dir.mkdir()
    recovered_process = tmp_path / "respawn-process.log"
    monkeypatch.setitem(fixtures._server_state, "respawn_runner_logs", [])
    # Test A recovers the runner and writes its lines; test B starts after that.
    fixtures._server_state["respawn_runner_logs"].append(
        fixtures._RunnerLogFiles(recovered_dir, recovered_process)
    )
    (recovered_dir / "runner.log").write_text("A-stdio\n", encoding="utf-8")
    recovered_process.write_text("A-process\n", encoding="utf-8")
    stash = pytest.Stash()
    fixtures._record_test_log_start(stash)
    # Test B writes through the recovered runner, then fails.
    with (recovered_dir / "runner.log").open("a", encoding="utf-8") as handle:
        handle.write("B-stdio\n")
    with recovered_process.open("a", encoding="utf-8") as handle:
        handle.write("B-process\n")
    output_dir = tmp_path / "case"
    item = _failed_item(output_dir, stash)
    report = SimpleNamespace(failed=True, skipped=False, sections=[])

    _drive_makereport_hook(item, report)

    assert (output_dir / "respawn-1-runner-process.log").read_text(
        encoding="utf-8"
    ) == "B-process\n"
    assert (output_dir / "respawn-1-runner.log").read_text(encoding="utf-8") == "B-stdio\n"


def test_copy_stays_within_cap_when_the_log_grows_mid_copy(tmp_path: Path) -> None:
    """Bytes appended between measuring and reading do not push the copy past the cap."""
    from tests.e2e_ui import conftest as fixtures

    line = "x" * 99 + "\n"
    source = tmp_path / "runner.log"
    source.write_text(line * 30_000, encoding="utf-8")
    target = tmp_path / "copy.log"

    def grow() -> None:
        with source.open("a", encoding="utf-8") as handle:
            handle.write(line * 10_000)

    fixtures._write_log_tail(target, source, after_measure=grow)

    copied = target.read_bytes()
    assert len(copied) <= fixtures._FAILURE_LOG_TAIL_BYTES
    assert copied.endswith(b"\n")
